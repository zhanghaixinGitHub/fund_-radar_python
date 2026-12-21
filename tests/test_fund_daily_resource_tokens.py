"""R01 用量边界。只构造隔离的调度记录、父子关系和计数，不读真实会话。"""

import json
import sqlite3
from contextlib import closing
from datetime import timedelta

import pytest
from app.services.fund_daily_usage import MAX_LINE, scan_trace, totals, usage
from tests.test_fund_daily_resources import AT, CHILD, DAY, MAIN, OTHER, _counter, _header, _home, _line, _value

LATER = AT + timedelta(minutes=1)
TOMORROW = (AT + timedelta(days=1)).replace(hour=0)


def _trace(home, tid):
    return home / "sessions" / f"rollout-{tid}.jsonl"


def _append(home, tid, *lines):
    with _trace(home, tid).open("ab") as out:
        out.writelines(lines)


def test_rerun_in_original_thread_preserves_root_and_child_prefix(tmp_path):
    home = _home(tmp_path)
    for tid in (MAIN, CHILD):
        _append(home, tid, _line("turn_context", LATER, model="second"), _counter(2, at=LATER))
    prior = usage(home, DAY, {})
    assert prior["scheduled"]["total_tokens"] == 44
    paths = {}
    # 票据晚到，重跑边界及其后的增量归重跑。早于边界的只能归原调度。
    u = usage(home, DAY, prior["threads"], manual={MAIN: "002112"},
              manual_since={MAIN: LATER.isoformat()}, trace_paths=paths)
    assert u["scheduled"]["total_tokens"] == u["runs"][f"scheduled/{MAIN}"]["combined"]["total_tokens"] == 22
    assert u["runs"][f"manual/{MAIN}"]["combined"]["total_tokens"] == 22
    assert u["by_role"]["manual_child"]["total_tokens"] == u["funds"]["002112"]["main"]["total_tokens"] == 11
    assert list(u["threads"][MAIN]["minutes"]) == ["15:00"]
    assert set(u["by_model"]) == {"model-one"}
    assert paths == {t: _trace(home, t) for t in (MAIN, CHILD)} and "rollout-" not in json.dumps(u)
    replay = usage(home, DAY, u["threads"])
    assert replay["bytes_read"] == 0 and replay["runs"] == u["runs"] and not replay["issues"]


def test_rerun_without_boundary_never_relabels_known_dispatch(tmp_path):
    home = _home(tmp_path)
    base = usage(home, DAY, {})
    _append(home, MAIN, _counter(2, at=LATER))
    u = usage(home, DAY, base["threads"], manual={MAIN: "002112"})
    assert u["scheduled"] == base["scheduled"] and not u["by_role"]["manual"]["events"]
    assert "AMBIGUOUS_MANUAL_BOUNDARY" in u["issues"] and u["by_role"]["unknown"]["total_tokens"] == 11
    replay = usage(home, DAY, u["threads"], manual={MAIN: "002112"})
    assert replay["by_role"] == u["by_role"] and replay["bytes_read"] == 0


def test_archived_dispatch_preserves_verified_original_segment(tmp_path):
    home = _home(tmp_path)
    prior = usage(home, DAY, {})
    with closing(sqlite3.connect(home / "sqlite/codex.db")) as db, db:
        db.execute("UPDATE automation_runs SET created_at=0")
    _append(home, MAIN, _counter(2, at=LATER))
    u = usage(home, DAY, prior["threads"], manual={MAIN: "002112"}, manual_since={MAIN: LATER.isoformat()})
    assert u["scheduled"] == prior["scheduled"] and u["by_role"]["manual"]["total_tokens"] == 11
    assert u["bytes_read"] == len(_counter(2, at=LATER))


@pytest.mark.parametrize("rerun", [MAIN, OTHER])
def test_rerun_crosses_midnight_without_ticket_or_extra_read(tmp_path, rerun):
    home = _home(tmp_path)
    _append(home, rerun, _counter(2, at=LATER), _counter(3, at=TOMORROW))
    with closing(sqlite3.connect(home / "state_5.sqlite")) as db, db:
        db.execute("UPDATE threads SET updated_at=? WHERE id=?", (int(TOMORROW.timestamp()), rerun))
    u = usage(home, DAY, {}, manual={rerun: "002112"}, manual_since={rerun: LATER.isoformat()})
    assert u["by_role"]["manual"]["total_tokens"] == 11
    assert u["by_role"]["unknown"]["total_tokens"] == (11 if rerun == OTHER else 0)
    after = usage(home, TOMORROW.date(), {}, carry=u["threads"])
    assert after["scheduled"]["events"] == 0 and after["by_role"]["manual"]["total_tokens"] == 11
    assert after["bytes_read"] == len(_counter(3, at=TOMORROW))
    replay = usage(home, TOMORROW.date(), after["threads"])
    assert replay["bytes_read"] == 0 and replay["runs"] == after["runs"]


def test_duplicate_edges_nested_and_explicit_aggregate(tmp_path):
    home = _home(tmp_path)
    with closing(sqlite3.connect(home / "state_5.sqlite")) as db, db:
        db.executemany("INSERT INTO thread_spawn_edges VALUES (?,?)", [(MAIN, CHILD), (CHILD, OTHER)])
    with closing(sqlite3.connect(home / "sqlite/codex.db")) as db, db:
        db.execute("INSERT INTO automation_runs SELECT * FROM automation_runs")
    prior = usage(home, DAY, {})
    assert not prior["issues"] and prior["scheduled"]["total_tokens"] == 33
    # 不按相同计数猜测是否汇总。只有明确声明涵盖子树，才把对应子树移出合计。
    _append(home, MAIN, _line("event_msg", LATER, type="token_count",
                              info=dict(total_token_usage=_value(3), included_thread_ids=[CHILD])))
    u = usage(home, DAY, prior["threads"])
    assert u["by_role"]["included_child"]["total_tokens"] == 22
    assert u["scheduled"] == u["by_role"]["scheduled"] and u["scheduled"]["total_tokens"] == 33
    assert usage(home, DAY, u["threads"])["by_role"] == u["by_role"]


def test_conflicting_parents_do_not_assign_child_to_first_fund(tmp_path):
    home = _home(tmp_path)
    with closing(sqlite3.connect(home / "state_5.sqlite")) as db, db:
        db.execute("INSERT INTO thread_spawn_edges VALUES (?,?)", (OTHER, CHILD))
    with closing(sqlite3.connect(home / "sqlite/codex.db")) as db, db:
        db.execute("INSERT INTO automation_runs VALUES (?,?,?,?)",
                   ("008888", OTHER, int(AT.timestamp()) * 1000, "done"))
    u = usage(home, DAY, {}, include_other=True)
    assert "AMBIGUOUS_CHILD" in u["issues"] and u["by_role"]["unknown"]["total_tokens"] == 11
    assert u["scheduled"]["total_tokens"] == 22 and u["by_role"]["other"]["events"] == 0


def test_identity_failure_consumes_budget_and_never_exposes_path(tmp_path):
    home = _home(tmp_path)
    _trace(home, MAIN).write_bytes(_header(OTHER))
    n = len(_line("session_meta", id=OTHER))
    paths = {}
    u = usage(home, DAY, {}, budget=n, trace_paths=paths)
    assert not paths and u["bytes_read"] == n and u["scheduled"]["events"] == 0
    assert "002112/TRACE_INACCESSIBLE" in u["issues"] and "002112/INCOMPLETE_READ" in u["issues"]


def test_overlong_line_progress_and_invalid_cache_gap(tmp_path):
    path = tmp_path / "trace.jsonl"
    invalid = dict(_value(2), cached_input_tokens=21)
    path.write_bytes(_header(MAIN) + _counter(1) + _line("response_item", text="x" * (2 * MAX_LINE))
                     + _line("event_msg", type="token_count", info=dict(total_token_usage=invalid))
                     + _counter(3) + _counter(4))
    first, n = scan_trace(path, MAIN, DAY, None, MAX_LINE + 1024)
    assert first["pending"] and n == first["offset"]
    cur, n = scan_trace(path, MAIN, DAY, first, MAX_LINE + 1024)
    assert not cur["pending"] and cur["offset"] == n + first["offset"]
    assert {"INVALID_COUNTER", "MISSING_BASELINE"} <= set(cur["issues"])
    assert totals([cur])["total_tokens"] == 22


def test_replayed_old_counter_does_not_roll_back_watermark(tmp_path):
    path = tmp_path / "trace.jsonl"
    path.write_bytes(_header(MAIN) + _counter(1) + _counter(2, at=LATER) + _counter(1)
                     + _counter(2, at=LATER) + _counter(3, at=LATER))
    cur, _ = scan_trace(path, MAIN, DAY, None, 4096)
    assert totals([cur])["total_tokens"] == 33 and "OUT_OF_ORDER" in cur["issues"]


def test_aggregate_claim_is_scoped_to_the_correct_rerun(tmp_path):
    home = _home(tmp_path)
    _append(home, MAIN, _line("event_msg", LATER, type="token_count",
                              info=dict(total_token_usage=_value(3), includes_child_usage=True)))
    _append(home, CHILD, _counter(2, at=LATER))
    u = usage(home, DAY, {}, manual={MAIN: "002112"}, manual_since={MAIN: LATER.isoformat()})
    assert u["scheduled"]["total_tokens"] == u["by_role"]["manual"]["total_tokens"] == 22
    assert u["by_role"]["included_child"]["total_tokens"] == 11
    assert u["by_role"]["manual_child"]["events"] == 0
    replay = usage(home, DAY, u["threads"])
    assert replay["by_role"] == u["by_role"] and replay["bytes_read"] == 0
