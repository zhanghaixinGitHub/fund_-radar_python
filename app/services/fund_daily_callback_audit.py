"""手动只读回放已关闭的单基金票据。只查短记录，不在 Stop 回调中扫描历史。"""

import json
from collections import Counter
from datetime import datetime
from pathlib import Path

from app.services.direction_1d_protocol import digest
from app.services.fund_daily_budget import FUND_RUNTIME_MINUTES, runtime_deadline

ENTRY = "last-hook-invocation.json"
CHECK = "last-stop-check.json"
RESPONSE = "last-hook-response.json"


def _record(path, *, archive=False):
    # 这里只读独立的小型哈希记录，不展开外部引用，也不跟随归档里的 source_path。
    with path.open("rb") as stream:
        raw = stream.read(65537)
    if len(raw) > 65536:
        raise ValueError("CALLBACK_AUDIT_RECORD_TOO_LARGE")
    item = json.loads(raw)
    if (not isinstance(item, dict) or set(item) != {"hash", "payload"} or
            not isinstance(item["payload"], dict) or digest(item["payload"]) != item["hash"] or
            (archive and item["hash"] != path.stem)):
        raise ValueError("CALLBACK_AUDIT_HASH_MISMATCH")
    return item["payload"]


def _records(gate):
    for index, path in enumerate((gate / "versions").glob("*.json")):
        if index >= 256:
            raise ValueError("CALLBACK_AUDIT_NARROW_HISTORY_REQUIRED")
        item = _record(path, archive=True)
        if item["source_file"] in (ENTRY, CHECK, RESPONSE):
            yield item["source_file"], item["value"]
    for name in (ENTRY, CHECK, RESPONSE):
        if (gate / name).is_file():
            yield name, _record(gate / name)


def _stage(ticket, control, check, deadline, missing_response):
    if not check:
        return "CHECK_MISSING"
    if missing_response:
        return "RESPONSE_MISSING"
    if check["status"] == "ACCEPTED":
        verified = (
            check.get("accepted") is True and check.get("identity") == ticket["identity"]
            and ticket.get("accepted_at") == check["checked_at"]
            and datetime.fromisoformat(check["checked_at"]) < deadline
            and control["status"] == "SUCCEEDED"
            and any(event["action"] == "FINISH" for event in control["events"])
        )
        return "ACCEPTANCE_RECORDED" if verified else "INCONSISTENT_ACCEPTANCE"
    if check["status"].startswith("PAUSED_") and check.get("accepted") is False:
        return "PAUSE_RECORDED"
    return "NO_TERMINAL_CHECK"


def audit_history(gate: Path, directory: Path) -> dict:
    """按原会话、开启时间、轮次和本次调用号配对。旧版以入口时间替代调用号。"""
    ticket = _record(gate / "armed.json")
    control = _record(directory / "commander.json")
    code = ticket["fund_code"]
    bound = ticket["identity"]
    if (ticket["enabled"] is not False or code not in FUND_RUNTIME_MINUTES or not ticket["thread_id"]
            or ticket["run_dir"] != str(directory.resolve()) or bound != control["identity"]
            or bound["day"] != ticket["day"] or bound["scope"] != [code]):
        raise ValueError("CALLBACK_AUDIT_BINDING_MISMATCH")
    start = datetime.fromisoformat(ticket["armed_at"])
    deadline = min(runtime_deadline(ticket), datetime.fromisoformat(bound["window"]["deadline_at"]))
    entries, checks, responses = {}, {}, {}
    for name, row in _records(gate):
        if name == RESPONSE:
            target, key = responses, row["invocation_id"]
        else:
            entry = name == ENTRY
            if row.get("session_id" if entry else "thread_id") != ticket["thread_id"]:
                continue
            if entry and (row.get("event_name") != "Stop" or row.get("applicable") is not True):
                continue
            stamp = datetime.fromisoformat(row["received_at" if entry else "checked_at"])
            if stamp < start:
                continue
            # 一个 turn 可以多次被退回。两个版本的配对键绝不混用。
            key = (row.get("turn_id"), row.get("invocation_id"), stamp)
            target = entries if entry else checks
        if key in target and target[key] != row:
            raise ValueError("CALLBACK_AUDIT_CONFLICT")
        target[key] = row
    if ticket.get("stop_protocol") == "R05_V1":
        # 接收与作决定分两次取时。只配对同一次调用、同一轮、同向且在外层时限内的响应。
        for rows in (entries, checks):
            identifiers = [k[1] for k in rows if k[1]]
            if len(set(identifiers)) != len(identifiers):
                raise ValueError("CALLBACK_AUDIT_CONFLICT")
        index = {k[:2]: k for k in checks if k[1]}
        for key in entries:
            other = index.get(key[:2])
            reply = responses.get(key[1], {})
            if (other and other != key and 0 < (other[2] - key[2]).total_seconds() < 60
                    and reply.get("status") == checks[other]["status"]
                    and type(reply.get("elapsed_ms")) is int and 0 <= reply["elapsed_ms"] < 60000):
                checks[key] = checks.pop(other)
    ordered = sorted(entries, key=lambda k: k[2])
    matched = entries.keys() & checks.keys()
    last = ordered[-1] if ordered else None
    check = checks.get(last)
    response = responses.get(last[1]) if last and last[1] else None
    actions = Counter(event["action"] for event in control["events"])
    last_action_at = {event["action"]: event.get("at") for event in control["events"]}
    return {
        "fund_code": code, "day": ticket["day"], "armed_at": ticket["armed_at"],
        "deadline": deadline.isoformat(), "closed_by": ticket.get("pause_source"),
        "ticket_pause": ticket.get("pause_status"), "paused_at": ticket.get("paused_at"),
        "control_status": control["status"], "actions": dict(actions), "last_action_at": last_action_at,
        "dispatch_without_accept": bool(actions["DISPATCH"] and not actions["ACCEPT"]),
        "entry_count": len(entries), "matched_count": len(matched),
        "missing_checks": len(entries) - len(matched), "unmatched_checks": len(checks) - len(matched),
        "check_counts": dict(Counter(checks[key]["status"] for key in matched)),
        "last_entry_at": last[2].isoformat() if last else None,
        "last_check_status": check["status"] if check else None,
        "last_entry_gap_seconds": round((last[2] - ordered[-2][2]).total_seconds(), 3) if len(ordered) > 1 else None,
        "seconds_until_deadline_at_last_entry": round((deadline - last[2]).total_seconds(), 3) if last else None,
        "last_response_ms": response.get("elapsed_ms") if response else None,
        "last_stage": _stage(ticket, control, check, deadline, last[1] and not response) if last else "NO_ENTRY",
    }
