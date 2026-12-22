"""用临时调度索引和匿名计数核对 008888 首次开票，不读取当前会话。"""

import sqlite3
from contextlib import closing
from datetime import timedelta

import pytest
from app.services import fund_daily_guard as guard
from app.services.fund_daily_stop_receipt import PROTOCOL
from tests.test_fund_daily_resource_tokens import _append, _trace
from tests.test_fund_daily_resources import AT, CHILD, MAIN, OTHER, _counter, _header, _home

START = AT.replace(day=22)
BIND = START + timedelta(minutes=1)


@pytest.fixture
def opening(tmp_path, monkeypatch):
    home = _home(tmp_path)
    monkeypatch.setenv("CODEX_HOME", str(home))
    monkeypatch.setenv("FUND_DAILY_PROGRESS_GATE", "enforce")
    with closing(sqlite3.connect(home / "sqlite/codex.db")) as db, db:
        db.execute("UPDATE automation_runs SET automation_id='008888',created_at=?", (int(START.timestamp() * 1000),))
    with closing(sqlite3.connect(home / "state_5.sqlite")) as db, db:
        db.execute("UPDATE thread_spawn_edges SET parent_thread_id=?", (OTHER,))
    _trace(home, MAIN).write_bytes(_header(MAIN))
    ticket = dict(day=str(START.date()), fund_code="008888", thread_id=MAIN, run_dir=str(tmp_path / "run"),
                  armed_at=START.isoformat(), stop_protocol=PROTOCOL, enabled=True, identity=None)
    guard.configure(ticket)
    assert ticket["token_reserve"] == guard.RESERVE_POLICY
    return home, ticket


def test_only_verified_main_can_defer_first_counter_until_binding(opening):
    home, ticket = opening
    data = {}
    first = guard._spend(data, ticket, START, "arm")
    assert first["status"] == "CONSERVE" and not first["stop_new_work"]
    assert first["meter"] == "UNKNOWN" and first["total_tokens"] is None and "new_work_tokens" not in first
    _append(home, MAIN, _counter(1, at=BIND))
    bound = guard._spend(data, dict(ticket, identity={"scope": ["008888"]}), BIND, "arm")
    assert bound["status"] == "OPEN" and bound["events"] == 1 and bound["total_tokens"] == 11
    assert bound["reserve_tokens"] == 22 and bound["new_work_tokens"] == guard.LIMIT - 33


@pytest.mark.parametrize("bound", [False, True])
def test_late_counter_cannot_defer_again_or_resume_after_pause(opening, bound):
    home, ticket = opening
    data = {}
    guard._spend(data, ticket, START, "arm")
    if bound:
        ticket["identity"] = {"scope": ["008888"]}
    assert guard._spend(data, ticket, BIND, "arm")["status"] == "PAUSED_METER"
    _append(home, MAIN, _counter(1, at=BIND))
    assert guard._spend(data, ticket, BIND, "check")["stop_new_work"]


@pytest.mark.parametrize("fault", ["dispatch", "wrong_thread", "empty", "truncated", "child", "partial", "reset"])
def test_unknown_or_faulty_measurement_blocks_initialization(opening, fault):
    home, ticket = opening
    if fault == "dispatch":
        with closing(sqlite3.connect(home / "sqlite/codex.db")) as db, db:
            db.execute("UPDATE automation_runs SET automation_id='002112'")
    elif fault == "wrong_thread":
        _trace(home, MAIN).write_bytes(_header(OTHER))
    elif fault == "empty":
        _trace(home, MAIN).write_bytes(b"")
    elif fault == "truncated":
        _append(home, MAIN, _counter(1, at=START)[:-1])
    elif fault in {"child", "partial"}:
        with closing(sqlite3.connect(home / "state_5.sqlite")) as db, db:
            db.execute("UPDATE thread_spawn_edges SET parent_thread_id=?", (MAIN,))
        _trace(home, CHILD).write_bytes(_header(CHILD))
        if fault == "partial":
            _append(home, MAIN, _counter(1, at=START))
    elif fault == "reset":
        _append(home, MAIN, _counter(2, 2, START), _counter(1, 1, START))
    result = guard._spend({}, ticket, START, "arm")
    assert result["status"] == "PAUSED_METER" and result["stop_new_work"]
    assert result["total_tokens"] == (11 if fault == "partial" else None)


@pytest.mark.parametrize("code,policy", [("008888", "RECENT_MAIN_3_V1"), ("002112", None), ("017437", None)])
def test_other_tickets_retain_original_first_arm_rule(opening, code, policy):
    _, ticket = opening
    ticket.update(fund_code=code)
    if policy:
        ticket["token_reserve"] = policy
    else:
        ticket.pop("token_reserve")
    first = guard._spend({}, ticket, START, "arm")
    assert first["status"] == "CONSERVE" and first["total_tokens"] is None
