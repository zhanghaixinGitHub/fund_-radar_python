"""限制每日任务的运行时间，记录已经完成的全持仓复核。"""

import os
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime, timedelta
from pathlib import Path

from app.services.direction_1d_protocol import digest
from app.services.fund_daily_scope import SINGLE_RUN_NAME, check_scheduled_runner
from app.services.fund_exposure_common import PROJECT, read

MAX_RUNTIME_MINUTES = 300
FUND_RUNTIME_MINUTES = {"008888": 120, "002112": 120, "017437": 120}
GATE_ROOT = PROJECT / ".local-runs/daily-recovery"
INDEPENDENT_RERUN_TICKET = "independent-rerun-budget.json"
_initializing_rerun = ContextVar("initializing_daily_rerun", default=False)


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
    if at < runtime_start(ticket):
        raise ValueError("DAILY_CLOCK_BEFORE_ORIGINAL_START")
    if at >= runtime_deadline(ticket):
        raise DailyBudgetReached(
            f"DAILY_TIME_LIMIT_PAUSED_NOT_ACCEPTED：本轮已达 {runtime_minutes(ticket)} 分钟，保留原待办。"
        )


def _require_session(ticket):
    if not ticket.get("thread_id") or ticket["thread_id"] != os.environ.get("CODEX_THREAD_ID"):
        raise ValueError("DAILY_SINGLE_HOLDING_ORIGINAL_THREAD_REQUIRED")


def check_rerun_source(code, source, at):
    """只有原会话里已暂停的批次可进入独立重跑的首次初始化。"""
    from app.services.fund_daily_commander import identity

    ticket = read(GATE_ROOT / "funds" / code / "armed.json")
    _require_session(ticket)
    if (ticket.get("fund_code") != code or ticket.get("day") != at.date().isoformat()
            or ticket.get("enabled") or ticket.get("pause_status") not in {"PAUSED_TIME_LIMIT", "PAUSED_ROUND_LIMIT"}
            or (ticket.get("source_run_dir") or ticket.get("run_dir")) != str(source)):
        raise ValueError("DAILY_RERUN_REQUIRES_PAUSED_ORIGINAL")
    original = identity(read(Path(source) / "run.json"))
    bound = ticket.get("identity") or {}
    if any(original[key] != bound.get(key) for key in ("owner_hash", "scope", "window", "day")):
        raise ValueError("DAILY_RERUN_ORIGINAL_IDENTITY_CHANGED")
    return ticket["thread_id"]


@contextmanager
def initializing_rerun():
    # 授权的重跑先初始化、后 DailyArm。仅本次初始化命令允许以原会话的暂停票据开工。
    token = _initializing_rerun.set(True)
    try:
        yield
    finally:
        _initializing_rerun.reset(token)


def _check_binding(directory, at, code):
    check_scheduled_runner(code)
    path = GATE_ROOT / "funds" / code / "armed.json"
    ticket = read(path) if path.is_file() else {}
    if (ticket.get("run_dir") != str(directory) or ticket.get("fund_code") != code
            or ticket.get("day") != at.date().isoformat() or ticket.get("enabled") is not True):
        raise ValueError("DAILY_SINGLE_HOLDING_GATE_NOT_ACTIVE")
    _require_session(ticket)
    assert_runtime(ticket, at)
    marker_path = path.with_name("active-session.json")
    if marker_path.is_file():
        marker = read(marker_path)
        if any(marker.get(key) != ticket.get(key) for key in ("fund_code", "thread_id", "day", "enabled", "armed_at")):
            raise ValueError("DAILY_SINGLE_HOLDING_SESSION_MARKER_CHANGED")
    state_path = directory / "run.json"
    binding = ticket.get("identity")
    if state_path.is_file():
        state = read(state_path)
        deadline = state["window"].get("deadline_at")
        if not deadline:
            raise ValueError("DAILY_SINGLE_HOLDING_WINDOW_DEADLINE_REQUIRED")
        if at >= datetime.fromisoformat(deadline):
            raise DailyBudgetReached("DAILY_SINGLE_HOLDING_WINDOW_EXPIRED：已到原预测窗口截止，保留原待办。")
        from app.services.fund_daily_commander import identity
        from app.services.fund_daily_stop_gate import single_scope_matches

        if (not single_scope_matches(state, code) or state.get("checked_at", "")[:10] != ticket["day"]
                or binding and binding != identity(state)):
            raise ValueError("DAILY_SINGLE_HOLDING_ORIGINAL_IDENTITY_CHANGED")
    elif binding:
        raise ValueError("DAILY_SINGLE_HOLDING_ORIGINAL_STATE_MISSING")
    return ticket


def assert_daily_budget(directory, at):
    directory = Path(directory).resolve()
    single_run = SINGLE_RUN_NAME.fullmatch(directory.name)
    if single_run:
        _check_binding(directory, at, single_run[1])
        return
    independent = directory / INDEPENDENT_RERUN_TICKET
    if independent.is_file():
        ticket = read(independent)
        check_scheduled_runner(ticket.get("fund_code"))
        if (Path(ticket["run_dir"]).resolve() != directory
                or ticket.get("mode") != "AUTHORIZED_INDEPENDENT_RERUN"):
            raise ValueError("DAILY_RERUN_BUDGET_BINDING_INVALID")
        assert_runtime(ticket, at)
        if at >= datetime.fromisoformat(ticket["window_deadline_at"]):
            raise DailyBudgetReached("DAILY_RERUN_WINDOW_EXPIRED：补跑已到原预测窗口截止，保留原待办。")
        if code := ticket.get("fund_code"):
            if _initializing_rerun.get():
                _require_session(ticket)
                check_rerun_source(code, ticket["source_run_dir"], at)
            else:
                binding = _check_binding(directory, at, code)
                if (not binding.get("independent_rerun") or binding["armed_at"] != ticket["armed_at"]
                        or binding.get("source_run_dir") != ticket.get("source_run_dir")
                        or ticket.get("thread_id", binding["thread_id"]) != binding["thread_id"]):
                    raise ValueError("DAILY_RERUN_BUDGET_BINDING_INVALID")
        elif (directory / "run.json").is_file():
            if (read(directory / "run.json").get("scope_selection") or {}).get("policy") == "SINGLE_HOLDING":
                raise ValueError("DAILY_RERUN_BUDGET_BINDING_INVALID")
        return
    # 不能移除单基金重跑票据或换目录名后落入不受单基金时限约束的旧总任务通道。
    state_path = directory / "run.json"
    if directory.parent == PROJECT / ".local-runs" and state_path.is_file():
        if (read(state_path).get("scope_selection") or {}).get("policy") == "SINGLE_HOLDING":
            raise ValueError("DAILY_SINGLE_HOLDING_GATE_NOT_ACTIVE")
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
