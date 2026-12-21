"""原轮计量只使用临时日志和隔离索引。"""

import json
import sqlite3
from contextlib import closing
from datetime import UTC, timedelta

import pytest
from app.services.fund_daily_token_meter import measure
from tests.test_fund_daily_resource_tokens import LATER, _append, _trace
from tests.test_fund_daily_resources import AT, CHILD, DAY, MAIN, OTHER, _counter, _header, _home, _line, _value

TICKET = dict(fund_code="002112", thread_id=MAIN, day=str(DAY), armed_at=AT.isoformat())


def test_only_bound_threads_incremental_replay_and_privacy(tmp_path):
    home = _home(tmp_path)
    _append(home, MAIN, _line("response_item", content="never-report-text"), _counter(2, at=LATER))
    _append(home, OTHER, _counter(100))
    first = measure(TICKET, AT.astimezone(UTC), home=home)
    assert first["status"] == "OBSERVED" and first["total_tokens"] == 22 and first["events"] == 2
    assert first["input_tokens"] == 20 and first["output_tokens"] == 2 and first["children"] == 1
    assert first["cached_input_tokens"] == 14 and first["uncached_input"] == 6
    for private in ("never-report-text", "rollout-", "model-one", OTHER):
        assert private not in json.dumps(first)
    second = measure(TICKET, LATER, home=home, previous=first["cursor"])
    assert second["total_tokens"] == 33 and second["bytes_read"] == len(_counter(2, at=LATER))
    replay = measure(TICKET, LATER, home=home, previous=second)
    assert replay == dict(second, bytes_read=0)
    assert measure(TICKET, AT, home=home, previous=second) == first


def test_nested_children_and_explicit_aggregation_no_double_charge(tmp_path):
    home = _home(tmp_path)
    with closing(sqlite3.connect(home / "state_5.sqlite")) as db, db:
        db.executemany("INSERT INTO thread_spawn_edges VALUES (?,?)", [(MAIN, CHILD), (CHILD, OTHER)])
    with closing(sqlite3.connect(home / "sqlite/codex.db")) as db, db:
        db.execute("INSERT INTO automation_runs SELECT * FROM automation_runs")
    first = measure(TICKET, AT, home=home)
    assert first["total_tokens"] == 33 and first["children"] == 2
    _append(home, MAIN, _line("event_msg", LATER, type="token_count",
                              info=dict(total_token_usage=_value(4), included_thread_ids=[CHILD])))
    current = measure(TICKET, LATER, home=home, previous=first)
    assert current["status"] == "OBSERVED" and current["total_tokens"] == 44
    assert measure(TICKET, LATER, home=home, previous=current) == dict(current, bytes_read=0)


@pytest.mark.parametrize("field", ["accepted_at", "paused_at", "skipped_at"])
def test_closed_ticket_excludes_followups_in_original_thread(tmp_path, field):
    home = _home(tmp_path)
    _append(home, MAIN, _counter(20, at=LATER))
    closed = dict(TICKET, enabled=False, **{field: AT.isoformat()})
    result = measure(closed, LATER, home=home)
    assert result["status"] == "OBSERVED" and result["total_tokens"] == 22
    assert measure(TICKET, LATER, home=home, previous=result)["total_tokens"] == 231


def test_split_scheduled_start_and_rerun_in_same_thread(tmp_path):
    home = _home(tmp_path)
    for tid in (MAIN, CHILD):
        before = AT.replace(hour=0) - timedelta(seconds=1)
        _trace(home, tid).write_bytes(_header(tid) + _counter(10, 10, before)
                                      + _counter(13, at=AT - timedelta(minutes=1))
                                      + _counter(14, at=AT.astimezone(UTC))
                                      + _counter(16, at=LATER))
    ticket = dict(TICKET, armed_at=LATER.isoformat())
    scheduled = measure(ticket, LATER, home=home)
    assert scheduled["total_tokens"] == 66 and scheduled["events"] == 4
    manual = measure(dict(ticket, independent_rerun=True), LATER, home=home, previous=scheduled)
    assert manual["total_tokens"] == 44 and manual["events"] == 2 and manual["bytes_read"] > 0


@pytest.mark.parametrize("edge", [(OTHER, CHILD), (CHILD, MAIN), (OTHER, MAIN)])
def test_reject_cycles_and_parents_outside_the_run(tmp_path, edge):
    home = _home(tmp_path)
    with closing(sqlite3.connect(home / "state_5.sqlite")) as db, db:
        db.execute("INSERT INTO thread_spawn_edges VALUES (?,?)", edge)
    value = measure(TICKET, AT, home=home)
    assert value["status"] == "UNKNOWN" and value["total_tokens"] is None and value["bytes_read"] == 0


@pytest.mark.parametrize("ticket,at", [
    (dict(TICKET, fund_code="008888"), AT), (dict(TICKET, thread_id=OTHER), AT),
    (dict(TICKET, armed_at=AT.replace(tzinfo=None).isoformat()), AT), (TICKET, AT.replace(tzinfo=None)),
    (TICKET, AT - timedelta(seconds=1)), (TICKET, AT + timedelta(days=1)), ({}, AT),
])
def test_invalid_ticket_and_dispatch_mismatch_are_not_zero(tmp_path, ticket, at):
    result = measure(ticket, at, home=_home(tmp_path))
    assert result["status"] == "UNKNOWN" and result["total_tokens"] is None and result["bytes_read"] == 0


def test_dispatch_other_than_bound_root_is_rejected(tmp_path):
    home = _home(tmp_path)
    with closing(sqlite3.connect(home / "sqlite/codex.db")) as db, db:
        db.execute("INSERT INTO automation_runs VALUES (?,?,?,?)",
                   ("008888", CHILD, int(AT.timestamp()) * 1000, "done"))
    assert measure(TICKET, AT, home=home)["status"] == "UNKNOWN"


def test_truncated_trace_pending_tail_and_read_budget(tmp_path):
    home = _home(tmp_path)
    _append(home, MAIN, _counter(2)[:-1])
    bounded = measure(TICKET, AT, home=home, budget=130)
    assert bounded["status"] == "UNKNOWN" and bounded["bytes_read"] <= 130
    pending = measure(TICKET, AT, home=home, previous=bounded)
    assert pending["status"] == "PARTIAL" and pending["total_tokens"] == 22
    _append(home, MAIN, b"\n")
    full = measure(TICKET, AT, home=home, previous=pending)
    assert full["status"] == "OBSERVED" and full["total_tokens"] == 33
    _trace(home, MAIN).write_bytes(_header(MAIN) + _counter(1))
    replaced = measure(TICKET, AT, home=home, previous=full)
    assert replaced["status"] == "PARTIAL" and "TRACE_REPLACED" in replaced["issues"]
    assert replaced["total_tokens"] == 22


def test_missing_logs_identity_and_cursor_damage(tmp_path):
    assert measure(TICKET, AT, home=tmp_path)["status"] == "UNKNOWN"
    home = _home(tmp_path)
    previous = measure(TICKET, AT, home=home)
    previous["cursor"]["traces"][MAIN]["models"]["unknown"]["total_tokens"] = 999999
    result = measure(TICKET, AT, home=home, previous=previous)
    assert result["total_tokens"] == 22 and result["bytes_read"] > 0
    _trace(home, CHILD).write_bytes(_header(OTHER) + _counter(50, 50))
    result = measure(TICKET, AT, home=home, previous=result)
    assert result["status"] == "PARTIAL" and result["total_tokens"] == 11
    _trace(home, MAIN).write_bytes(_header(OTHER) + _counter(50, 50))
    assert measure(TICKET, AT, home=home)["status"] == "UNKNOWN"


def test_no_counter_and_reset_are_never_replayed(tmp_path):
    home = _home(tmp_path)
    for tid in (MAIN, CHILD):
        _trace(home, tid).write_bytes(_header(tid))
    result = measure(TICKET, AT, home=home)
    assert result["status"] == "UNKNOWN" and result["total_tokens"] is None
    _append(home, MAIN, _counter(5, 5), _counter(1), _counter(5, 5))
    _append(home, CHILD, _counter(1))
    result = measure(TICKET, AT, home=home, previous=result)
    assert result["status"] == "PARTIAL" and result["total_tokens"] == 11
    assert "RESET_OR_MISSING" in result["issues"]


def test_storage_error_reaches_existing_stop_writes_handler(tmp_path, monkeypatch):
    def failure(*args):
        exc = sqlite3.OperationalError("unavailable")
        exc.sqlite_errorcode = sqlite3.SQLITE_IOERR_READ
        raise exc

    monkeypatch.setattr("app.services.fund_daily_token_meter._sources", failure)
    with pytest.raises(OSError, match="TOKEN_INDEX_STORAGE_FAILURE"):
        measure(TICKET, AT, home=tmp_path)
