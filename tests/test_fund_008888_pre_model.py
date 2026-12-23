"""用隔离派发库检查 Codex 启动前的决策；不向模型或真实基金任务发送请求。"""

import json
import sqlite3
from contextlib import closing
from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from app.commands import fund_008888_pre_model as hook
from app.commands import fund_daily_gate as gate
from app.commands import fund_daily_start_check as start
from app.services import fund_008888_document_watch as documents
from app.services import fund_008888_schedule as schedule
from app.services.direction_1d_protocol import digest
from app.services.fund_exposure_common import read, save
from app.services.prediction_features import public_calendar

EVENT = dict(session_id="scheduled-008888-thread", source="startup", cwd=str(hook.ROOT), hook_event_name="SessionStart")
SAT = datetime(2026, 12, 26, 0, 27, 40, tzinfo=hook.ZONE)
MON = SAT + timedelta(days=2)


def registration(home, at, code="008888", session=EVENT["session_id"], workspace=hook.ROOT):
    path = home / "sqlite/codex.db"
    path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(path)) as db:
        db.execute("CREATE TABLE automation_runs(automation_id,thread_id,source_cwd,created_at)")
        db.execute("INSERT INTO automation_runs VALUES(?,?,?,?)",
                   (code, session, str(workspace), int(at.timestamp() * 1000)))
        db.commit()


def check(tmp_path, at, event=EVENT):
    return hook.decide(event, home=tmp_path, at=at, gate=tmp_path / "gate")


def test_schedule_consistent_with_all_fund_valuation_days():
    fund = dict(fund_code="008888", fund_name="华夏国证半导体芯片ETF联接C", fund_type="STOCK")
    sessions = {day for day in public_calendar(fund).sessions if day.year == 2026}
    dates = [date(2026, 1, 1) + timedelta(days=n) for n in range(365)]
    trading = {day for day in dates if schedule.classify(day)[0] == "TRADING_DAY"}
    assert trading == sessions and len(trading) == 242
    assert all(schedule.day_status(day) == "NON_TRADING_DAY" for day in set(dates) - trading)


@pytest.mark.parametrize(("day", "trading"), [
    ("2026-12-23", True), ("2026-12-25", True), ("2026-12-26", False),
    ("2026-12-27", False), ("2026-12-28", True), ("2026-12-30", True),
    ("2026-10-01", False), ("2026-10-05", False), ("2026-10-08", True),
    ("2026-02-14", False), ("2026-02-16", False),
])
def test_first_request_and_short_receipt(day, trading, tmp_path, monkeypatch):
    # 用真实的年内休市日验证同一钩子，不影响历史批次在真实环境中的原规则。
    monkeypatch.setattr(schedule, "EFFECTIVE", date(2026, 1, 1))
    at = datetime.fromisoformat(day + "T00:27:40+08:00")
    registration(tmp_path, at)
    submit = Mock()
    result = check(tmp_path, at.astimezone(UTC))
    if result is None:
        submit()
    assert submit.call_count == int(trading)
    path = tmp_path / "gate" / f"{day}.json"
    if trading:
        record = read(path)
        assert record["decision"] == "ALLOW" and record["status"] == "TRADING_DAY"
        assert record["session_hash"] == digest(EVENT["session_id"])
        return
    assert result["continue"] is False and "休市" in result["stopReason"]
    record = read(path)
    assert record["day"] == day and record["decision"] == "BLOCK"
    assert record["session_hash"] == digest(EVENT["session_id"]) and record["calendar_hash"]
    assert "session_id" not in record and record["fund_code"] == "008888"
    # 同日重复派发不能覆盖第一次拦截凭据。
    assert check(tmp_path, at + timedelta(seconds=1))["continue"] is False and read(path) == record


def test_history_preserved(tmp_path):
    at = SAT - timedelta(days=7)
    registration(tmp_path, at)
    assert check(tmp_path, at) is None
    schedule.require_research_day("008888", at.date())


@pytest.mark.parametrize("error", [ValueError("calendar hash"), FileNotFoundError(), KeyError("invalid")])
def test_invalid_or_missing_calendar_is_not_a_workday(tmp_path, monkeypatch, error):
    registration(tmp_path, MON)
    monkeypatch.setattr(schedule, "load_prediction_calendar", Mock(side_effect=error))
    assert check(tmp_path, MON)["continue"] is False
    record = read(tmp_path / "gate/2026-12-28.json")
    assert record["status"] == "CALENDAR_UNAVAILABLE" and record["calendar_hash"] is None
    with pytest.raises(ValueError, match="DAILY_START_CALENDAR_UNAVAILABLE"):
        schedule.require_research_day("008888", MON.date())


def test_new_year_without_verified_extension(tmp_path, monkeypatch):
    from app.services import trading_calendar

    at = datetime(2027, 1, 4, 0, 30, tzinfo=hook.ZONE)
    monkeypatch.setattr(trading_calendar, "EXTENSION_MANIFEST", tmp_path / "missing.json")
    registration(tmp_path, at)
    assert "待核" in check(tmp_path, at)["stopReason"]


def test_confirmed_trade_day_without_formal_window_is_not_a_holiday(tmp_path, monkeypatch):
    from app.services import trading_calendar
    from app.services.fund_daily_run_audit import calendar_status

    monkeypatch.setattr(trading_calendar, "EXTENSION_MANIFEST", tmp_path / "missing.json")
    at = MON.replace(day=31)
    registration(tmp_path, at)
    assert schedule.classify(at.date())[0] == "TRADING_DAY"
    answer = check(tmp_path, at)
    assert answer["continue"] is False and "正式预测日期待核" in answer["stopReason"]
    record = read(tmp_path / "gate/2026-12-31.json")
    assert record["calendar_hash"] and record["status"] == "PREDICTION_WINDOW_UNAVAILABLE"
    assert calendar_status("008888", at.date()) == record["status"]
    with pytest.raises(ValueError, match="DAILY_START_PREDICTION_WINDOW_UNAVAILABLE"):
        schedule.require_research_day("008888", at.date())
    # 模拟原窗口已取得下一估值日，无需改任务配置即可放行。
    monkeypatch.setattr(schedule, "window", lambda _: dict(base_nav_date="2026-12-31", target_nav_date="2027-01-04"))
    assert schedule.day_status(at.date()) == "TRADING_DAY"


@pytest.mark.parametrize(("day", "target"), [(25, "2026-12-28"), (28, "2026-12-29")])
def test_real_forecast_keeps_purchase_day_as_base(day, target):
    from app.services.prediction_window_v2 import fund_window, window

    at = MON.replace(day=day, minute=30, second=0)
    fund = dict(fund_code="008888", fund_name="华夏国证半导体芯片ETF联接C", fund_type="STOCK")
    actual = fund_window(window(at), public_calendar(fund))
    assert actual["base_nav_date"] == str(at.date()) and actual["target_nav_date"] == target


@pytest.mark.parametrize("change", [
    dict(session_id="another-chat"), dict(cwd="D:/different"), dict(source="resume"),
    dict(source="fork"), dict(source="compact"), dict(hook_event_name="Stop"),
])
def test_normal_chat_fork_resume_and_stop_untouched(tmp_path, change):
    registration(tmp_path, SAT)
    assert check(tmp_path, SAT, dict(EVENT, prompt="Automation ID: 008888", **change)) is None
    assert not (tmp_path / "gate").exists()


@pytest.mark.parametrize("code", ["002112", "017437", "other"])
def test_other_automations_unchanged(tmp_path, code):
    registration(tmp_path, SAT, code=code)
    assert check(tmp_path, SAT) is None
    schedule.require_research_day(code, SAT.date())


def test_first_binding_may_arrive_after_thread(tmp_path, monkeypatch):
    path = tmp_path / "sessions" / ("rollout-" + EVENT["session_id"] + ".jsonl")
    path.parent.mkdir()
    path.write_text(json.dumps(dict(type="session_meta", payload=dict(
        thread_source="automation", id=EVENT["session_id"]))) + "\n", encoding="utf-8")
    monkeypatch.setattr(hook, "sleep", lambda _: registration(tmp_path, SAT))
    assert not check(tmp_path, SAT, dict(EVENT, transcript_path=str(path)))["continue"]


@pytest.mark.parametrize(("source", "trigger", "code", "block"), [
    ("automation", "automation_cron_scheduled", "008888", True),
    ("automation", "automation_cron_scheduled", "017437", False),
    ("automation", "user", "008888", False),
    ("user", "automation_cron_scheduled", "008888", False),
])
def test_missing_dispatch_db_only_stops_identified_cron(tmp_path, monkeypatch, source, trigger, code, block):
    path = tmp_path / "sessions" / ("rollout-" + EVENT["session_id"] + ".jsonl")
    path.parent.mkdir()
    rows = [
        dict(type="session_meta", payload=dict(thread_source=source, id=EVENT["session_id"])),
        dict(type="event_msg", payload=dict(type="task_started", turn_attribution=dict(turn_trigger=trigger))),
        dict(type="response_item", payload=dict(type="function_call_output",
                                               output="Automation: test\nAutomation ID: " + code + "\n")),
    ]
    path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
    monkeypatch.setattr(hook, "sleep", lambda _: None)
    result = check(tmp_path, SAT, dict(EVENT, transcript_path=str(path)))
    if block:
        assert result["continue"] is False and "派发登记待核" in result["stopReason"]
    else:
        assert result is None


def test_first_day_after_long_holiday_finds_last_research(tmp_path, monkeypatch):
    from app.services import fund_ready_index_precision

    monkeypatch.setattr(schedule, "EFFECTIVE", date(2026, 1, 1))
    monkeypatch.setattr(fund_ready_index_precision, "owner_id", lambda: "test")
    at = MON.replace(month=2, day=24)
    for day in (13, 14):
        previous = at.replace(day=day)
        path = tmp_path / start.single_run_name(previous, "008888") / "commander-next.json"
        save(path, dict(identity=dict(day=str(previous.date()), scope=["008888"], owner_hash=digest("test")),
                        funds=[dict(fund_code="008888", remaining=["open"])], checked_at=previous.isoformat()))
    assert start._prior(tmp_path, "008888", at) == dict(day="2026-02-13", open_items=1, historical_only=True)


def test_damaged_receipt_does_not_allow_model(tmp_path, monkeypatch):
    registration(tmp_path, SAT)
    monkeypatch.setattr(hook, "_receipt", Mock(side_effect=OSError("do not print")))
    answer = check(tmp_path, SAT)
    assert answer["continue"] is False and "do not print" not in str(answer)


def test_start_and_arm_independently_block_before_wait_or_initialization(tmp_path, monkeypatch):
    monkeypatch.setattr(start, "now", lambda: SAT)
    monkeypatch.setenv("CODEX_THREAD_ID", EVENT["session_id"])
    monkeypatch.setattr(start, "sleep", lambda *_: pytest.fail("should not wait"))
    monkeypatch.setattr(start, "_dispatch", lambda *_: pytest.fail("should not initialize"))
    with pytest.raises(ValueError, match="DAILY_START_NON_TRADING_DAY"):
        start.inspect_start("008888")
    with pytest.raises(ValueError, match="DAILY_START_NON_TRADING_DAY"):
        gate.arm(SimpleNamespace(fund_code="008888", run_dir=None), SAT, "unused", tmp_path / "armed.json")
    assert not (tmp_path / "armed.json").exists()


def test_background_on_weekend_is_independent(tmp_path, monkeypatch):
    # 研究休市时原登录巡检仍按自己的时间表判断正份额、取目录并保留回执。
    from tests.test_fund_008888_document_watch import Fixture

    registration(tmp_path, SAT)
    assert check(tmp_path, SAT)["continue"] is False
    x = Fixture(tmp_path / "documents")
    x.at = SAT.replace(hour=7)
    monkeypatch.setattr(documents, "HOME", x.root)
    assert x.run()["status"] == "CHECKED" and len(x.scans[0][1]) == 16
    assert x.daily()["as_of"].startswith("2026-12-26")
