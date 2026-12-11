"""限制每日任务的运行时间，记录已经完成的全持仓复核。"""

from datetime import datetime, timedelta
from pathlib import Path

from app.services.direction_1d_protocol import digest
from app.services.fund_daily_scope import SINGLE_RUN_NAME
from app.services.fund_exposure_common import PROJECT, read

MAX_RUNTIME_MINUTES = 300
FUND_RUNTIME_MINUTES = {"008888": 120, "002112": 120}
GATE_ROOT = PROJECT / ".local-runs/daily-recovery"
INDEPENDENT_RERUN_TICKET = "independent-rerun-budget.json"


class DailyBudgetReached(Exception):
    """整轮到时，避免按普通的单基金错误继续下一项。"""


def runtime_start(ticket):
    start = datetime.fromisoformat(ticket["armed_at"])
    if start.tzinfo is None:
        raise ValueError("DAILY_ROUND_START_TIMEZONE_REQUIRED")
    return start


def runtime_minutes(ticket):
    return FUND_RUNTIME_MINUTES.get(ticket.get("fund_code"), MAX_RUNTIME_MINUTES)


def runtime_deadline(ticket):
    return runtime_start(ticket) + timedelta(minutes=runtime_minutes(ticket))


def assert_runtime(ticket, at):
    if at >= runtime_deadline(ticket):
        raise DailyBudgetReached(
            f"DAILY_TIME_LIMIT_PAUSED_NOT_ACCEPTED：本轮已达 {runtime_minutes(ticket)} 分钟，保留原待办。"
        )


def assert_daily_budget(directory, at):
    directory = Path(directory).resolve()
    single_run = SINGLE_RUN_NAME.fullmatch(directory.name)
    if single_run:
        path = GATE_ROOT / "funds" / single_run[1] / "armed.json"
        ticket = read(path) if path.is_file() else {}
        if (ticket.get("run_dir") != str(directory) or ticket.get("fund_code") != single_run[1]
                or ticket.get("day") != at.date().isoformat() or not ticket.get("enabled")):
            raise ValueError("DAILY_SINGLE_HOLDING_GATE_NOT_ACTIVE")
        assert_runtime(ticket, at)
        state_path = directory / "run.json"
        if state_path.is_file():
            deadline = read(state_path)["window"].get("deadline_at")
            if deadline and at >= datetime.fromisoformat(deadline):
                raise DailyBudgetReached("DAILY_SINGLE_HOLDING_WINDOW_EXPIRED：已到原预测窗口截止，保留原待办。")
        return
    independent = directory / INDEPENDENT_RERUN_TICKET
    if independent.is_file():
        ticket = read(independent)
        if (Path(ticket["run_dir"]).resolve() != directory
                or ticket.get("mode") != "AUTHORIZED_INDEPENDENT_RERUN"):
            raise ValueError("DAILY_RERUN_BUDGET_BINDING_INVALID")
        assert_runtime(ticket, at)
        if at >= datetime.fromisoformat(ticket["window_deadline_at"]):
            raise DailyBudgetReached("DAILY_RERUN_WINDOW_EXPIRED：补跑已到原预测窗口截止，保留原待办。")
        return
    path = GATE_ROOT / "armed.json"
    if not path.is_file():
        return
    ticket = read(path)
    if (ticket.get("run_dir") and Path(ticket["run_dir"]).resolve() == directory
            and not ticket.get("accepted_at")):
        assert_runtime(ticket, at)


def round_progress(ticket, at):
    start = runtime_start(ticket)
    deadline = runtime_deadline(ticket)
    completed = ticket.get("completed_rounds", 0)
    if type(completed) is not int or completed < 0:
        raise ValueError("DAILY_ROUND_COUNT_INVALID")
    return {"started_at": start.isoformat(),
            "deadline_at": deadline.isoformat(), "max_runtime_minutes": runtime_minutes(ticket),
            "limit_reached": at >= deadline,
            "elapsed_minutes": round(max(0, (at - start).total_seconds()) / 60, 3),
            "completed_rounds": completed, "current_round": completed + 1}


def complete_round(ticket, commander, at):
    """一轮必须覆盖全持仓实际验收；同一批回执重复提交不能累计轮数。"""
    assert_runtime(ticket, at)
    progress = round_progress(ticket, at)
    if commander.control.get("assignments"):
        raise ValueError("DAILY_ROUND_WORKERS_STILL_ACTIVE")
    snapshot = commander.snapshot()
    if commander.audit.get("status") == "RECEIPTS_INCOMPLETE":
        raise ValueError("DAILY_ROUND_RECEIPTS_INCOMPLETE")
    reviewed = commander.control.get("acceptances", {})
    checkpoint = {}
    missing = []
    round_start = datetime.fromisoformat(ticket.get("round_started_at") or ticket["armed_at"])
    for row in snapshot["funds"]:
        code = row["fund_code"]
        proof = reviewed.get(code, {})
        current = commander.fingerprint(code)
        checked = proof.get("checked_at")
        if proof.get("fingerprint") != current or not checked:
            missing.append(code)
            continue
        checkpoint[code] = {"fingerprint": current, "checked_at": checked}
    token = digest(checkpoint)
    if ticket.get("last_round_checkpoint") == token:
        return ticket, "ALREADY_RECORDED"
    for row in snapshot["funds"]:
        code = row["fund_code"]
        if code not in checkpoint:
            continue
        stamp = datetime.fromisoformat(checkpoint[code]["checked_at"])
        path = commander.directory / "supplement-funds" / (code + ".json")
        ledger = read(path) if path.is_file() else {}
        if (stamp.tzinfo is None or stamp < round_start or stamp > at
                or not ledger.get("items") or any(item.get("status") == "NOT_ATTEMPTED"
                                                 for item in ledger["items"])
                or row["action"] in {"REPAIR_RECEIPTS", "DISPATCH", "VERIFY_RETURN", "COLLECT_WORKER"}
                or row["action"] == "RUN_FUND_BUSINESS" and not row.get("reviews_saved")):
            missing.append(code)
    if missing or set(checkpoint) != set(commander.state["scope"]):
        raise ValueError("DAILY_ROUND_NOT_REVIEWED:" + ",".join(sorted(set(missing))))
    count = progress["completed_rounds"] + 1
    result = {**ticket, "completed_rounds": count, "round_started_at": at.isoformat(),
              "last_round_checkpoint": token, "round_history": [*ticket.get("round_history", []), {
                  "round": count, "completed_at": at.isoformat(), "scope": commander.state["scope"],
                  "checkpoint": checkpoint}]}
    return result, "RECORDED"
