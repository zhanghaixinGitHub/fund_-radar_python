"""新单基金批次的用量和工作记录。只收紧新工作，不授予验收或改写业务结果。"""

import os
from datetime import datetime, timedelta
from pathlib import Path

from app.services.direction_1d_protocol import digest
from app.services.fund_daily_quality import CODES
from app.services.fund_daily_token_meter import RESERVE_POLICIES, RESERVE_POLICY, measure
from app.services.fund_exposure_common import read, save

VERSION = "R05_BUDGET_1"
START = "2026-12-20"
RESERVE_START = "2026-12-21"
WARN, LIMIT = 200_000, 300_000
SUPPLEMENT_MINUTES = 30
COLLECTION_ACTIONS = {"dispatch", "supplement", "resume", "initialize"}
CLOSEOUT_ACTIONS = {"DISPATCH", "RETURN_TO_WORKER", "WAITING", "RUN_FUND_BUSINESS", "RETURN_BUSINESS_GAPS",
                    "REVIEWED_NO_DIRECTION"}
CLOSED_REASON = "补件时限已到，停止派工、查源和重试。只用已核资料收尾，缺口保留，不得算作通过。"
PAUSES = {"PAUSED_TOKEN_LIMIT", "PAUSED_TOKEN_RESERVE", "PAUSED_METER", "PAUSED_NO_PROGRESS", "PAUSED_WAITING"}
_BAD = (KeyError, TypeError, ValueError, AttributeError, FileNotFoundError, IndexError)
COUNTERS = ("total_tokens", "input_tokens", "cached_input_tokens", "uncached_input", "output_tokens",
            "events", "children", "issues")


class WorkStopped(ValueError):
    def __init__(self, info):
        self.info = info
        super().__init__(info["reason"])


def configure(ticket):
    """仅在首次开启时固化。旧票和明确隔离的观察演练不升级。"""
    from app.services.fund_daily_stop_receipt import PROTOCOL

    if (ticket.get("fund_code") in CODES and ticket.get("stop_protocol") == PROTOCOL
            and ticket["day"] >= START and not ticket.get("independent_rerun")):
        mode = os.environ.get("FUND_DAILY_PROGRESS_GATE", "enforce")
        if mode not in {"observe", "off", "enforce"}:
            raise ValueError("DAILY_PROGRESS_MODE_INVALID")
        ticket["progress_mode"] = mode
        if mode == "enforce":
            ticket["work_guard"] = VERSION
            ticket["supplement_minutes"] = SUPPLEMENT_MINUTES
            if ticket["fund_code"] == "008888" and ticket["day"] >= RESERVE_START:
                ticket["token_reserve"] = RESERVE_POLICY


def supplement_deadline(ticket, window=None):
    """取首次开启后 30 分钟、整轮期限和预测窗口中最早者，绑定不会重置。"""
    if ticket.get("work_guard") != VERSION or "supplement_minutes" not in ticket:
        return None
    if ticket["supplement_minutes"] != SUPPLEMENT_MINUTES:
        raise ValueError("DAILY_SUPPLEMENT_POLICY_CHANGED")
    from app.services.fund_daily_budget import runtime_deadline, runtime_start

    end = min(runtime_deadline(ticket), runtime_start(ticket) + timedelta(minutes=SUPPLEMENT_MINUTES))
    for item in ((ticket.get("identity") or {}).get("window"), window):
        if item and item.get("deadline_at"):
            end = min(end, datetime.fromisoformat(item["deadline_at"]))
    return end


def supplement_status(ticket, at, window=None):
    deadline = supplement_deadline(ticket, window)
    if not deadline:
        return {}
    return {"supplement_deadline_at": deadline.isoformat(), "supplement_closed": at >= deadline}


def _show_deadline(info, ticket, at):
    info.update(supplement_status(ticket, at))
    if info.get("supplement_closed"):
        info.update(dispatch_allowed=False, supplement_allowed=False)
        if not info["stop_new_work"]:
            info.update(reason=CLOSED_REASON, trigger="SUPPLEMENT_DEADLINE")
    return info


def collection_deadline(directory, window=None):
    """只在采集入口读取一次票据，逐条开始前仅检查时钟。"""
    return supplement_deadline(_lookup(directory)[1], window)


def closeout_action(row, *, verified=False):
    """只改变下一步，不改变原待办、交付结果、验收条件和在途交接。"""
    if row["action"] not in CLOSEOUT_ACTIONS:
        return row["action"]
    if row.get("receipt_bound"):
        return "WAITING" if row.get("reviews_saved") and row.get("advice_delivered") else "RETURN_BUSINESS_GAPS"
    counts = row.get("counts") or {}
    usable = verified or any(counts.get(k, 0) > 0 for k in ("REUSED_VERIFIED", "NEW_VERIFIED"))
    return "RUN_FUND_BUSINESS" if usable else "WAITING"


def mode(ticket):
    if ticket.get("work_guard"):
        return "enforce"
    return ticket.get("progress_mode", os.environ.get("FUND_DAILY_PROGRESS_GATE", "observe"))


def _path(gate, ticket):
    from app.services.fund_daily_execution import report_path

    return report_path(gate, ticket).with_name("work-guard.json")


def _key(ticket):
    parts = [VERSION, ticket["day"], ticket["fund_code"], ticket["thread_id"], ticket["armed_at"], ticket["run_dir"]]
    if "supplement_minutes" in ticket:
        parts.append(ticket["supplement_minutes"])
    if "token_reserve" in ticket:
        if (ticket["token_reserve"] not in RESERVE_POLICIES or ticket["fund_code"] != "008888"
                or ticket["day"] < RESERVE_START or ticket.get("independent_rerun")):
            raise ValueError("DAILY_TOKEN_RESERVE_CHANGED")
        parts.append(ticket["token_reserve"])
    return digest(parts)


def _read(path, ticket):
    data = read(path)
    info = data["summary"]
    if (ticket["work_guard"] != VERSION or data["key"] != _key(ticket)
            or data["identity"] not in (None, digest(ticket.get("identity")))
            or info["status"] not in PAUSES | {"OPEN", "CONSERVE"}
            or info["stop_new_work"] is not (info["status"] in PAUSES) or info["limit_tokens"] != LIMIT
            or not datetime.fromisoformat(info["checked_at"]).tzinfo
            or not isinstance(data["seen"], list) or not isinstance(data["dispatch"], dict)):
        raise ValueError("DAILY_WORK_GUARD_BINDING")
    return data


def _missing():
    return {"status": "PAUSED_METER", "stop_new_work": True, "meter": "UNKNOWN", "total_tokens": None,
            "limit_tokens": LIMIT, "reason": "用量记录缺失、损坏或不属于本轮，保留原待办，停止新增工作。"}


def current(gate, ticket, *, at=None):
    if not ticket.get("work_guard"):
        return {}
    try:
        info = _read(_path(gate, ticket), ticket)["summary"]
        return _show_deadline(info, ticket, at) if at is not None else info
    except _BAD:
        return _missing()


def _lookup(directory):
    from app.services.fund_daily_budget import GATE_ROOT
    from app.services.fund_daily_scope import SINGLE_RUN_NAME

    directory = Path(directory).resolve()
    match = SINGLE_RUN_NAME.fullmatch(directory.name)
    if not match or match[1] not in CODES:
        return None, {}
    gate = GATE_ROOT / "funds" / match[1]
    path = gate / "armed.json"
    ticket = read(path) if path.is_file() else {}
    if ticket.get("run_dir") != str(directory) or ticket.get("fund_code") != match[1]:
        return None, {}
    return gate, ticket


def summary(run_dir, *, at=None):
    gate, ticket = _lookup(run_dir)
    return current(gate, ticket, at=at)


def _pause(info, status, reason):
    info.update(status=status, stop_new_work=True, reason=reason)
    if "new_work_tokens" in info:
        info["new_work_tokens"] = 0


def _headroom(info, ticket, usage):
    """为尚未入账的本次请求和最终回复留量。估算不加入计量。"""
    if ticket.get("token_reserve") not in RESERVE_POLICIES or info["meter"] != "OBSERVED":
        return
    total = info["total_tokens"]
    recent = usage.get("recent_main_tokens")
    if (type(total) is not int or not isinstance(recent, list) or not 1 <= len(recent) <= 3
            or any(type(n) is not int or n <= 0 for n in recent) or sum(recent) > total):
        info.update(meter="PARTIAL", issues=sorted(set(info.get("issues") or []) | {"NO_RECENT_COUNTER"}))
        return
    intervals = max(1, len(recent) - 1)
    rise = (max(0, recent[-1] - recent[0]) + intervals - 1) // intervals
    estimate = max(recent) + rise
    reserve = 2 * estimate + rise
    remaining = max(0, LIMIT - total)
    available = max(0, remaining - reserve)
    # 检查结果返回后才会记录本次请求。新票还须容纳完整的下一步，旧票沿用原边界。
    if ticket["token_reserve"] == RESERVE_POLICY and available < estimate:
        available = 0
    info.update(remaining_tokens=remaining, estimated_next_tokens=estimate, reserve_tokens=reserve,
                new_work_tokens=available)


def _allow_first_arm(ticket, usage, first):
    """008888 新票只容许已核实的原会话尚未写入首笔计数。旧票仍按开票时的规则。"""
    if (ticket.get("fund_code") != "008888" or ticket.get("token_reserve") != RESERVE_POLICY
            or ticket.get("independent_rerun")):
        return True
    if (not first or ticket.get("enabled") is not True or usage.get("status") != "UNKNOWN"
            or usage.get("total_tokens") is not None or usage.get("events") is not None
            or usage.get("children") != 0 or usage.get("issues") != ["NO_CURRENT_COUNTER", "NO_MEASURED_USAGE"]):
        return False
    # 计量器先核派发和会话关系。首笔延迟必须有且仅有本轮主会话，不能把缺日志或半行当成延迟。
    cursor = usage.get("cursor")
    traces = cursor.get("traces") if isinstance(cursor, dict) else None
    root = ticket.get("thread_id")
    if not root or not isinstance(traces, dict) or set(traces) != {root}:
        return False
    trace = traces[root]
    return (isinstance(trace, dict) and trace.get("thread") == root and trace.get("day") == ticket["day"]
            and trace.get("identified") is True and trace.get("role") == "current" and trace.get("pending") == 0
            and not trace.get("skip_remainder") and not trace.get("unverified") and not trace.get("models"))


def _spend(data, ticket, at, action):
    old = data.get("summary", {})
    previous = data.get("cursor")
    usage = measure(ticket, at, previous=previous)
    data["cursor"] = usage.get("cursor")
    info = {k: usage.get(k) for k in COUNTERS}
    info.update(status="OPEN", stop_new_work=False, checked_at=at.isoformat(), action=action,
                limit_tokens=LIMIT, meter=usage["status"], reason="只补有可用来源的缺口，先看本轮短摘要。")
    total = usage.get("total_tokens")
    if type(total) is int and total < (old.get("total_tokens") or 0):
        info.update(meter="PARTIAL", issues=sorted(set(info.get("issues") or []) | {"COUNTER_DECREASED"}))
    _headroom(info, ticket, usage)
    if old.get("stop_new_work") and not (old.get("status") == "PAUSED_TOKEN_RESERVE"
                                         and type(total) is int and total >= LIMIT):
        _pause(info, old["status"], old["reason"])
    elif type(total) is int and total >= LIMIT:
        _pause(info, "PAUSED_TOKEN_LIMIT", "已达普通日用量线。停止新派工和补查，只收已有结果、验收并报告。")
    elif info["meter"] != "OBSERVED" or type(total) is not int:
        # 刚开始时宿主可能尚未写入首个计数。允许初始化，绑定后必须复核。
        if (action == "arm" and not ticket.get("identity")
                and _allow_first_arm(ticket, usage, not old and previous is None)):
            info.update(status="CONSERVE", reason="仅初始化并绑定原轮，等待可核实的用量。")
        else:
            _pause(info, "PAUSED_METER", "用量不完整或计数回退，不能按零继续。仅收尾并保留待办。")
    elif info.get("new_work_tokens") == 0:
        _pause(info, "PAUSED_TOKEN_RESERVE",
               "按近期用量估算，再新增一次工作并收尾可能触线。只核已有回执，简短报告，不再重复查用量。")
    elif total >= WARN:
        info.update(status="CONSERVE", reason="已到预警线，合并必要操作，优先核对现有结果，不展开长资料。")
    _show_deadline(info, ticket, at)
    data["summary"] = info
    return info


def _next(data, ticket, snapshot, at, action):
    from app.services.fund_daily_continuation import business_progress, closeout_for_ticket, plan

    info = data["summary"]
    code = ticket["fund_code"]
    if snapshot.get("identity") != ticket["identity"] or ticket["identity"].get("scope") != [code]:
        raise ValueError("DAILY_WORK_GUARD_SCOPE")
    if info.get("supplement_closed") and action in COLLECTION_ACTIONS:
        return
    if action == "dispatch":
        # 同一派工前只消耗一次实际路径。Stop 提示尚未执行，不能冒充一次派工。
        row, = snapshot["funds"]
        if row["action"] not in {"DISPATCH", "RETURN_TO_WORKER", "WAITING"}:
            info.update(next_step=row["action"], dispatch_allowed=False, reason="先完成本轮已有步骤，不能另派。")
            return
        step = plan(ticket, snapshot, {"continuation": data["dispatch"]}, at, locked=True)
        if not step:
            raise ValueError("DAILY_WORK_GUARD_UNCLASSIFIED")
        if step["decision"] != "CONTINUE":
            _pause(info, "PAUSED_WAITING" if step["decision"] == "WAIT" else "PAUSED_NO_PROGRESS",
                   step["reason"])
        elif step["next_step"] in {"RUN_FUND_BUSINESS", "RETURN_BUSINESS_GAPS"}:
            # 尚无可派的取件项。保留本轮业务步骤，不能把它登记成已派工或耗掉续办次数。
            info.update(dispatch_allowed=False, reason=step["reason"])
        else:
            data["dispatch"] = step
        info.update({k: step[k] for k in ("field", "next_step", "trigger", "retry_at", "source_id") if k in step})
        return
    # 同一批证据可准备一次、发布一次。时间戳、换人和重复工单不重置次数。
    key = digest([action, business_progress(ticket, snapshot)])
    if info.get("supplement_closed") and action in {"prepare", "publish"}:
        done = data.setdefault("closeout", [])
        if action in done or key in data["seen"]:
            # 拒绝重复准备不能顺带锁死尚未发布的结果或正式验收。
            if action not in done:
                done.append(action)
            info.update(business_allowed=False, reason="本轮该业务步骤已执行，只核已有结果并保留缺口。")
            return
        row, = snapshot["funds"]
        next_step = closeout_for_ticket(ticket, row)
        expected = {"prepare": "RUN_FUND_BUSINESS", "publish": "RETURN_BUSINESS_GAPS"}[action]
        if next_step != expected:
            info.update(business_allowed=False, next_step=next_step,
                        reason=CLOSED_REASON + "现有资料不支持当前步骤，按本轮核验状态收尾。")
            return
        done.append(action)
    if key in data["seen"]:
        _pause(info, "PAUSED_NO_PROGRESS", "同一批证据和业务结果未变化，停止重复计算。")
    else:
        data["seen"].append(key)


def checkpoint(gate, ticket, at, action, *, create=False, snapshot=None, stop_record=None):
    """写一份原子替换的小记录。与业务提交分离，不在事务中途打断写入。"""
    if not ticket.get("work_guard"):
        return {}
    from app.commands.fund_daily_prediction import run_lock

    path = _path(gate, ticket)
    with run_lock(path.with_suffix(".lock")):
        if create and not path.exists():
            data = {"key": _key(ticket), "identity": None, "dispatch": {}, "seen": []}
        else:
            try:
                data = _read(path, ticket)
                if datetime.fromisoformat(data["summary"]["checked_at"]) > at:
                    return _missing()
            except _BAD:
                return _missing()
        if ticket.get("identity"):
            data["identity"] = digest(ticket["identity"])
        info = _spend(data, ticket, at, action)
        if stop_record and stop_record.get("status") in PAUSES and not info["stop_new_work"]:
            step = stop_record.get("continuation") or {}
            _pause(info, stop_record["status"], step.get("reason") or "没有新的有效回执，停止重复核查。")
            info.update({k: step[k] for k in ("next_step", "trigger", "retry_at") if k in step})
        if snapshot is not None and not info["stop_new_work"]:
            _next(data, ticket, snapshot, at, action)
        save(path, data, replace=True, share_materials=False)
        return info


def previous_step(gate, ticket, previous):
    """合并本轮实际派工和结束提示的已尝试路径。保留原钩子计数、重核标志。"""
    if not ticket.get("work_guard"):
        return previous
    try:
        data = _read(_path(gate, ticket), ticket)
        sent = data["dispatch"]
        previous = {**previous, "closeout_steps": data.get("closeout", [])}
        if not sent:
            return previous
        last = previous.get("continuation") or {}
        if last.get("binding") != sent["binding"] or last.get("mode") != "enforce":
            last = {}
        merged = {**sent, **last, "mode": "enforce",
                  "tried": sorted(set(sent["tried"]) | set(last.get("tried", [])))}
        floors = dict(sent.get("retry_floors") or {})
        for route, when in (last.get("retry_floors") or {}).items():
            if route not in floors or datetime.fromisoformat(when) > datetime.fromisoformat(floors[route]):
                floors[route] = when
        merged["retry_floors"] = floors
        if sent.get("pending_attempt"):
            merged["pending_attempt"] = sent["pending_attempt"]
        return {**previous, "continuation": merged}
    except _BAD:
        return previous


def before_work(directory, at, action, snapshot=None):
    """只用于本轮新工作。原回执接收、核对、结束和状态查询保留。"""
    gate, ticket = _lookup(directory)
    if not ticket.get("work_guard"):
        return {}
    from app.services.fund_daily_budget import _check_binding
    from app.services.prediction_trial_v2 import storage_check

    if _check_binding(directory, at, ticket["fund_code"]) != ticket or not ticket.get("identity"):
        raise ValueError("DAILY_WORK_GUARD_NOT_BOUND")
    storage_check(at.replace(hour=0, minute=0, second=0, microsecond=0).isoformat())
    return checkpoint(gate, ticket, at, action, snapshot=snapshot)


def pause_response(info, record):
    """业务失败才可暂停。已通过、无持仓、在途写入和原时限结论不改写。"""
    if (record.get("continuation") or {}).get("decision") == "CONTINUE":
        # 被用量线挡下的建议没有实际发给模型，不能计为一次续办。
        record = {k: v for k, v in record.items() if k != "continuation"}
    reason = info["reason"] + " 本轮未通过，保留原目录和待办，不再自动续办。"
    return ({"continue": False, "stopReason": reason, "systemMessage": reason},
            {**record, "accepted": False, "status": info["status"]})
