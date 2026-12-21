"""原票据内等待锁、交回或明确的来源重试时刻。只探测状态，绝不调模型或启动任务。"""

from datetime import datetime
from pathlib import Path
from time import monotonic, sleep

from app.services.fund_daily_continuation import busy_lock, plan, segment_summary
from app.services.fund_daily_stop_receipt import PROTOCOL, binding, deadline
from app.services.fund_exposure_common import now, read


def _status(directory, code):
    result = []
    for path in (directory / "commander.json", directory / "worker-receipts" / f"{code}.json",
                 directory / "supplement-funds" / f"{code}.json"):
        try:
            meta = path.stat()
            result.append((meta.st_ino, meta.st_size, meta.st_mtime_ns))
        except FileNotFoundError:
            result.append(None)
    return result


def wait_for_signal(path, ticket, step, *, seconds, clock=now, timer=monotonic, sleeper=sleep):
    """截止时间不会因重试、阻塞或系统时钟回拨向后移动。过期、错轮和已关闭均不发指令。"""
    directory, code = Path(ticket["run_dir"]), ticket["fund_code"]
    at, start = clock(), timer()
    end = deadline(ticket)
    limit = min(seconds, (end - at).total_seconds())
    target = datetime.fromisoformat(step["retry_at"]) if step.get("retry_at") else None
    if target and target >= end:
        return "OUTSIDE_WINDOW"
    waiting = step.get("awaiting_worker") or step.get("busy_lock")
    if not waiting and not target:
        return "EXTERNAL_CONDITION"
    before = _status(directory, code)
    while True:
        instant = clock()
        elapsed = timer() - start
        if instant >= end or instant < at or elapsed >= (end - at).total_seconds():
            return "EXPIRED"
        current = read(path)
        if not current.get("enabled") or binding(current) != binding(ticket):
            return "TICKET_CHANGED"
        if not busy_lock(ticket):
            if step.get("busy_lock") or _status(directory, code) != before:
                return "CHANGED"
            if target and instant >= target:
                return "RETRY_DUE"
        remaining = min(limit - elapsed, (end - instant).total_seconds())
        if remaining <= 0:
            return "STILL_WAITING"
        delay = min(0.5 if seconds <= 5 else 5, remaining)
        if target and target > instant:
            delay = min(delay, (target - instant).total_seconds())
        sleeper(delay)


def wait_after_verify(gate, ticket, snapshot, at):
    """强制模式在业务锁外等到可执行时刻。只通知复核，不将时间到达算作证据。"""
    from app.services.fund_daily_guard import mode

    if (mode(ticket) != "enforce" or ticket.get("work_guard") or snapshot.get("can_finish")
            or ticket.get("stop_protocol") != PROTOCOL or at >= deadline(ticket)):
        return None
    path = gate / "last-stop-check.json"
    previous = read(path) if path.is_file() else {}
    if not segment_summary(ticket, previous, "enforce"):
        previous = {}
    step = plan(ticket, snapshot, previous, at) or {}
    if (step.get("decision") != "WAIT" or not step.get("retry_at")
            or step.get("trigger") != "SOURCE_RETRY" or step.get("retry_exhausted")):
        return None
    result = wait_for_signal(gate / "armed.json", ticket, step, seconds=(deadline(ticket) - at).total_seconds())
    return {"status": result, "accepted": False, "trigger": step["trigger"], "retry_at": step["retry_at"],
            "field": step.get("field"), "source_id": step.get("source_id"), "deadline_at": step["deadline_at"]}
