"""当前免费策略。全程使用隔离的内存库、假时钟与模拟行情，不连接供应商。"""

import json
from datetime import timedelta

import httpx
import pytest
from app.commands import fund_ready_sources as command
from app.integrations import tushare_access
from app.services import fund_008888_quotes as chip
from app.services import fund_008888_rolling as rolling
from app.services import fund_008888_rolling_recovery as patrol
from app.services import fund_008888_rolling_source as source
from app.services.fund_exposure_quotes import Provider

from test_fund_008888_quotes import DAY
from test_fund_008888_quotes import case as case
from test_fund_008888_quotes import trial_close as trial_close


@pytest.fixture(autouse=True)
def isolate_disclosures(monkeypatch):
    monkeypatch.setattr(chip.documents, "active_book", lambda _: None)


def _provider(case, monkeypatch, reserve):
    monkeypatch.setattr(chip.quotes, "Provider", Provider)
    monkeypatch.setattr(chip.quotes, "initialize", lambda: {"maximum_provider_requests_per_command": 15})
    monkeypatch.setattr(chip.quotes, "permission", lambda: case.row)
    monkeypatch.setattr(chip.quotes, "get_settings", chip.get_settings)
    monkeypatch.setattr(chip.quotes, "now", chip.now)
    monkeypatch.setattr(tushare_access, "reserve_free", reserve)


def test_daily_and_rolling_read_back_independently_with_only_daily_granted(case, trial_close, tmp_path, monkeypatch):
    case.row["authorized_api_names"] = ["daily"]
    book, _ = chip._disclosed(case.time)
    for report in book["reports"].values():
        report["published_on"] = "2026-12-01"
    for stock in book["top10"]:
        stock["combined_pct"] = "5"
    monkeypatch.setattr(source, "_disclosed", lambda _: (book, None))
    monkeypatch.setattr(source, "registry", lambda _: case.row)
    monkeypatch.setattr(source, "now", chip.now)
    monkeypatch.setattr(patrol, "now", chip.now)
    monkeypatch.setattr(rolling, "DEFAULT_DIRECTORY", case.storage)
    monkeypatch.setattr(rolling, "roster", lambda *_: dict(current_matches=[], gaps=[], sources={}))
    requests, slots = [], []
    ctx = source.context(case.time)
    days = [d.replace("-", "") for d in ctx["days"]]

    def reserve(api, params, rate):
        tushare_access.require_free(api, params)
        slots.append((api, rate))

    def prices(request):
        body = json.loads(request.content)
        assert body["api_name"] == "daily"
        params = body["params"]
        requested = [params["trade_date"]] if "trade_date" in params else days
        requests.append((params["ts_code"], len(requested)))
        items = [[params["ts_code"], day, 100, 100, 0, 1000] for day in requested]
        return httpx.Response(200, json=dict(code=0, data=dict(fields=chip.FIELDS, items=items, has_more=False)))

    client = httpx.Client
    monkeypatch.setattr(chip.quotes.httpx, "Client", lambda **kw: client(transport=httpx.MockTransport(prices), **kw))
    _provider(case, monkeypatch, reserve)
    home = tmp_path / "series"
    first = command.prefetch_trial_close(chip.CODE, period=DAY)
    assert first["observed"] == 10 and first["status"] == "PENDING"
    count, pending, retry = patrol.collect(ctx, case.time + timedelta(seconds=45), home=home)
    assert count == 10 and len(pending) == 12 and set(pending.values()) == {"PAID_API_DISABLED"}
    assert retry is None and slots == [("daily", 45)] * 20
    assert requests == [(stock, length) for length in (1, 6) for stock in chip.SYMBOLS[1:]]
    verified = rolling.seal(ctx, case.time, home=home)
    assert verified["status"] == "REVIEW" and len(verified["refs"]) == 10 and not verified["formal"]
    assert verified["brief"]["top10"]["combined_pp"] == 0 and verified["brief"]["etf"] is None
    assert verified["overlap_checks"] == {stock: [DAY] for stock in chip.SYMBOLS[1:]}
    assert not (home / "windows").exists()
    assert patrol.collect(ctx, case.time + timedelta(seconds=45), home=home) == (0, pending, None)
    assert chip.run(DAY)["observed"] == 10 and len(slots) == len(requests) == 20


@pytest.mark.parametrize("daily_only", [False, True])
def test_paid_indices_and_etf_never_block_daily_or_consume_attempts(case, trial_close, daily_only):
    if daily_only:
        case.row["authorized_api_names"] = ["daily"]
    for _ in range(2):
        result = command.prefetch_trial_close(chip.CODE, period=DAY)
        assert result["status"] == "PENDING" and result["observed"] == 10 and result["expected"] == 14
        assert result["missing"] == [*command.SYMBOLS[chip.CODE], chip.TARGET]
        assert not result.get("retry_at") and not result["exchange"]["ready_for_recheck"]
        reason = "NO_PERMISSION" if daily_only else "PAID_API_DISABLED"
        assert {r["reason"] for r in result["indices"]["items"]} == {reason}
        assert result["exchange"]["rows"][chip.TARGET] == dict(api="fund_daily", status=reason)
        assert [r[:2] for r in case.calls] == [("daily", stock) for stock in chip.SYMBOLS[1:]]
        assert len(list((case.storage / "attempts").glob("*.json"))) == 10
        assert len(list((case.storage / chip.SECTION).glob("*.json"))) == 10
        assert not (case.storage / "first").exists()


def test_old_paid_receipts_replay_but_previous_empty_etf_is_not_retried(case, trial_close, monkeypatch):
    with monkeypatch.context() as old:
        old.setattr(tushare_access, "is_free", lambda _: True)
        case.bad = "empty_" + chip.TARGET
        before = command.prefetch_trial_close(chip.CODE, period=DAY)
    assert before["missing"] == [chip.TARGET] and before["retry_at"]
    assert len(case.calls) == 14
    prior = {p: p.read_bytes() for p in (case.storage / "attempts").glob("*.json")}
    case.time += timedelta(hours=1)
    case.bad = None
    result = command.prefetch_trial_close(chip.CODE, period=DAY)
    assert result["indices"] == before["indices"] and result["observed"] == 13
    assert result["missing"] == [chip.TARGET] and not result.get("retry_at")
    assert result["exchange"]["rows"][chip.TARGET]["status"] == "PAID_API_DISABLED"
    assert len(case.calls) == 14 and all(p.read_bytes() == raw for p, raw in prior.items())


def test_stock_retry_keeps_original_wait_and_missing_paid_rows(case, trial_close):
    case.bad = "empty_" + chip.SYMBOLS[2]
    first = command.prefetch_trial_close(chip.CODE, period=DAY)
    assert first["observed"] == 9 and first["retry_at"] == (case.time + timedelta(hours=1)).isoformat()
    case.bad = None
    case.time += timedelta(minutes=59)
    assert command.prefetch_trial_close(chip.CODE, period=DAY)["observed"] == 9 and len(case.calls) == 10
    case.time += timedelta(minutes=1)
    assert command.prefetch_trial_close(chip.CODE, period=DAY)["observed"] == 10
    assert len(case.calls) == 11 and case.calls[-1][1] == chip.SYMBOLS[2]


@pytest.mark.parametrize("failure", ["position", "quota", "deadline"])
def test_free_request_stopped_before_wire_does_not_spend_attempt(case, monkeypatch, failure):
    calls = []

    def reserve(api, params, rate):
        calls.append((api, params["ts_code"], rate))
        if failure == "position":
            case.positive = False
        elif failure == "quota":
            raise tushare_access.TushareAccessDenied("FREE_DAILY_LIMIT")
        else:
            case.time += timedelta(hours=7)

    _provider(case, monkeypatch, reserve)
    monkeypatch.setattr(chip.quotes.httpx, "Client", lambda **kw: pytest.fail("不应发送"))
    if failure == "deadline":
        with pytest.raises(TimeoutError):
            chip.acquire()
    else:
        result = chip.acquire()
        assert result["network_requests"] == result["observed"] == 0
        assert result["stopped"] == ("DENIED" if failure == "position" else "FREE_DAILY_LIMIT")
    assert calls == [("daily", chip.SYMBOLS[1], 45)]
    assert not (case.storage / "attempts").exists() and not (case.storage / chip.SECTION).exists()
