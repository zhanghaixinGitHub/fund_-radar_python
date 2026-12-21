"""隔离回放首次开启、跨过补件时限、仅办已有结果和原验收。"""

import json
import sys
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest
from app.services import fund_daily_guard as guard
from app.services.fund_daily_budget import runtime_deadline
from app.services.fund_daily_commander import Commander
from app.services.fund_daily_continuation import plan
from app.services.fund_daily_stop_receipt import PROTOCOL, prepare_for_active
from app.services.fund_exposure_common import read
from tests.test_fund_daily_guard import active, incomplete  # noqa: F401
from tests.test_fund_daily_r05_handoff import case as handoff_case  # noqa: F401
from tests.test_fund_daily_r05_stop import AT, EVENT, scenario, write  # noqa: F401

END = AT + timedelta(minutes=30)
REAL_SNAPSHOT = Commander.snapshot


def seal(s, phase="checkpoint", at=END):
    # 用临界时刻的真实签封流程，保持原来 5 分钟的核验时效。
    if phase == "finish":
        s.control["events"][-1]["at"] = at.isoformat()
        write(s.directory / "commander.json", s.control)
        write(s.directory / "commander-live-check.json", {**s.live, "checked_at": at.isoformat()})
    write(s.directory / "commander-next.json", {**s.snapshot, "daily_quality": s.quality, "checked_at": at.isoformat()})
    prepare_for_active(s.directory, s.snapshot, phase, at)


@pytest.mark.parametrize("code", ["002112", "008888", "017437"])
def test_new_scheduled_ticket_uses_first_arm_and_earlier_window(monkeypatch, code):
    monkeypatch.delenv("FUND_DAILY_PROGRESS_GATE", raising=False)
    at = datetime.fromisoformat("2026-12-20T07:04:05+08:00")
    ticket = dict(day="2026-12-20", fund_code=code, armed_at=at.isoformat(), stop_protocol=PROTOCOL)
    for override in ({"day": "2026-12-19"}, {"fund_code": "123456"}, {"independent_rerun": True}):
        old = {**ticket, **override}
        guard.configure(old)
        assert not guard.supplement_status(old, at)
    guard.configure(ticket)
    end = at + timedelta(minutes=30)
    assert guard.supplement_deadline(ticket) == end
    assert not guard.supplement_status(ticket, end - timedelta(microseconds=1))["supplement_closed"]
    assert guard.supplement_status(ticket, end)["supplement_closed"]
    assert runtime_deadline(ticket) == at + timedelta(minutes=120)
    ticket["identity"] = {"window": {"deadline_at": (at + timedelta(minutes=12)).isoformat()}}
    assert guard.supplement_deadline(ticket) == at + timedelta(minutes=12)
    assert runtime_deadline(ticket) == at + timedelta(minutes=120)


@pytest.mark.parametrize("action", ["dispatch", "supplement", "resume"])
def test_limit_at_real_command_does_not_disable_business(active, action, monkeypatch, capsys):  # noqa: F811
    from app.commands import fund_daily_check, fund_daily_commander, fund_daily_prediction
    from app.services import fund_exposure_common

    s = active
    incomplete(s)
    s.clock[0] = END
    for module in (fund_daily_commander, fund_daily_prediction, fund_exposure_common):
        monkeypatch.setattr(module, "now", lambda: s.clock[0])
    for module in (fund_daily_commander, fund_daily_prediction):
        monkeypatch.setattr(module, "PROJECT", s.directory.parents[1])
    monkeypatch.setattr(fund_daily_check, "read_supplement_work", lambda *a: {})
    monkeypatch.setattr(Commander, "snapshot", lambda *a, **kw: s.snapshot)
    argv = ["command", "--run-dir", str(s.directory)]
    if action == "dispatch":
        cmd = fund_daily_commander
        argv += ["--action", "dispatch", "--fund-code", s.code, "--worker", "other"]
    else:
        cmd = fund_daily_prediction
        argv += ["--supplements-only" if action == "supplement" else "--resume-only"]
    monkeypatch.setattr(sys, "argv", argv)
    before = read(s.directory / "commander.json")
    with pytest.raises(SystemExit) as stopped:
        cmd.main()
    assert stopped.value.code == 2
    info = json.loads(capsys.readouterr().out)["guard"]
    assert info["supplement_closed"] and not info["dispatch_allowed"] and not info["stop_new_work"]
    assert info["supplement_deadline_at"] == END.isoformat()
    assert read(s.directory / "commander.json") == before and read(s.path)["enabled"]
    assert not (s.directory / "morning-resume.json").exists()
    assert guard.before_work(s.directory, END, "prepare", s.snapshot)["business_allowed"] is False
    s.snapshot["funds"][0]["counts"] = {"NEW_VERIFIED": 1, "CONTINUE": 94}
    ready = guard.before_work(s.directory, END, "prepare", s.snapshot)
    assert not ready["stop_new_work"] and ready.get("business_allowed") is not False
    s.snapshot["funds"][0].update(receipt_bound=True, rating_delivered=True, reviews_saved=False)
    assert guard.before_work(s.directory, END, "prepare", s.snapshot)["business_allowed"] is False
    assert guard.before_work(s.directory, END, "publish", s.snapshot).get("business_allowed") is not False
    assert guard.before_work(s.directory, END, "publish", s.snapshot)["business_allowed"] is False
    assert not guard.before_work(s.directory, END, "verify")["stop_new_work"]


def test_fresh_snapshot_keeps_pending_items_until_real_delivery(active):  # noqa: F811
    s = active
    write(s.directory / "commander.json", dict(identity=s.binding, assignments={}, acceptances={}, events=[]))
    item = dict(field="nav", receipt_status="REVIEW_REQUIRED", outcome="CONTINUE")
    audit = {"funds": {s.code: {"counts": {"NEW_VERIFIED": 1, "CONTINUE": 1}, "remaining": [item]}}}
    before = REAL_SNAPSHOT(Commander(s.directory, s.state, AT, audit=audit))
    after = REAL_SNAPSHOT(Commander(s.directory, s.state, END, audit=audit))
    assert before["funds"][0]["action"] == "DISPATCH"
    assert after["funds"][0]["action"] == "RUN_FUND_BUSINESS"
    assert after["funds"][0]["remaining"] == [item] and after["can_finish"] is False
    audit["funds"][s.code]["counts"].pop("NEW_VERIFIED")
    empty = REAL_SNAPSHOT(Commander(s.directory, s.state, END, audit=audit))
    assert empty["funds"][0]["action"] == "WAITING" and not empty["can_finish"]


def test_old_checkpoint_only_allows_prepare_then_publish_and_never_claims_success(active):  # noqa: F811
    s = active
    incomplete(s)
    row = s.snapshot["funds"][0]
    row.update(counts={"REUSED_VERIFIED": 1, "CONTINUE": 1}, receipt_bound=False)
    seal(s, at=END - timedelta(seconds=1))
    s.clock[0] = END
    first = s.hook()
    assert first["decision"] == "block" and "fund_daily_fund" in first["reason"]
    assert "派发尚未" not in first["reason"]
    row.update(receipt_bound=True, reviews_saved=False, rating_delivered=True)
    seal(s)
    second = s.hook({**EVENT, "turn_id": "second"})
    assert second["decision"] == "block" and "--publish-prepared" in second["reason"]
    row.update(advice_delivered=True)
    seal(s)
    stopped = s.hook({**EVENT, "turn_id": "third"})
    record = read(s.folder / "last-stop-check.json")
    assert stopped["continue"] is False and not record["accepted"]
    assert record["continuation"]["trigger"] == "SUPPLEMENT_DEADLINE"
    assert record["status"] == "PAUSED_NO_PROGRESS" and "accepted_at" not in read(s.path)


@pytest.mark.parametrize("limited", [True, False])
def test_meter_has_priority_and_verified_finish_remains_valid(active, limited):  # noqa: F811
    s = active
    s.clock[0] = END
    s.usage["total_tokens"] = guard.LIMIT
    if limited:
        incomplete(s)
        s.snapshot["funds"][0].update(counts={"NEW_VERIFIED": 1})
        seal(s)
        assert s.hook()["continue"] is False
        assert read(s.path)["pause_status"] == "PAUSED_TOKEN_LIMIT"
    else:
        seal(s, "finish")
        assert s.hook() == {} and read(s.path)["accepted_at"]


def test_already_reviewed_gaps_do_not_get_new_orders_or_timed_retries(active):  # noqa: F811
    s = active
    incomplete(s)
    row = s.snapshot["funds"][0]
    row.update(receipt_bound=True, reviews_saved=True, advice_delivered=True, predictions_delivered=False)
    row["remaining"][0].update(receipt_status="TEMPORARY_FAILURE", retry_at=END.isoformat(), source_id="PRIMARY")
    before = plan(s.ticket, s.snapshot, {}, END - timedelta(seconds=1))
    assert before["decision"] == "WAIT" and "retry_at" not in before
    stopped = plan(s.ticket, s.snapshot, {}, END)
    assert stopped["decision"] == "NO_PROGRESS" and stopped["trigger"] == "SUPPLEMENT_DEADLINE"
    assert stopped["deadline_at"] == (AT + timedelta(hours=2)).isoformat()
    assert plan(s.ticket, s.snapshot, {}, AT + timedelta(hours=2)) is None


def test_stop_knows_post_limit_operation_already_ran(active):  # noqa: F811
    s = active
    incomplete(s)
    s.snapshot["funds"][0].update(receipt_bound=True, reviews_saved=False)
    s.clock[0] = END
    guard.before_work(s.directory, END, "publish", s.snapshot)
    seal(s)
    assert s.hook()["continue"] is False
    assert read(s.folder / "last-stop-check.json")["status"] == "PAUSED_NO_PROGRESS"


def test_meter_crossing_the_deadline_cannot_send_a_stale_collection_instruction(active, monkeypatch):  # noqa: F811
    s = active
    incomplete(s)
    s.snapshot["funds"][0]["counts"] = {"NEW_VERIFIED": 1}
    s.clock[0] = END - timedelta(seconds=1)
    seal(s, at=s.clock[0])

    def measure(*args, **kwargs):
        s.clock[0] = END
        return s.usage

    monkeypatch.setattr(guard, "measure", measure)
    assert "fund_daily_fund" in s.hook()["reason"]
    record = read(s.folder / "last-stop-check.json")
    assert record["guard"]["supplement_closed"]
    assert record["continuation"]["next_step"] == "RUN_FUND_BUSINESS"
    assert len(record["continuation"]["tried"]) == 1


def test_dispatched_result_may_merge_and_accept_after_collection_closed(handoff_case, monkeypatch):  # noqa: F811
    from app.services import fund_daily_budget as budget
    from tests import test_fund_daily_r05_handoff as handoff
    from tests.test_fund_daily_guard import counter

    directory, state, clock, receipt = handoff_case
    gate = budget.GATE_ROOT / "funds" / handoff.CODE
    ticket = {**read(gate / "armed.json"), "stop_protocol": PROTOCOL}
    monkeypatch.setattr(guard, "START", ticket["day"])
    monkeypatch.delenv("FUND_DAILY_PROGRESS_GATE", raising=False)
    counter(monkeypatch)
    guard.configure(ticket)
    write(gate / "armed.json", ticket)
    guard.checkpoint(gate, ticket, clock[0], "arm", create=True)
    audit = handoff.audit(state)
    audit["funds"][handoff.CODE]["remaining"][0].update(
        outcome="CONTINUE", receipt_status="NOT_ATTEMPTED", next_source="official")
    monkeypatch.setattr(handoff, "audit", lambda _: audit)
    end = clock[0] + timedelta(minutes=30)
    clock[0] = end - timedelta(seconds=5)
    order = handoff.dispatch(handoff_case)
    assert order["supplement_deadline_at"] == end.isoformat()
    assert order["deadline_at"] == (end + timedelta(minutes=90)).isoformat()
    receipt["items"][0]["attempted_at"] = clock[0].isoformat()
    clock[0] = end + timedelta(minutes=1)
    assert handoff.merge(handoff_case)["handoff"]["status"] == "AWAITING_ACCEPT"
    c = handoff.commander(handoff_case)
    assert c.snapshot()["funds"][0]["action"] == "VERIFY_RETURN"
    c.change("accept", code=handoff.CODE)
    assert c.control["events"][-1]["action"] == "ACCEPT" and not c.snapshot()["can_finish"]
    with pytest.raises(guard.WorkStopped) as stopped:
        c.change("dispatch", code=handoff.CODE, worker="retry")
    assert stopped.value.info["supplement_closed"]
    assert [r["action"] for r in read(directory / "commander.json")["events"]] == ["DISPATCH", "MERGE", "ACCEPT"]


def test_crossing_deadline_commits_current_item_but_never_starts_next(tmp_path, monkeypatch):
    from app.services import fund_daily_supplements as service

    code = "000001"
    directory = tmp_path / "night"
    window = {"base_nav_date": "2026-12-16", "target_nav_date": "2026-12-17"}
    state = {"checked_at": AT.isoformat(), "scope": [code], "window": window, "funds": {},
             "batch": {"job_id": "same-run"}}
    tasks = [dict(field=field, fund_code=code, required_date="2026-12-16") for field in ("NAV", "NOTICES")]
    clock = [END - timedelta(seconds=1)]
    monkeypatch.setattr(guard, "collection_deadline", lambda *_: END)
    monkeypatch.setattr(service, "now", lambda: clock[0])
    monkeypatch.setattr(service, "calendar", lambda: ([AT.date()], "fixture"))
    monkeypatch.setattr(service, "save_pending", lambda *a, **kw: tasks)
    monkeypatch.setattr(service.DailySupplements, "check_storage", lambda self: None)
    monkeypatch.setattr(service.DailySupplements, "material_for_check", lambda *a: (None, {}))
    seen = []

    def acquire(self, task, *args, **kwargs):
        seen.append(task["field"])
        clock[0] = END
        return service.verified("来源", "当次请求正常完成", {"raw": "evidence"}, new=True)

    monkeypatch.setattr(service.DailySupplements, "acquire", acquire)
    result = service.DailySupplements(directory, state, {code: {"name": code}}).process(state)
    assert seen == ["NAV"] and result["status"] == "EXECUTION_INCOMPLETE"
    rows = read(directory / "supplement-funds" / f"{code}.json")["items"]
    assert [r["status"] for r in rows] == ["NEW_VERIFIED", "NOT_ATTEMPTED"]
    assert rows[-1]["attempted_at"] == ""


def test_direct_fund_command_requires_usable_data_and_retains_each_business_step(active, monkeypatch, capsys):  # noqa: F811
    from app.commands import fund_daily_fund as cmd
    from app.commands import fund_daily_prediction
    from app.services import fund_daily_runtime

    s = active
    incomplete(s)
    row = s.snapshot["funds"][0]
    s.clock[0] = END
    monkeypatch.setattr(cmd, "PROJECT", s.directory.parents[1])
    monkeypatch.setattr(fund_daily_prediction, "PROJECT", s.directory.parents[1])
    monkeypatch.setattr(cmd, "now", lambda: s.clock[0])
    monkeypatch.setattr(Commander, "snapshot", lambda *_: s.snapshot)
    backend = SimpleNamespace(context=lambda: (END.isoformat(), "test", [s.code], s.state["window"]),
                              periods=lambda *_: [], close=lambda: None)
    monkeypatch.setattr(fund_daily_runtime, "LocalDailyBackend", lambda *_: backend)
    calls = []

    def advance(*args, publish):
        calls.append(publish)
        return dict(identity=s.binding, fund_code=s.code, periods=[], prepared=[])

    monkeypatch.setattr(cmd, "advance_fund", advance)
    monkeypatch.setattr(cmd, "merge_fund_result", lambda *a, **kw: None)
    argv = ["fund", "--run-dir", str(s.directory), "--fund-code", s.code]
    monkeypatch.setattr(sys, "argv", argv)

    def denied():
        with pytest.raises(SystemExit) as stopped:
            cmd.main()
        assert stopped.value.code == 2
        assert json.loads(capsys.readouterr().out)["guard"]["business_allowed"] is False

    denied()
    # 短回执无计数，但同批台账有一项可用，仍允许基于它办理。未通过的项目保留。
    ledger = {k: s.binding[k] for k in ("job_id", "day", "window")}
    evidence = dict(fund_code=s.code, field="CLOSE", status="REUSED_VERIFIED", evidence_sha256="a" * 64)
    write(s.directory / "supplement-funds" / f"{s.code}.json", dict(ledger, fund_code=s.code, items=[evidence]))
    cmd.main()
    capsys.readouterr()
    denied()
    row.update(receipt_bound=True, reviews_saved=False)
    argv.append("--publish-prepared")
    cmd.main()
    capsys.readouterr()
    row.update(reviews_saved=True, advice_delivered=True)
    denied()
    assert calls == [False, True] and row["remaining"]
