"""同轮不能双写；异基金可以在对方等待行情时初始化。"""

from datetime import datetime
from types import SimpleNamespace

import pytest
from app.commands import fund_daily_prediction as cli
from app.services import fund_daily_prediction as runner
from app.services.fund_daily_budget import DailyBudgetReached
from app.services.fund_daily_scope import select_single_holding, single_run_name
from app.services.fund_exposure_common import read
from app.services.fund_materials_store import versioned_save

AT = datetime.fromisoformat("2026-12-17T00:31:00+08:00")
WINDOW = {"target_nav_date": "2026-12-17", "deadline_at": "2026-12-17T14:45:00+08:00"}
FUND = "002112"


def args(code=FUND):
    return SimpleNamespace(single_fund=code, rerun_from=None, run_dir=None, refresh_checklist=None)


@pytest.fixture()
def directory(tmp_path, monkeypatch):
    monkeypatch.setattr(cli, "PROJECT", tmp_path)
    monkeypatch.setattr(cli, "assert_daily_budget", lambda *args: None)
    monkeypatch.setattr(runner, "assert_daily_budget", lambda *args: None)
    return tmp_path / ".local-runs" / single_run_name(AT, FUND)


def test_independent_single_funds_share_only_critical_sections(directory):
    with cli.command_locks(args(), AT) as refresh_slot:
        with pytest.raises(ValueError, match="ALREADY_ACTIVE"), cli.run_lock():
            pytest.fail("初始化写入仍需公共锁")
        with refresh_slot():
            with pytest.raises(ValueError, match="ALREADY_ACTIVE"), cli.command_locks(args(), AT):
                pytest.fail("原轮不得重复初始化")
            with pytest.raises(ValueError, match="ALREADY_ACTIVE"), cli.fund_execution_lock(directory, FUND):
                pytest.fail("等待外部行情时也不能有第二个程序处理同基金")
            with cli.command_locks(args("008888"), AT) as other:
                with other(), cli.run_lock():
                    pass
        with pytest.raises(ValueError, match="ALREADY_ACTIVE"), cli.run_lock():
            pytest.fail("合入必须重新拿公共锁")
    with cli.run_lock(), cli.fund_execution_lock(directory, FUND):
        pass


def test_losing_budget_while_waiting_for_shared_lock(directory, monkeypatch):
    def expired():
        raise DailyBudgetReached("expired")

    monkeypatch.setattr(cli, "sleep", lambda _: pytest.fail("过期后不得继续等锁"))
    with cli.run_lock(), pytest.raises(DailyBudgetReached), cli.run_lock(init_wait_seconds=90, check_wait=expired):
        pass


def test_discovery_keeps_only_own_reservation(directory, monkeypatch):
    from app.services import fund_daily_discovery as discovery

    observed = []

    def collect(root, state):
        assert root == directory
        with cli.run_lock():
            observed.append(state)
        with pytest.raises(ValueError, match="ALREADY_ACTIVE"), cli.fund_execution_lock(directory, FUND):
            pytest.fail("同一轮不能重复启动")

    monkeypatch.setattr("sys.argv", ["prediction", "--initialize-only", "--single-fund", FUND])
    monkeypatch.setattr(cli, "_run", lambda *_: (directory, "ready"))
    monkeypatch.setattr(cli, "now", lambda: AT)
    monkeypatch.setattr(discovery, "collect", collect)
    cli.main()
    assert observed == ["ready"]


@pytest.mark.parametrize("change", ["none", "owner", "window", "scope", "day", "state", "receipt", "expired"])
def test_network_wait_revalidates_before_merging_into_original(directory, monkeypatch, change):
    calls = []

    def context():
        active = bool(calls)
        calls.append("context")
        at = AT.replace(day=18) if active and change == "day" else AT
        owner = "another" if active and change == "owner" else "original"
        window = {} if active and change == "window" else WINDOW
        scope = [] if active and change == "scope" else [FUND]
        return at.isoformat(), owner, scope, window

    def sync(scope):
        with cli.run_lock():
            pass
        calls.append("sync")
        if change == "state":
            previous = read(directory / "run.json")
            versioned_save(directory / "run.json", {**previous, "newer": True})
        result = {"scope": scope, "status": "SUCCEEDED"}
        versioned_save(directory / "simulation-market-refresh.json", {} if change == "receipt" else result)
        if change == "expired":
            def reject(*_):
                raise DailyBudgetReached("expired")

            monkeypatch.setattr(cli, "assert_daily_budget", reject)
        return result

    backend = SimpleNamespace(context=context, scope_selection=select_single_holding(FUND, [FUND]),
                              refresh_scheduled_market=sync)
    with cli.command_locks(args(), AT) as slot:
        daily = runner.DailyPredictionRun(directory, backend)
        if change == "none":
            state = daily.advance(initialize_only=True, market_slot=slot)
            assert state["status"] == "READY_FOR_DISPATCH"
            assert state["initialization_lock_wait_seconds"] >= 0
            assert state["scheduled_market_refresh"]["scope"] == [FUND]
            assert calls == ["context", "sync", "context"]
            return
        with pytest.raises(DailyBudgetReached if change == "expired" else ValueError,
                           match="expired|DAILY_MARKET_REFRESH_CONTEXT_CHANGED"):
            daily.advance(initialize_only=True, market_slot=slot)
        saved = read(directory / "run.json")
        assert saved["status"] == "CHECKING" and "scheduled_market_refresh" not in saved
        if change == "state":
            assert saved["newer"]


def test_legacy_and_manual_rerun_keep_original_locking(directory):
    for values in (args(None), args()):
        if values.single_fund:
            values.rerun_from, values.run_dir = directory, directory.with_name("manual")
        with cli.command_locks(values, AT) as slot:
            assert slot is None
            with pytest.raises(ValueError, match="ALREADY_ACTIVE"), cli.run_lock():
                pytest.fail("旧分支继续持原公共锁")


def test_public_cache_scoped_by_cutoff_and_reused_as_leads_only(tmp_path, monkeypatch):
    from app.integrations.fund_public_directories import source_keys
    from app.services import fund_daily_discovery as discovery
    from app.services import fund_pilot_collection as pilot
    from app.services.prediction_window_v2 import POLICY

    visited = []

    def observe(client, key, deadline):
        visited.append(key)
        return {"status": "ACCESS_REQUIRED", "rows": []}

    monkeypatch.setattr(discovery, "fetch_directory", observe)
    monkeypatch.setattr(pilot, "gather", lambda *args, **kwargs: {"samples": {}})

    def collect(code):
        root = tmp_path / code
        state = {"owner_user_id": "owner", "scope": [code], "scope_selection": select_single_holding(code, [code]),
                 "supplement_run_id": "job-" + code, "status": "READY_FOR_DISPATCH",
                 "checked_at": AT.replace(hour=7).isoformat(), "window": {
                     **WINDOW, "generation_policy": POLICY, "window_open_at": AT.replace(minute=0).isoformat()}}
        versioned_save(root / "run.json", state)
        return discovery.collect(root, state, client=object(), clock=lambda: AT.replace(hour=7),
                                 check_budget=lambda *_: None)

    # 两基金即使同一时刻启动，先查各自标的，再反向查公共目录。
    first = collect("008888")
    assert visited[:3] == ["008888", "159995", "implementation"]
    assert [s["directory"] for s in first["sources"]] == list(source_keys("008888"))
    second = collect("002112")
    assert first["shared_cache_hits"] == 0 and second["shared_cache_hits"] == 6
    assert second["evidence_eligible"] is False and visited.count("headlines") == 1
    # 即使恰好共用同一采集时刻，七点的截点也不能复用凌晨的批次缓存。
    assert collect("017437")["shared_cache_hits"] == 0 and visited.count("headlines") == 2


def test_reuse_public_news_but_recompute_each_funds_matches(tmp_path, monkeypatch):
    import httpx
    from app.integrations import fund_pilot_events as events
    from app.services import fund_pilot_collection as pilot

    attempts = []

    def reply(request):
        if str(request.url) == events.FLASH:
            attempts.append(request.url)
            return httpx.Response(200, json={"code": "1", "data": {"fastNewsList": [
                {"title": title, "stockList": [], "showTime": "2026-12-16 13:00:00", "code": f"2026121611200{i}"}
                for i, title in enumerate(["光通信", "芯片", "不相关"])
            ]}})
        return httpx.Response(429)

    monkeypatch.setattr(pilot, "check_nav", lambda *_: {})
    monkeypatch.setattr(pilot, "sleep", lambda *_: None)
    initial = {k: {"status": "SAMPLE", "url": "https://fund.eastmoney.com/" + k}
               for k in ("002112", "008888", "159995")}
    with httpx.Client(transport=httpx.MockTransport(reply)) as client:
        for i, (code, title) in enumerate([("002112", "光通信"), ("008888", "芯片")]):
            result = pilot.gather(client, code, AT, initial, tmp_path, lambda: AT, lambda: None,
                                  portfolio={"watch": []})
            news = result["samples"]["flash"]
            assert [row["title_hint"] for row in news["rows"]] == [title]
            assert bool(news.get("shared_cache_hit")) == bool(i)
            assert not result["evidence_eligible"]
    assert len(attempts) == 1
