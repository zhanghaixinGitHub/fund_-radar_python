"""单基金派工、交回和接收。由总指挥在原控制锁内写入，回调只读。"""

from datetime import datetime

from app.services.direction_1d_protocol import digest
from app.services.fund_daily_budget import assert_daily_budget, runtime_deadline
from app.services.fund_exposure_common import read
from app.services.fund_materials_store import versioned_save


def _facts(value):
    if isinstance(value, list):
        return [_facts(item) for item in value]
    if isinstance(value, dict):
        return {k: _facts(v) for k, v in value.items() if k not in {
            "checked", "checked_at", "checkedAt", "attempted_at", "reviewed_at",
            "attempts", "check_count", "retry_count", "summary",
        }}
    return value


def receipt_id(receipt):
    """同一交回按工作号和逐项证据去重，不按文件位置、行顺序、措辞或审阅时间计次。"""
    keys = ("fund_code", "field", "required_date", "status", "evidence_sha256", "attempted_source",
            "observations", "public_sources")
    return digest([receipt["identity"], receipt["fund_code"], receipt.get("dispatch"),
                   sorted(digest([_facts(row.get(k)) for k in keys]) for row in receipt["items"])])


def dispatch_order(directory, control, code, worker, at, *, sequence=None):
    from app.services.fund_daily_budget import GATE_ROOT
    from app.services.fund_daily_guard import supplement_deadline

    ticket = read(GATE_ROOT / "funds" / code / "armed.json")
    binding = control["identity"]
    if (ticket.get("identity") != binding or ticket.get("fund_code") != code
            or ticket.get("run_dir") != str(directory.resolve()) or ticket.get("enabled") is not True
            or not ticket.get("thread_id") or ticket.get("day") != binding["day"]):
        raise ValueError("COMMANDER_DISPATCH_TICKET_CHANGED")
    end = min(runtime_deadline(ticket), datetime.fromisoformat(binding["window"]["deadline_at"]))
    if not datetime.fromisoformat(ticket["armed_at"]) <= at < end:
        raise ValueError("COMMANDER_DISPATCH_OUTSIDE_BUDGET")
    order = {"worker": worker, "dispatched_at": at.isoformat(), "run_dir": ticket["run_dir"],
             "deadline_at": end.isoformat(), "sequence": sequence or len(control["events"]) + 1}
    if collection_end := supplement_deadline(ticket):
        if at >= collection_end:
            raise ValueError("COMMANDER_SUPPLEMENT_DEADLINE")
        order["supplement_deadline_at"] = collection_end.isoformat()
    order["assignment_id"] = digest([binding, ticket["thread_id"], ticket["armed_at"], order])
    return order


def active_order(directory, control, code, at):
    order = control.get("work_orders", {}).get(code)
    worker = control.get("assignments", {}).get(code)
    if not order or not worker:
        raise ValueError("COMMANDER_NO_ACTIVE_DISPATCH")
    sequence = order["sequence"]
    if type(sequence) is not int or not 1 <= sequence <= len(control["events"]):
        raise ValueError("COMMANDER_DISPATCH_CHANGED")
    event = control["events"][sequence - 1]
    if (event.get("action") != "DISPATCH" or event.get("fund_code") != code or event.get("at") != order["dispatched_at"]
            or any(event.get(key) != value for key, value in order.items())):
        raise ValueError("COMMANDER_DISPATCH_CHANGED")
    start = datetime.fromisoformat(order["dispatched_at"])
    expected = dispatch_order(directory, control, code, worker, start, sequence=sequence)
    if expected != order or not start <= at < datetime.fromisoformat(order["deadline_at"]):
        raise ValueError("COMMANDER_DISPATCH_CHANGED_OR_LATE")
    return order


def template_order(directory, binding, code):
    path = directory / "commander.json"
    if not path.is_file():
        return {}
    control = read(path)
    if control["identity"] != binding:
        raise ValueError("COMMANDER_RUN_IDENTITY_CHANGED")
    order = control.get("work_orders", {}).get(code)
    return {"dispatch": order} if order else {}


def check_handoff(directory, receipt, at):
    """已接收的原回执不可覆盖新派工。迟到或错派的原件留在交回目录，不进入正式台账。"""
    code = receipt["fund_code"]
    path = directory / "commander.json"
    if not path.is_file():
        raise ValueError("COMMANDER_NO_ACTIVE_DISPATCH")
    control = read(path)
    if control["identity"] != receipt["identity"]:
        raise ValueError("COMMANDER_RUN_IDENTITY_CHANGED")
    token = receipt_id(receipt)
    if token in control.get("accepted_receipts", {}):
        return None, {"receipt_id": token, "status": "ALREADY_ACCEPTED"}
    order = active_order(directory, control, code, at)
    if receipt.get("dispatch") != order:
        raise ValueError("COMMANDER_WORKER_DISPATCH_MISMATCH")
    pending = control.get("pending_receipts", {}).get(code)
    if pending:
        if pending["receipt_id"] != token:
            raise ValueError("COMMANDER_HANDOFF_ACCEPT_FIRST")
        return None, {"receipt_id": token, "status": "AWAITING_ACCEPT"}
    return control, {"receipt_id": token, "assignment_id": order["assignment_id"]}


def check_attempts(directory, code, binding, order, rows):
    """继承上轮未变条目，不允许回滚已核条目或用派工前的旧尝试冒充新交回。"""
    from app.services.fund_daily_supplements import task_key

    ledger = read(directory / "supplement-funds" / f"{code}.json")
    old = {task_key(item): item for item in ledger["items"]}
    if (ledger.get("fund_code") != code or any(ledger.get(k) != binding[k] for k in ("day", "job_id", "window"))
            or len(old) != len(ledger["items"]) or old.keys() != {task_key(row) for row in rows}):
        raise ValueError("COMMANDER_HANDOFF_LEDGER_CHANGED")
    start = datetime.fromisoformat(order["dispatched_at"])
    attempted_in_order = False
    for row in rows:
        prior = old[task_key(row)]
        if row["status"] == "NOT_ATTEMPTED":
            if prior["status"] != "NOT_ATTEMPTED":
                raise ValueError("COMMANDER_HANDOFF_STALE_ITEM")
            continue
        attempted = datetime.fromisoformat(row["attempted_at"])
        previous = prior.get("attempted_at")
        if attempted < start or (previous and attempted < datetime.fromisoformat(previous)):
            if any(prior.get(k) != row.get(k) for k in (
                "attempted_at", "status", "evidence_sha256", "attempted_source", "observations", "public_sources",
            )):
                raise ValueError("COMMANDER_HANDOFF_STALE_ITEM")
        else:
            attempted_in_order = True
    if not attempted_in_order:
        raise ValueError("COMMANDER_HANDOFF_NO_ATTEMPTS")


def save_pending(directory, control, code, rows, handoff, at):
    ledger = read(directory / "supplement-funds" / f"{code}.json")
    binding = control["identity"]
    if (ledger.get("items") != rows or ledger.get("fund_code") != code
            or any(ledger.get(k) != binding[k] for k in ("day", "job_id", "window"))):
        raise ValueError("COMMANDER_HANDOFF_LEDGER_READBACK")
    assert_daily_budget(directory, at)
    order = active_order(directory, control, code, at)
    control.setdefault("pending_receipts", {})[code] = {
        **handoff, "merged_at": at.isoformat(), "ledger_sha256": digest(ledger),
    }
    control["events"].append({"action": "MERGE", "fund_code": code, "worker": order["worker"],
                              "at": at.isoformat(), **handoff})
    versioned_save(directory / "commander.json", control)


def complete_order(directory, control, code, action, at):
    order = active_order(directory, control, code, at)
    pending = control.get("pending_receipts", {}).get(code)
    details = {"assignment_id": order["assignment_id"], "worker": order["worker"]}
    if action == "accept":
        merged = next((e for e in reversed(control["events"]) if e["action"] == "MERGE"), {})
        if (not pending or pending["assignment_id"] != order["assignment_id"]
                or merged.get("at") != pending["merged_at"] or merged.get("fund_code") != code
                or merged.get("assignment_id") != order["assignment_id"]
                or merged.get("receipt_id") != pending["receipt_id"]
                or not datetime.fromisoformat(order["dispatched_at"]) <= datetime.fromisoformat(
                    pending["merged_at"]) <= at
                or digest(read(directory / "supplement-funds" / f"{code}.json")) != pending["ledger_sha256"]):
            raise ValueError("COMMANDER_MERGED_RECEIPT_REQUIRED")
        token = pending["receipt_id"]
        control.setdefault("accepted_receipts", {})[token] = {**details, "accepted_at": at.isoformat()}
        details["receipt_id"] = token
        del control["pending_receipts"][code]
    elif pending:
        raise ValueError("COMMANDER_HANDOFF_ACCEPT_FIRST")
    del control["work_orders"][code]
    return details
