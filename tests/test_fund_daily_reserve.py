"""仅用隔离票据和匿名增量验证预留。首日数值来自事故记录，不依赖本机账户。"""

import json
import sqlite3
import sys
from contextlib import closing
from datetime import timedelta

import pytest
from app.commands import fund_daily_gate as gate
from app.services import fund_daily_execution as execution
from app.services import fund_daily_guard as guard
from app.services.fund_daily_execution_view import guard_line
from app.services.fund_daily_stop_receipt import PROTOCOL
from app.services.fund_daily_token_meter import RESERVE_POLICY, measure
from app.services.fund_exposure_common import read
from tests.test_fund_daily_guard import counter, incomplete
from tests.test_fund_daily_r05_stop import AT, scenario, write  # noqa: F401
from tests.test_fund_daily_resource_tokens import _append, _trace
from tests.test_fund_daily_resources import AT as STAMP
from tests.test_fund_daily_resources import CHILD, MAIN, _counter, _header, _home


def test_reserve_applies_only_to_new_original_enforced_tickets(monkeypatch):
    monkeypatch.delenv("FUND_DAILY_PROGRESS_GATE", raising=False)
    base = dict(day="2026-12-21", fund_code="008888", stop_protocol=PROTOCOL)
    for change in ({"day": "2026-12-20"}, {"fund_code": "002112"}, {"fund_code": "017437"},
                   {"independent_rerun": True}, {"stop_protocol": "other"}):
        old = {**base, **change}
        guard.configure(old)
        assert "token_reserve" not in old
    for mode in ("observe", "off"):
        monkeypatch.setenv("FUND_DAILY_PROGRESS_GATE", mode)
        ticket = dict(base)
        guard.configure(ticket)
        assert "token_reserve" not in ticket
    monkeypatch.setenv("FUND_DAILY_PROGRESS_GATE", "enforce")
    guard.configure(base)
    assert base["token_reserve"] == RESERVE_POLICY == "RECENT_MAIN_3_V2"


def test_meter_keeps_only_three_main_deltas_not_pre_dispatch_child_or_replay(tmp_path):
    home = _home(tmp_path)
    with closing(sqlite3.connect(home / "sqlite/codex.db")) as db, db:
        db.execute("UPDATE automation_runs SET automation_id='008888'")
    ticket = dict(day=str(STAMP.date()), armed_at=STAMP.isoformat(), fund_code="008888", thread_id=MAIN,
                  token_reserve=RESERVE_POLICY)
    first = STAMP - timedelta(seconds=1)
    later = STAMP + timedelta(seconds=1)
    _trace(home, MAIN).write_bytes(_header(MAIN) + _counter(10, 10, first)
                                   + _counter(11) + _counter(11) + _counter(13, 2)
                                   + _counter(16, 3, later) + _counter(20, 4, later))
    _append(home, CHILD, _counter(50, 49, later))
    a = measure(ticket, STAMP, home=home)
    assert a["recent_main_tokens"] == [11, 22] and a["total_tokens"] == 44
    b = measure(ticket, later, home=home, previous=a)
    assert b["status"] == "OBSERVED" and b["recent_main_tokens"] == [22, 33, 44]
    assert b["total_tokens"] == 660 and b["events"] == 6
    assert "recent_main_tokens" not in b["cursor"]["traces"][CHILD]
    assert measure(ticket, later, home=home, previous=b) == dict(b, bytes_read=0)
    assert measure(ticket, STAMP, home=home, previous=b) == a
    old = dict(ticket)
    old["token_reserve"] = "RECENT_MAIN_3_V1"
    assert measure(old, later, home=home)["recent_main_tokens"] == [22, 33, 44]
    del old["token_reserve"]
    assert "recent_main_tokens" not in measure(old, later, home=home)


@pytest.fixture
def reserved(scenario, monkeypatch):  # noqa: F811
    s = scenario
    monkeypatch.delenv("FUND_DAILY_PROGRESS_GATE")
    monkeypatch.setattr(guard, "START", s.ticket["day"])
    monkeypatch.setattr(guard, "RESERVE_START", s.ticket["day"])
    s.usage, s.calls = counter(monkeypatch, 169_598)
    s.usage.update(recent_main_tokens=[28_374, 30_233, 34_255])
    guard.configure(s.ticket)
    write(s.path, s.ticket)
    s.opening = guard.checkpoint(s.folder, s.ticket, AT, "arm", create=True)
    return s


@pytest.mark.parametrize("total,recent,estimate,reserve,checking,reply", [
    (204_359, [36_495, 38_456, 38_888], 40_085, 81_367, 39_441, 39_640),
    (204_882, [30_233, 34_255, 35_284], 37_810, 78_146, 38_155, 39_596),
], ids=["2026-12-20", "2026-12-21"])
def test_actual_usage_curve_preserves_inflight_check_and_final_response(
        reserved, monkeypatch, capsys, total, recent, estimate, reserve, checking, reply):
    s = reserved
    incomplete(s)
    assert s.opening["status"] == "OPEN" and s.opening["new_work_tokens"] == 53_069
    s.usage.update(total_tokens=total, recent_main_tokens=recent)
    monkeypatch.setattr(sys, "argv", ["gate", "--action", "check", "--fund-code", s.code])
    with pytest.raises(SystemExit) as stopped:
        gate.main()
    assert stopped.value.code == 2
    line = json.loads(capsys.readouterr().out)
    assert line["status"] == "PAUSED_TOKEN_RESERVE" and line["stop_new_work"]
    remaining = guard.LIMIT - total
    assert line["estimated_next_tokens"] == estimate and line["remaining_tokens"] == remaining
    assert 0 < remaining - reserve < estimate
    assert line["reserve_tokens"] == reserve and line["new_work_tokens"] == 0
    assert f"{remaining:,}" in guard_line(line) and f"{reserve:,}" in guard_line(line)
    # 回放只留未入账的检查和原简短答复，不再发一次收尾检查。
    projected = total + checking + reply
    assert projected < guard.LIMIT
    s.usage.update(total_tokens=projected, recent_main_tokens=[recent[-1], checking, reply])
    assert s.hook()["continue"] is False
    result = read(s.folder / "last-stop-check.json")
    assert result["status"] == "PAUSED_TOKEN_RESERVE" and not result["accepted"]
    assert result["status"] in execution.TERMINAL and "continuation" not in result
    assert result["guard"]["total_tokens"] == projected and not read(s.path)["enabled"]


def test_original_bound_policy_keeps_its_reserve_threshold(reserved):
    s = reserved
    legacy = dict(s.ticket, token_reserve="RECENT_MAIN_3_V1")
    assert guard._key(legacy) != guard._key(s.ticket)
    assert guard.current(s.folder, legacy)["status"] == "PAUSED_METER"
    s.usage.update(total_tokens=204_882, recent_main_tokens=[30_233, 34_255, 35_284])
    data = {}
    first = guard._spend(data, legacy, AT, "check")
    assert first["status"] == "CONSERVE" and first["new_work_tokens"] == 16_972
    s.usage.update(total_tokens=243_037, recent_main_tokens=[34_255, 35_284, 38_155])
    assert guard._spend(data, legacy, AT, "check")["status"] == "PAUSED_TOKEN_RESERVE"


def test_audited_completion_does_not_need_room_for_new_work(reserved):
    s = reserved
    s.seal()
    s.usage.update(total_tokens=260_000, recent_main_tokens=[30_000] * 3)
    assert s.hook() == {}
    record = read(s.folder / "last-stop-check.json")
    assert record["status"] == "ACCEPTED" and record["accepted"]
    assert record["guard"]["status"] == "PAUSED_TOKEN_RESERVE"


def test_reserve_is_sticky_but_does_not_mask_an_actual_limit(reserved):
    s = reserved
    def one(total, recent):
        s.usage.update(total_tokens=total, recent_main_tokens=recent)
        return guard.before_work(s.directory, s.clock[0], "check")
    assert one(209_999, [30_000] * 3)["new_work_tokens"] == 30_001
    exact = one(210_000, [30_000] * 3)
    assert exact["status"] == "CONSERVE" and exact["new_work_tokens"] == 30_000
    assert one(210_001, [30_000] * 3)["status"] == "PAUSED_TOKEN_RESERVE"
    after = one(243_000, [1000] * 3)
    assert after["new_work_tokens"] == 0 and after["status"] == "PAUSED_TOKEN_RESERVE"
    assert one(300_000, [19_000] * 3)["status"] == "PAUSED_TOKEN_LIMIT"


@pytest.mark.parametrize("bad", [[], [0], [True], [1.2], [-1], [250_000], [1] * 4, None])
def test_unverifiable_reserve_does_not_invent_zero_cost(reserved, bad):
    s = reserved
    s.usage.update(recent_main_tokens=bad)
    result = guard.before_work(s.directory, s.clock[0], "check")
    assert result["status"] == "PAUSED_METER" and "remaining_tokens" not in result


def test_reserve_cannot_be_disabled_by_changing_a_bound_ticket(reserved):
    s = reserved
    changed = dict(s.ticket)
    del changed["token_reserve"]
    assert guard.current(s.folder, changed)["status"] == "PAUSED_METER"
    changed["token_reserve"] = "invalid"
    assert guard.current(s.folder, changed)["status"] == "PAUSED_METER"
