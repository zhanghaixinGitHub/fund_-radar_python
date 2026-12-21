"""T06 隔离回放。所有文件和时间仅在本用例中有效。"""

from copy import deepcopy
from datetime import datetime, timedelta

import pytest
from app.services import fund_daily_budget as budget
from app.services import fund_daily_continuation as continuation
from app.services.direction_1d_protocol import digest
from app.services.fund_daily_handoff import dispatch_order, receipt_id
from app.services.fund_daily_scope import select_single_holding, single_run_name
from app.services.fund_daily_stop_gate import armed_ticket
from app.services.fund_materials_store import versioned_save

AT = datetime.fromisoformat("2026-12-17T00:30:00+08:00")
CODE = "002112"


def later(minutes):
    return (AT + timedelta(minutes=minutes)).isoformat()


@pytest.fixture
def case(tmp_path, monkeypatch):
    monkeypatch.setattr("app.services.fund_materials_store.PROJECT", tmp_path)
    monkeypatch.setattr(budget, "GATE_ROOT", tmp_path / "gate")
    directory = tmp_path / ".local-runs" / single_run_name(AT, CODE)
    state = {"scope": [CODE], "scope_selection": select_single_holding(CODE, [CODE]),
             "owner_user_id": "test", "checked_at": AT.isoformat(), "supplement_run_id": "job",
             "window": {"window_open_at": AT.replace(minute=0).isoformat(), "deadline_at": later(180)}}
    versioned_save(directory / "run.json", state)
    ticket = armed_ticket(directory, state, "main", AT, fund_code=CODE)
    versioned_save(budget.GATE_ROOT / "funds" / CODE / "armed.json", ticket)
    item = {"field": "CLOSE:000300", "required_date": "2026-12-16", "outcome": "WAITING",
            "receipt_status": "TEMPORARY_FAILURE", "retry_at": later(7), "next_source": "未核网址或任意说明"}
    snapshot = {"identity": ticket["identity"], "next_action": "CONTINUE",
                "funds": [{"fund_code": CODE, "action": "WAITING", "remaining": [item]}]}
    ledger = {"day": ticket["day"], "fund_code": CODE, "job_id": "job", "window": state["window"],
              "items": [{"fund_code": CODE, "field": item["field"], "required_date": item["required_date"],
                         "status": item["receipt_status"], "attempted_source": "已登记的同版资料与授权来源",
                         "observations": {"reason": "RATE_LIMITED", "source_checks": [
                             {"source": "PRIMARY", "action": "fetch", "reason": "RATE_LIMITED"}]}}]}
    versioned_save(directory / "supplement-funds" / f"{CODE}.json", ledger)
    return ticket, snapshot, item, directory, ledger


def plan(case, previous=None, minutes=0):
    return continuation.plan(*case[:2], {"continuation": previous}, AT + timedelta(minutes=minutes))


def write_catalog(case, **overrides):
    ticket, _, item, directory, _ = case
    backup = {"source": "ALTERNATE", "origin": "FUND", "allowed": True, "permission_sha256": "a" * 64,
              "verified_at": later(-2), "valid_until": later(90), **overrides}
    task = {"fund_code": CODE, "field": item["field"], "required_date": item["required_date"],
            "source_routes": [{"source": "PRIMARY", "origin": "INDEX"}, backup]}
    versioned_save(directory / "supplement-catalog.json",
                   {"window": ticket["identity"]["window"], "job_id": "job", "tasks": [task]})


def test_throttle_real_f03_checks_and_one_retry(case):
    ticket, snapshot, item, directory, ledger = case
    first = plan(case)
    assert first["decision"] == "WAIT" and first["trigger"] == "SOURCE_RETRY"
    assert first["retry_at"] == later(7) and first["source_id"] == "PRIMARY"
    assert first["deadline_at"] == later(120) and first["failure_code"] == "RATE_LIMITED"
    same = plan(case, first, minutes=6)
    assert same["attempt_key"] == first["attempt_key"] and "work_id" not in same
    # 过了查验时刻后，业务端会把仍未成功的字段从等待改回继续。
    item["outcome"] = "CONTINUE"
    snapshot["funds"][0]["action"] = "RETURN_TO_WORKER"
    fire = plan(case, same, minutes=7)
    assert fire["next_step"] == "RETRY_SOURCE" and fire["decision"] == "CONTINUE"
    assert fire["attempt_key"] == first["attempt_key"]
    item.update(summary="同一原因另一种措辞", retry_at=later(8), attempted_at=later(7))
    ledger["items"][0]["evidence_sha256"] = "a" * 64
    versioned_save(directory / "supplement-funds" / f"{CODE}.json", ledger)
    held = plan(case, fire, minutes=8)
    assert held["retry_exhausted"] and held["decision"] == "WAIT" and "work_id" not in held
    assert plan(case, held, minutes=120) is None
    assert ticket["armed_at"] == AT.isoformat()


def test_later_source_floor_and_budget(case):
    ticket, _, item, directory, ledger = case
    ledger["items"][0]["observations"]["source_checks"][0]["retry_at"] = later(15)
    versioned_save(directory / "supplement-funds" / f"{CODE}.json", ledger)
    assert plan(case, minutes=7)["retry_at"] == later(15)
    ticket["identity"]["window"]["deadline_at"] = later(14)
    ledger["window"] = ticket["identity"]["window"]
    versioned_save(directory / "supplement-funds" / f"{CODE}.json", ledger)
    held = plan(case, minutes=7)
    assert held["deadline_at"] == later(14) and "retry_at" not in held
    assert plan(case, held, minutes=14) is None
    item["retry_at"] = "2026-12-17T00:30:00"
    assert "retry_at" not in plan(case)


def test_wait_survives_lock_and_cannot_be_shortened_or_restarted(case):
    _, snapshot, item, _, _ = case
    first = plan(case)
    snapshot["busy_lock"] = "SHARED"
    busy = plan(case, first, minutes=1)
    assert busy["next_step"] == "WAIT_LOCK" and busy["decision"] == "WAIT"
    del snapshot["busy_lock"]
    item["retry_at"] = later(2)
    held = plan(case, busy, minutes=3)
    assert held["retry_at"] == later(7)
    fired = plan(case, held, minutes=7)
    assert fired["next_step"] == "RETRY_SOURCE"
    item["retry_at"] = later(21)
    blocked = plan(case, fired, minutes=10)
    assert "retry_at" not in blocked and blocked["retry_exhausted"] and blocked["decision"] == "WAIT"


def test_repeated_temporary_errors_remain_exhausted_after_reloading(case):
    _, _, _, directory, ledger = case
    checks = ledger["items"][0]["observations"]["source_checks"]
    checks.append(dict(checks[0]))
    versioned_save(directory / "supplement-funds" / f"{CODE}.json", ledger)
    held = plan(case, minutes=7)
    assert held["decision"] == "WAIT" and held["retry_exhausted"] is True


def test_only_verified_catalog_path_once(case):
    ticket, snapshot, item, _, _ = case
    write_catalog(case)
    first = plan(case)
    assert first["next_step"] == "USE_BACKUP" and first["source_id"] == "ALTERNATE"
    assert first["field"] == item["field"] and first["required_date"] == item["required_date"]
    assert item["next_source"] not in first["reason"]
    snapshot["funds"][0]["advice_delivered"] = True
    held = plan(case, first)
    assert held["decision"] == "WAIT" and held["retry_at"] == later(7)
    changed = plan(case, held, minutes=7)
    assert changed["next_step"] == "RETRY_SOURCE" and changed["work_id"] != first["work_id"]
    assert ticket["enabled"]


@pytest.mark.parametrize("overrides", [
    {"origin": "INDEX"}, {"allowed": False}, {"permission_sha256": "invalid"}, {"valid_until": later(0)},
    {"verified_at": later(1)}, {"source": "wild text"}, {"source": "PRIMARY"},
])
def test_untrusted_backup_denied(case, overrides):
    write_catalog(case, **overrides)
    case[2]["source_routes"] = [{"source": "UNTRUSTED", "allowed": True}]
    assert plan(case)["decision"] == "WAIT"


@pytest.mark.parametrize(("status", "reason", "trigger"), [
    ("ACCESS_REQUIRED", "NO_PERMISSION", "PERMISSION"),
    ("NOT_PUBLISHED", "NOT_PUBLISHED", "PUBLICATION"),
    ("REVIEW_REQUIRED", "UNIMPLEMENTED", "IMPLEMENTATION"),
    ("REVIEW_REQUIRED", "PROGRAM_ERROR", "IMPLEMENTATION"),
    ("MISMATCH", "CONFLICT", "RECONCILE"),
])
def test_non_temporary_failures_never_retried_by_time(case, status, reason, trigger):
    _, snapshot, item, directory, ledger = case
    item.update(receipt_status=status, outcome="CONTINUE")
    snapshot["funds"][0]["action"] = "RETURN_TO_WORKER"
    row = ledger["items"][0]
    row["status"] = status
    row["observations"]["reason"] = reason
    row["observations"]["source_checks"][0]["reason"] = reason
    versioned_save(directory / "supplement-funds" / f"{CODE}.json", ledger)
    assert plan(case, minutes=8)["trigger"] == trigger
    assert plan(case, minutes=8)["decision"] == "WAIT"
    write_catalog(case)
    current = plan(case, minutes=8)
    assert current["next_step"] == ("USE_BACKUP" if trigger == "PERMISSION" else "WAIT_SOURCE")


def setup_order(case):
    ticket, snapshot, _, directory, _ = case
    snapshot["funds"][0].update(action="COLLECT_WORKER", worker="other")
    control = {"identity": ticket["identity"], "assignments": {CODE: "other"}, "events": []}
    order = dispatch_order(directory, control, CODE, "other", AT)
    control["work_orders"] = {CODE: order}
    control["events"].append({"action": "DISPATCH", "at": AT.isoformat(), "fund_code": CODE, **order})
    versioned_save(directory / "commander.json", control)
    receipt = {"fund_code": CODE, "identity": ticket["identity"], "dispatch": deepcopy(order), "reviewed_by": "main",
               "items": [{**case[4]["items"][0], "status": "NEW_VERIFIED", "attempted_at": later(1),
                          "evidence_sha256": "c" * 64}]}
    return control, receipt


def test_002112_dispatch_before_accept_and_no_second_request(case):
    _, snapshot, _, directory, ledger = case
    control, receipt = setup_order(case)
    first = plan(case)
    assert first["decision"] == "WAIT" and first["next_step"] == "WAIT_WORKER"
    assert first["assignment_id"] == receipt["dispatch"]["assignment_id"]
    assert "work_id" not in plan(case, first, minutes=1)
    versioned_save(directory / "worker-receipts" / f"{CODE}.json", receipt)
    handoff = plan(case, first, minutes=2)
    assert handoff["next_step"] == "HANDOFF" and handoff["receipt_id"] == receipt_id(receipt)
    receipt["items"][0].update(summary="新说明", checked_at=later(2))
    versioned_save(directory / "worker-receipts" / f"{CODE}.json", receipt)
    assert plan(case, handoff, minutes=3)["decision"] == "NO_PROGRESS"
    ledger["items"] = receipt["items"]
    versioned_save(directory / "supplement-funds" / f"{CODE}.json", ledger)
    token = receipt_id(receipt)
    control["pending_receipts"] = {CODE: {"ledger_sha256": digest(ledger), "assignment_id": first["assignment_id"],
                                         "receipt_id": token, "merged_at": later(3)}}
    versioned_save(directory / "commander.json", control)
    snapshot["funds"][0]["action"] = "VERIFY_RETURN"
    after_merge = plan(case, handoff, minutes=4)
    assert after_merge["handoff"] == "AWAITING_ACCEPT" and after_merge["next_step"] == "HANDOFF"
    assert after_merge["work_id"] != handoff["work_id"] and after_merge["receipt_id"] == token
    assert "accept" in after_merge["reason"] and "merge" not in after_merge["reason"]
    assert plan(case, after_merge, minutes=5)["decision"] == "NO_PROGRESS"
    control.update(pending_receipts={}, work_orders={}, assignments={}, accepted_receipts={token: {}})
    versioned_save(directory / "commander.json", control)
    snapshot["funds"][0].update(action="RETURN_TO_WORKER", worker=None)
    accepted = plan(case, after_merge, minutes=6)
    assert accepted["handoff"] == "ALREADY_ACCEPTED" and accepted["decision"] != "CONTINUE"


def test_worker_without_handoff_reads_only_control(case, monkeypatch):
    setup_order(case)
    monkeypatch.setattr(continuation, "_ledger", lambda *_: pytest.fail("不得读取在途台账"))
    monkeypatch.setattr(continuation, "_tasks", lambda *_: pytest.fail("不得读取在途清单"))
    held = plan(case, minutes=3)
    assert held["next_step"] == "WAIT_WORKER" and held["trigger"] == "RECEIPT_OR_RELEASE"


@pytest.mark.parametrize("change", ["deadline", "worker", "run_dir", "assignment_id", "late", "other_identity"])
def test_wrong_dispatch_or_late_cannot_wake_model(case, change):
    _, receipt = setup_order(case)
    if change == "late":
        receipt["items"][0]["attempted_at"] = later(121)
    elif change == "other_identity":
        receipt["identity"] = {**receipt["identity"], "job_id": "unrelated"}
    else:
        receipt["dispatch"]["deadline_at" if change == "deadline" else change] = "changed"
    versioned_save(case[3] / "worker-receipts" / f"{CODE}.json", receipt)
    held = plan(case, minutes=4)
    assert held["decision"] == "WAIT" and held["next_step"] == "WAIT_WORKER"
    assert held["handoff"] in {"WRONG_BATCH", "OUTSIDE_TIME", "WRONG_DISPATCH"}
    assert "receipt_id" not in held and "work_id" not in held


def test_dispatch_only_one_path_and_not_reopened_by_other_field(case):
    _, snapshot, item, directory, ledger = case
    item.update(receipt_status="NOT_ATTEMPTED", outcome="CONTINUE")
    ledger["items"][0].update(status="NOT_ATTEMPTED", observations={})
    versioned_save(directory / "supplement-funds" / f"{CODE}.json", ledger)
    row = snapshot["funds"][0]
    row["action"] = "DISPATCH"
    row["remaining"].append({**item, "field": "NAV"})
    first = plan(case)
    assert first["field"] == item["field"] and len(first["tried"]) == 1 and "NAV" not in first["reason"]
    row["rating_delivered"] = True
    second = plan(case, first)
    assert second["field"] == "NAV" and second["work_id"] != first["work_id"]
    assert plan(case, second)["decision"] == "NO_PROGRESS"


def test_change_only_effective_calculations_and_verified_sources(case):
    _, snapshot, item, directory, ledger = case
    row = snapshot["funds"][0]
    row.update(action="RUN_FUND_BUSINESS")
    first = plan(case)
    snapshot.update(daily_quality={"issues": ["自由描述变化"], "checked_at": later(3)},
                    announcement_check={"attempts": 32}, original_storage={"counts": {"attempts": 1}})
    item.update(summary="重写了提示", attempted_at=later(3))
    assert plan(case, first)["decision"] == "NO_PROGRESS"
    snapshot["daily_quality"]["release"] = {"periods": ["T1"]}
    changed = plan(case, first)
    assert changed["decision"] == "CONTINUE"
    new = {**ledger["items"][0], "field": "NAV", "status": "NEW_VERIFIED", "evidence_sha256": "a" * 64,
           "observations": {"source_checks": [{"source": "PRIMARY", "reason": "VERIFIED", "fact_version": "v1"}]}}
    ledger["items"].append(new)
    versioned_save(directory / "supplement-funds" / f"{CODE}.json", ledger)
    one = plan(case, changed)
    new["observations"]["source_checks"].append({"source": "OTHER", "reason": "VERIFIED", "fact_version": "v2"})
    versioned_save(directory / "supplement-funds" / f"{CODE}.json", ledger)
    two = plan(case, one)
    assert two["decision"] == one["decision"] == "CONTINUE" and two["work_id"] != one["work_id"]
    new["observations"]["source_checks"].append({"source": "OTHER", "reason": "RATE_LIMITED"})
    versioned_save(directory / "supplement-funds" / f"{CODE}.json", ledger)
    assert plan(case, two)["decision"] == "NO_PROGRESS"


def test_effective_progress_excludes_request_wrapper_and_failure_metadata(case):
    _, snapshot, item, _, ledger = case
    items = ledger["items"]
    new = {"fund_code": CODE, "field": "NAV", "status": "NEW_VERIFIED", "evidence_sha256": "a" * 64,
           "public_sources": [{"raw_sha256": "b" * 64, "body_hash": "c" * 64}],
           "evidence_index_ref": {"receipt_id": "request-1", "fact_version_id": "version-1"}}
    items.append(new)
    initial = continuation.progress_key(snapshot, CODE, items)
    new.update(status="REUSED_VERIFIED", attempted_at=later(7), evidence_sha256="f" * 64)
    new["public_sources"][0].update(raw_sha256="e" * 64, received_at=later(7))
    new["evidence_index_ref"]["receipt_id"] = "request-2"
    snapshot["funds"][0].update(worker="another", assignment_id="another")
    item.update(outcome="CONTINUE", receipt_status="REVIEW_REQUIRED", retry_at=later(9), summary="失败文案变了")
    assert continuation.progress_key(snapshot, CODE, reversed(items)) == initial
    new["public_sources"][0]["body_hash"] = "d" * 64
    assert continuation.progress_key(snapshot, CODE, items) != initial
    new["public_sources"][0]["body_hash"] = "c" * 64
    new["evidence_index_ref"]["fact_version_id"] = "version-2"
    assert continuation.progress_key(snapshot, CODE, items) != initial
    with pytest.raises(ValueError, match="FUND_ROW_MISMATCH"):
        continuation.progress_key(snapshot, "017437", items)


def test_same_review_across_dispatch_return_wait_and_partial_results(case, monkeypatch):
    ticket, snapshot, item, directory, ledger = case
    row = snapshot["funds"][0]
    row["action"] = "DISPATCH"
    item.update(receipt_status="REVIEW_REQUIRED", outcome="CONTINUE")
    row["remaining"].append({**item, "field": "OTHER", "receipt_status": "ACCESS_REQUIRED", "outcome": "WAITING"})
    ledger["items"][0].update(status="REVIEW_REQUIRED", observations={})
    path = directory / "supplement-funds" / f"{CODE}.json"
    versioned_save(path, ledger)
    monkeypatch.setattr(continuation, "busy_lock", lambda *_: pytest.fail("已持锁时不应重新试锁"))

    def locked(previous=None):
        return continuation.plan(ticket, snapshot, {"continuation": previous}, AT, locked=True)

    first = locked()
    assert first["decision"] == "CONTINUE" and first["field"] == item["field"]
    row.update(action="RETURN_TO_WORKER", rating_delivered=True)
    item.update(retry_at=later(5), summary="再次核查", attempted_at=later(2))
    snapshot["daily_quality"] = {"issues": ["RECHECK"], "release": {"periods": ["T1"]}}
    assert locked(first)["decision"] == "NO_PROGRESS"
    ledger["items"].append({"fund_code": CODE, "field": "NAV", "status": "NEW_VERIFIED",
                            "evidence_sha256": "e" * 64, "public_sources": [{"raw_sha256": "a" * 64}]})
    versioned_save(path, ledger)
    changed = locked(first)
    assert changed["decision"] == "CONTINUE" and changed["work_id"] != first["work_id"]
    ledger["items"][-1].update(attempted_at=later(5), evidence_sha256="a" * 64)
    versioned_save(path, ledger)
    assert locked(changed)["decision"] == "NO_PROGRESS"


def test_no_walk_of_unattempted_fields_through_lock(case):
    _, snapshot, item, directory, ledger = case
    row = snapshot["funds"][0]
    row["action"] = "DISPATCH"
    item.update(receipt_status="NOT_ATTEMPTED", outcome="CONTINUE")
    row["remaining"].extend({**item, "field": f"g{n}"} for n in range(90))
    ledger["items"][0].update(status="NOT_ATTEMPTED", observations={})
    versioned_save(directory / "supplement-funds" / f"{CODE}.json", ledger)
    first = plan(case)
    snapshot["busy_lock"] = "SHARED"
    locked = plan(case, first)
    assert locked["decision"] == "WAIT"
    del snapshot["busy_lock"]
    assert plan(case, locked)["decision"] == "NO_PROGRESS"
    item.update(receipt_status="ACCESS_REQUIRED", outcome="WAITING")
    assert plan(case, locked)["field"] == "g0"


def test_reissuing_order_does_not_make_an_identical_receipt_new(case):
    _, _, _, directory, _ = case
    control, receipt = setup_order(case)
    item = receipt["items"][0]
    item["public_sources"] = [{"raw_sha256": "a" * 64}]
    path = directory / "worker-receipts" / f"{CODE}.json"
    versioned_save(path, receipt)
    first = plan(case, minutes=2)
    assert first["next_step"] == "HANDOFF"
    order = dispatch_order(directory, control, CODE, "other", AT + timedelta(minutes=3))
    control["events"].append({"action": "DISPATCH", "at": later(3), "fund_code": CODE, **order})
    control["work_orders"][CODE] = order
    versioned_save(directory / "commander.json", control)
    receipt["dispatch"] = order
    item.update(attempted_at=later(4), evidence_sha256="f" * 64)
    versioned_save(path, receipt)
    same = plan(case, first, minutes=5)
    assert same["assignment_id"] != first["assignment_id"] and same["receipt_id"] != first["receipt_id"]
    assert same["decision"] == "NO_PROGRESS"
    item["public_sources"][0]["raw_sha256"] = "b" * 64
    versioned_save(path, receipt)
    assert plan(case, same, minutes=6)["next_step"] == "HANDOFF"


def test_backup_can_move_to_another_origin_but_not_a_mirror(case):
    from app.services.fund_exposure_common import read

    write_catalog(case)
    path = case[3] / "supplement-catalog.json"
    catalog = read(path)
    routes = catalog["tasks"][0]["source_routes"]
    routes.extend([{**routes[1], "source": "MIRROR"}, {**routes[1], "source": "SECOND", "origin": "EXCHANGE"}])
    versioned_save(path, catalog)
    first = plan(case)
    assert first["source_id"] == "ALTERNATE"
    second = plan(case, first)
    assert second["source_id"] == "SECOND"
    routes.pop(1)
    versioned_save(path, catalog)
    assert plan(case, second)["decision"] == "WAIT"


def test_all_source_retry_floors_and_hard_restrictions(case):
    _, snapshot, item, directory, ledger = case
    row = snapshot["funds"][0]
    row["action"] = "RETURN_TO_WORKER"
    row["remaining"].insert(0, {**item, "field": "ALT", "receipt_status": "NOT_ATTEMPTED", "outcome": "CONTINUE"})
    first = plan(case)
    assert first["field"] == "ALT"
    row["remaining"].pop(0)
    item["retry_at"] = later(1)
    next_step = plan(case, first, minutes=5)
    assert next_step["decision"] == "WAIT" and next_step["retry_at"] == later(7)
    ledger["items"][0]["observations"]["source_checks"][0]["reason"] = "NO_PERMISSION"
    versioned_save(directory / "supplement-funds" / f"{CODE}.json", ledger)
    blocked = plan(case, next_step, minutes=8)
    assert blocked["trigger"] == "PERMISSION" and "retry_at" not in blocked
