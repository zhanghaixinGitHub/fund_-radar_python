"""12 月 23 日已核用量序列的匿名回放。只用临时调度索引、票据和计数，不借在线会话。"""

import json
import sqlite3
from contextlib import closing
from datetime import datetime, timedelta

import pytest
from app.services import fund_daily_budget as budget
from app.services import fund_daily_guard as guard
from app.services import fund_daily_token_meter as meter
from app.services import prediction_trial_v2
from app.services.fund_daily_commander import identity
from app.services.fund_daily_scope import select_single_holding, single_run_name
from app.services.fund_daily_stop_receipt import PROTOCOL
from app.services.fund_daily_usage import KEYS, usage
from tests.test_fund_daily_resource_tokens import _append, _trace
from tests.test_fund_daily_resources import CHILD, MAIN, OTHER, _header, _home, _line

START = datetime.fromisoformat("2026-12-24T00:30:02+08:00")
USAGE = [(23972, 8320, 139), (24141, 23969, 28), (26490, 24138, 527), (29168, 26487, 1173),
         (33596, 29165, 823), (39897, 33593, 1524), (43994, 39894, 1532), (45556, 43991, 28), (45867, 45553, 344)]


def _value(row):
    return dict(zip(KEYS, [*row, row[0] + row[2]], strict=True))


def _records(i, at, *, tid=MAIN, sequence=USAGE, extra=None):
    last = _value(sequence[i])
    total = _value([sum(r[k] for r in sequence[:i + 1]) for k in range(3)])
    direct = _line("token_usage_record", at, thread_id=tid, session_id=tid, usage=last,
                   response_id="private", turn_token_usage=last, thread_token_usage=total)
    delayed = _line("event_msg", at + timedelta(seconds=1), type="token_count",
                    info=dict(total_token_usage=total, last_token_usage=last, **(extra or {})))
    return direct, delayed


@pytest.fixture
def example(tmp_path, monkeypatch):
    home = _home(tmp_path)
    monkeypatch.setenv("CODEX_HOME", str(home))
    monkeypatch.setenv("FUND_DAILY_PROGRESS_GATE", "enforce")
    with closing(sqlite3.connect(home / "sqlite/codex.db")) as db, db:
        db.execute("UPDATE automation_runs SET automation_id='008888',created_at=?",
                   (int((START - timedelta(minutes=2)).timestamp() * 1000),))
    with closing(sqlite3.connect(home / "state_5.sqlite")) as db, db:
        db.execute("DELETE FROM thread_spawn_edges")
        db.execute("UPDATE threads SET created_at=?,updated_at=?", (int(START.timestamp()), int(START.timestamp())))
    _trace(home, MAIN).write_bytes(_header(MAIN))
    ticket = dict(day=str(START.date()), fund_code="008888", thread_id=MAIN, run_dir=str(tmp_path / "run"),
                  armed_at=START.isoformat(), stop_protocol=PROTOCOL, enabled=True, identity=None)
    guard.configure(ticket)
    return home, ticket


def test_only_new_scheduled_enforced_ticket_enables_native_usage(example, monkeypatch):
    home, ticket = example
    assert ticket["token_reserve"] == meter.WAIT_POLICY
    for change, expected in [({"day": "2026-12-23"}, meter.RESERVE_POLICY), ({"fund_code": "002112"}, None),
                             ({"fund_code": "017437"}, None), ({"independent_rerun": True}, None)]:
        other = dict(day=ticket["day"], fund_code="008888", stop_protocol=PROTOCOL)
        other.update(change)
        guard.configure(other)
        assert other.get("token_reserve") == expected
    with pytest.raises(ValueError, match="DAILY_TOKEN_RESERVE_CHANGED"):
        guard._key(dict(ticket, day="2026-12-23"))
    monkeypatch.setenv("FUND_DAILY_PROGRESS_GATE", "observe")
    observe = dict(day=ticket["day"], fund_code="008888", stop_protocol=PROTOCOL)
    guard.configure(observe)
    assert "token_reserve" not in observe
    _append(home, MAIN, _records(0, START)[0])
    current = meter.measure(ticket, START)
    assert current["total_tokens"] == 24111
    old = dict(ticket, token_reserve=meter.RESERVE_POLICY)
    assert meter.measure(old, START, previous=current)["status"] == "UNKNOWN"
    assert meter.measure(dict(ticket, independent_rerun=True), START)["status"] == "UNKNOWN"


def test_original_sequence_pauses_before_wait_and_reply_without_double_counting(example):
    home, ticket = example
    data, totals, statuses = {}, [], []
    for i in range(len(USAGE)):
        at = START + timedelta(seconds=i * 2)
        native, delayed = _records(i, at)
        _append(home, MAIN, native)
        before = guard._spend(data, ticket, at, "check")
        _append(home, MAIN, delayed)
        after = guard._spend(data, ticket, at + timedelta(seconds=1), "check")
        assert before["events"] == after["events"] == i + 1
        assert before["total_tokens"] == after["total_tokens"] and after["meter"] == "OBSERVED"
        totals.append(after["total_tokens"])
        statuses.append(after["status"])
        if i == 4:
            estimate = guard.preview_008888_budget(140057, [27017, 30341, 34419])
            for field in ("status", "stop_new_work", "new_work_tokens", "estimated_next_tokens", "reserve_tokens"):
                assert before[field] == estimate[field]
            assert estimate["estimated_next_tokens"] == 38120 and estimate["reserve_tokens"] == 125463
    assert totals == [24111, 48280, 75297, 105638, 140057, 181478, 227004, 272588, 318799]
    assert statuses == ["OPEN"] * 4 + ["PAUSED_TOKEN_RESERVE"] * 4 + ["PAUSED_TOKEN_LIMIT"]
    # 按最差情况连当前在途请求也算在内，留足原序列接下来的三笔仍未越线。
    assert totals[4] + 41421 + 45526 + 45584 == totals[7] < guard.LIMIT
    daily = usage(home, START.date(), {})
    assert daily["funds"]["008888"]["total_tokens"] == 318799 and daily["scheduled"]["events"] == 9
    assert daily["scheduled"]["uncached_input"] == 37571 and not daily["issues"]
    assert "private" not in json.dumps(data)
    assert len(data["cursor"]["traces"][MAIN]["watermarks"]) == 8


def test_first_dispatch_wait_measured_before_delayed_event_and_reported_in_original_minute(example):
    home, ticket = example
    first = START - timedelta(seconds=105)
    wait = START - timedelta(seconds=102)
    native, delayed = _records(1, wait)
    _append(home, MAIN, *_records(0, first), native)
    before = meter.measure(ticket, START)
    assert before["total_tokens"] == 48280 and before["recent_main_tokens"] == [24111, 24169]
    _append(home, MAIN, delayed.replace((wait + timedelta(seconds=1)).isoformat().encode(),
                                       (START + timedelta(seconds=131)).isoformat().encode()))
    after = meter.measure(ticket, START + timedelta(seconds=140), previous=before)
    assert after["total_tokens"] == 48280 and after["events"] == 2
    assert after["recent_main_tokens"] == before["recent_main_tokens"]
    assert usage(home, START.date(), {})["threads"][MAIN]["minutes"]["00:28"][:2] == [48280, 2]


@pytest.mark.parametrize("order", ["native", "legacy", "interleaved"])
def test_uneven_arrival_preserves_incremental_cursor_and_child_inclusion(example, order):
    home, ticket = example
    with closing(sqlite3.connect(home / "state_5.sqlite")) as db, db:
        db.execute("INSERT INTO thread_spawn_edges VALUES (?,?)", (MAIN, CHILD))
    _trace(home, CHILD).write_bytes(_header(CHILD) + _records(0, START, tid=CHILD)[0])
    a, b = _records(0, START, extra=dict(included_thread_ids=[CHILD]))
    c, d = _records(1, START + timedelta(seconds=2))
    rows = {"native": [a, b, c, d], "legacy": [b, a, d, c], "interleaved": [a, c, b, d]}[order]
    _append(home, MAIN, *rows)
    end = START + timedelta(seconds=10)
    result = meter.measure(ticket, end)
    assert result["status"] == "OBSERVED" and result["children"] == 1
    assert result["events"] == 2 and result["total_tokens"] == 48280
    assert meter.measure(ticket, end, previous=result) == dict(result, bytes_read=0)


@pytest.mark.parametrize("invalid", ["wrong_thread", "wrong_session", "broken", "conflict", "missing", "tail"])
def test_native_counter_authentication_and_fail_closed(example, invalid):
    home, ticket = example
    a, b = _records(0, START)
    record = json.loads(a)["payload"]
    if invalid == "wrong_thread":
        record["thread_id"] = OTHER
    elif invalid == "wrong_session":
        record["session_id"] = OTHER
    elif invalid == "broken":
        record["usage"]["input_tokens"] += 1
    elif invalid == "missing":
        del record["thread_token_usage"]
    if invalid == "conflict":
        _append(home, MAIN, a, b.replace(b'"output_tokens": 139, "total_tokens": 24111}',
                                        b'"output_tokens": 138, "total_tokens": 24110}', 1))
    elif invalid == "tail":
        _append(home, MAIN, a[:-1])
    else:
        _append(home, MAIN, _line("token_usage_record", START, **record))
    result = guard._spend({}, ticket, START + timedelta(seconds=3), "arm")
    assert result["status"] == "PAUSED_METER" and result["stop_new_work"]


def test_delayed_only_host_still_stops_in_time_and_refuses_unknown_preview(example):
    home, ticket = example
    _append(home, MAIN, *[_records(i, START + timedelta(seconds=i))[1] for i in range(5)])
    last = guard._spend({}, ticket, START + timedelta(seconds=6), "check")
    assert last["total_tokens"] == 140057 and last["status"] == "PAUSED_TOKEN_RESERVE"
    for recent in (None, [], [0], [1, 2, 3, 4]):
        assert guard.preview_008888_budget(200000, recent)["status"] == "PAUSED_METER"


REVIEW = '{"review":"private review content"}'
AT = START + timedelta(minutes=2)
PAID = [*USAGE[:2], (44000, 24000, 21000), (65100, 44000, 28)]


@pytest.fixture
def delivery(example, monkeypatch):
    home, ticket = example
    root = home / "gate"
    gate = root / "funds/008888"
    folder = home / single_run_name(START, "008888")
    monkeypatch.setattr(budget, "GATE_ROOT", root)
    monkeypatch.setenv("CODEX_THREAD_ID", MAIN)
    monkeypatch.setattr(prediction_trial_v2, "storage_check", lambda since: None)
    state = dict(scope=["008888"], scope_selection=select_single_holding("008888", ["008888"]), owner_user_id="owner",
                 supplement_run_id="isolated", checked_at=START.isoformat(),
                 window={"deadline_at": (START + timedelta(hours=1)).isoformat()})
    ticket.update(run_dir=str(folder), identity=identity(state))
    guard.save(folder / "run.json", state, share_materials=False)
    guard.save(gate / "armed.json", ticket, share_materials=False)
    _append(home, MAIN, *_records(0, START), *_records(1, START + timedelta(seconds=2)))
    opened = guard.checkpoint(gate, ticket, AT, "arm", create=True)
    assert opened["status"] == "OPEN"
    return home, folder, guard._path(gate, ticket)


def test_joint_review_only_has_one_approved_delivery_and_does_not_open_other_work(delivery):
    home, folder, path = delivery
    with guard.delivery_scope(folder, REVIEW, at=AT) as info:
        assert info["delivery_allowed"] and info["new_work_tokens"] == 0 and info["total_tokens"] == 48280
        assert info["reserve_tokens"] == 228288 and not info["review_counted"]
        before = path.read_bytes()
        assert guard.delivery_check(folder, AT)["events"] == 2
        assert guard.delivery_check(folder, AT)["events"] == 2 and before == path.read_bytes()
        assert b"private review" not in before
        with pytest.raises(ValueError, match="DAILY_DELIVERY_SCOPE"):
            guard.before_work(folder, AT, "dispatch")
        with pytest.raises(ValueError, match="DAILY_DELIVERY_INPUT"):
            with guard.delivery_scope(folder, REVIEW, at=AT):
                pytest.fail()
        _append(home, MAIN, *_records(2, AT, sequence=PAID))
        at = AT + timedelta(seconds=1)
        paid = guard.delivery_check(folder, at)
        assert paid["total_tokens"] == 113280 and paid["reserve_tokens"] == 142288 and paid["review_counted"]
        assert paid["delivery_allowed"] and not paid["stop_new_work"]
        assert guard.preview_008888_budget(113280, [24111, 24169, 65000])["stop_new_work"]
        preview = guard.preview_008888_delivery(113280, [24111, 24169, 65000], review_counted=True)
        assert preview["delivery_allowed"] and preview["reserve_tokens"] == paid["reserve_tokens"]
        for action in ("check", "check", "prepare", "publish", "accept", "verify", "finish"):
            assert guard.before_work(folder, at, action)["delivery_allowed"]
        _append(home, MAIN, _line("response_item", at, type="function_call", name="wait"),
                *_records(3, at, sequence=PAID))
        waiting = guard.delivery_check(folder, at + timedelta(seconds=1))
        assert waiting["events"] == 4 and waiting["delivery_allowed"] and waiting["reserve_tokens"] == 65128 + 8192
    with pytest.raises(ValueError, match="DAILY_DELIVERY_BINDING"):
        guard.delivery_check(folder, at)
    with pytest.raises(ValueError, match="ALREADY_USED"):
        with guard.delivery_scope(folder, REVIEW, at=at):
            pytest.fail()
    assert guard.before_work(folder, at, "prepare")["stop_new_work"]


@pytest.mark.parametrize("scenario", ["stopped", "expensive", "other_call", "extra", "too_large", "wrong_thread"])
def test_no_budget_authority_leaks_from_delivery(delivery, monkeypatch, scenario):
    home, folder, path = delivery
    review = REVIEW
    sequence = PAID
    if scenario == "expensive":
        sequence = [*PAID[:2], (60000, 20000, 25000)]
    _append(home, MAIN, *_records(2, AT, sequence=sequence))
    at = AT + timedelta(seconds=2)
    if scenario == "stopped":
        assert guard.before_work(folder, at, "check")["status"] == "PAUSED_TOKEN_RESERVE"
    if scenario == "wrong_thread":
        monkeypatch.setenv("CODEX_THREAD_ID", OTHER)
    if scenario == "too_large":
        review = json.dumps({"x": "😀" * 13500}, ensure_ascii=False)
    if scenario == "other_call":
        _append(home, MAIN, _line("response_item", at, type="function_call", name="exec"),
                *_records(3, at, sequence=PAID))
    if scenario == "extra":
        _append(home, MAIN, _line("response_item", at, type="function_call", name="wait"),
                *_records(3, at, sequence=PAID), *_records(4, at + timedelta(seconds=2), sequence=[*PAID, (12, 0, 2)]))
        at += timedelta(seconds=4)
    with pytest.raises(ValueError):
        with guard.delivery_scope(folder, review, at=at):
            pytest.fail()
    if scenario in {"stopped", "expensive"}:
        info = guard.read(path)["summary"]
        assert info["stop_new_work"] and info["status"] == "PAUSED_TOKEN_RESERVE" and not info["delivery_allowed"]


def test_compact_array_answer_and_guard_close_on_new_usage(delivery):
    home, folder, _ = delivery
    with guard.delivery_scope(folder, '["compact",["nested"]]', at=AT):
        _append(home, MAIN, *_records(2, AT, sequence=[*PAID[:2], (60000, 20000, 25000)]))
        with pytest.raises(guard.WorkStopped) as stopped:
            guard.delivery_check(folder, AT)
        assert stopped.value.info["status"] == "PAUSED_TOKEN_RESERVE"
        with pytest.raises(ValueError, match="DAILY_DELIVERY_SCOPE"):
            guard.before_work(folder, AT, "publish")
