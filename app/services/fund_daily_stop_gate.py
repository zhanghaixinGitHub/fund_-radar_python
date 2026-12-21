"""原生Stop结束检查：只有原轮真实验收成功，才允许总指挥正常收尾。"""

from datetime import datetime
from pathlib import Path

from app.services.fund_daily_budget import round_progress, runtime_deadline
from app.services.fund_daily_commander import Commander, identity
from app.services.fund_daily_scope import SINGLE_HOLDING, single_run_name
from app.services.fund_exposure_common import read


def armed_ticket(directory, state, thread_id, at, *, rerun=False, fund_code=None):
    from app.services.fund_daily_budget import INDEPENDENT_RERUN_TICKET

    independent = directory / INDEPENDENT_RERUN_TICKET
    if independent.is_file():
        marker = read(independent)
        if (not fund_code or marker.get("mode") != "AUTHORIZED_INDEPENDENT_RERUN"
                or marker.get("fund_code") != fund_code
                or Path(marker.get("run_dir", "")).resolve() != directory.resolve()):
            raise ValueError("DAILY_RERUN_BUDGET_BINDING_INVALID")
        name = directory.name
    else:
        name = single_run_name(at, fund_code) if fund_code else f"daily-prediction-{at:%Y%m%d}"
        if rerun and state:
            name += "-target-" + state["window"]["target_nav_date"].replace("-", "")
    if directory.name != name or (rerun and not state):
        raise ValueError("STOP_GATE_WRONG_DAY_DIRECTORY")
    if state and state.get("checked_at", "")[:10] != at.date().isoformat():
        raise ValueError("STOP_GATE_RUN_NOT_CURRENT_DAY")
    if fund_code and state and not single_scope_matches(state, fund_code):
        raise ValueError("STOP_GATE_SINGLE_HOLDING_SCOPE_MISMATCH")
    return {**({"fund_code": fund_code} if fund_code else {}),
            "enabled": True, "thread_id": thread_id, "day": at.date().isoformat(),
            "run_dir": str(directory), "armed_at": at.isoformat(), "mode": "HOLDING_RESULTS_REQUIRED",
            "completed_rounds": 0, "round_started_at": at.isoformat(),
            "identity": identity(state) if state else None}


def single_scope_matches(state, fund_code):
    selection = state.get("scope_selection") or {}
    return (selection.get("policy") == SINGLE_HOLDING and selection.get("fund_code") == fund_code
            and (state.get("scope") == [fund_code] or
                 (state.get("scope") == [] and state.get("status") == "NO_POSITIVE_POSITION")))


def allow_current_window_rerun(previous, current, at):
    """允许旧窗口已关闭后绑定另一期，原运行和历史票据始终保留。"""
    old_identity, new_identity = previous.get("identity") or {}, current.get("identity") or {}
    old_window, new_window = old_identity.get("window") or {}, new_identity.get("window") or {}
    old_end = old_window.get("deadline_at")
    if (previous.get("thread_id") != current["thread_id"] or previous.get("day") != current["day"]
            or not old_end or at < datetime.fromisoformat(old_end)
            or old_identity.get("owner_hash") != new_identity.get("owner_hash")
            or old_window.get("target_nav_date") == new_window.get("target_nav_date")):
        raise ValueError("STOP_GATE_RERUN_REQUIRES_EXPIRED_ORIGINAL")


def allow_independent_rerun(previous, current, at):
    from app.services.fund_daily_budget import INDEPENDENT_RERUN_TICKET

    directory = Path(current["run_dir"])
    marker = read(directory / INDEPENDENT_RERUN_TICKET)
    source = Path(marker["source_run_dir"])
    original = read(source / "run.json")
    old_identity = previous.get("identity") or {}
    new_identity = current.get("identity") or {}
    source_identity = identity(original)
    old_window = old_identity.get("window") or {}
    new_window = new_identity.get("window") or {}
    if (previous.get("thread_id") != current["thread_id"] or previous.get("day") != current["day"]
            or previous.get("fund_code") != current.get("fund_code")
            or marker.get("thread_id", current["thread_id"]) != current["thread_id"]
            or (previous.get("source_run_dir") or previous.get("run_dir")) != marker["source_run_dir"]
            or old_identity.get("owner_hash") != source_identity["owner_hash"]
            or old_identity.get("scope") != source_identity["scope"]
            or old_window != source_identity["window"]
            or new_identity.get("owner_hash") != source_identity["owner_hash"]
            or new_identity.get("scope") != source_identity["scope"]
            or new_window != source_identity["window"]
            or new_identity.get("job_id") == old_identity.get("job_id")
            or at >= datetime.fromisoformat(new_window["deadline_at"])):
        raise ValueError("DAILY_RERUN_ORIGINAL_IDENTITY_CHANGED")
    # 独立重跑从初始化时的原始标记计时，后续绑定不得延长时限。
    marker_start = datetime.fromisoformat(marker["armed_at"])
    if (marker_start.tzinfo is None or marker_start > at or marker_start.date() != at.date()
            or at >= runtime_deadline(marker)
            or marker.get("window_deadline_at") != new_window["deadline_at"]):
        raise ValueError("DAILY_RERUN_BUDGET_BINDING_INVALID")
    return {**current, "armed_at": marker["armed_at"], "round_started_at": marker["armed_at"],
            "independent_rerun": True, "source_run_dir": marker["source_run_dir"],
            "previous_run_dir": previous["run_dir"]}


def block(reason):
    return {"decision": "block", "reason": reason}


def pause_for_time(ticket, at):
    budget = round_progress(ticket, at)
    reason = (f"本轮已达到 {budget['max_runtime_minutes']} 分钟上限。"
              "停止续办，本轮仍未验收完成，已保存的结果和原待办继续保留。")
    return {"continue": False, "stopReason": reason, "systemMessage": reason}, {
        "status": "PAUSED_TIME_LIMIT", "accepted": False, "budget": budget}


def evaluate_stop(payload, ticket, at, *, snapshot=None, state=None, control=None, report_snapshot=None):
    """只判断原总指挥，不接管普通聊天、子窗口或用户主动中断。"""
    if (payload.get("hook_event_name") != "Stop" or not ticket.get("enabled")
            or payload.get("session_id") != ticket.get("thread_id")):
        return {}, {"status": "NOT_APPLICABLE"}
    directory = Path(ticket["run_dir"])
    fund_code = ticket.get("fund_code")
    if ticket.get("day") != at.date().isoformat():
        # 日期、市场窗口属于业务边界；错过后暂停，绝不把当时未发布的预测记成成功。
        return {"continue": False, "stopReason": "原每日任务已跨日，保留未验收状态，请按原窗口报告未完成。"}, {
            "status": "PAUSED_DATE_CHANGED", "accepted": False}
    cutoff = runtime_deadline(ticket)
    original_end = ((ticket.get("identity") or {}).get("window") or {}).get("deadline_at")
    if original_end and datetime.fromisoformat(original_end) < cutoff and at >= datetime.fromisoformat(original_end):
        return {"continue": False, "stopReason": "已超过原预测窗口，任务未验收；保留原待办并报告错过窗口。"}, {
            "status": "PAUSED_WINDOW_EXPIRED", "accepted": False}
    timed_out = at >= cutoff
    if ticket.get("stop_protocol") == "R05_V1" and timed_out:
        # 与轻量回调的实际截止规则一致，不能经旧兼容路径凭早先 finish 把超时改成通过。
        return pause_for_time(ticket, at)
    state_path = directory / "run.json"
    if state is None:
        state = read(state_path) if state_path.is_file() else {}
    if not state:
        if timed_out:
            return pause_for_time(ticket, at)
        if fund_code:
            return block(f"本轮 {fund_code} 尚未初始化。载入 dev-env.ps1 后执行 "
                         f"fund_daily_prediction --initialize-only --single-fund {fund_code}，"
                         f"再按 {directory} 的待办续办。"), {
                             "status": "BLOCKED_NOT_STARTED", "accepted": False}
        return block("本轮总指挥尚未完成初始化，不能收尾。先在原工作区载入dev-env.ps1，"
                     "使用fund_daily_prediction --initialize-only读取本人的真实持仓并生成今天完整清单，"
                     "随后按总指挥持久队列实际逐基金执行、复核、打回和续办。"), {
                         "status": "BLOCKED_NOT_STARTED", "accepted": False}
    if (state.get("checked_at", "")[:10] != ticket["day"]
            or fund_code and not single_scope_matches(state, fund_code)
            or ticket.get("identity") and ticket["identity"] != identity(state)):
        if timed_out:
            return pause_for_time(ticket, at)
        return block("原运行的账号、完整持仓、日期或估值窗口与启动记录不符。核实并恢复原轮次，"
                     "不能缩小名单或换日期来通过结束检查。"), {
                         "status": "BLOCKED_IDENTITY_CHANGED", "accepted": False}
    if fund_code and state["status"] == "NO_POSITIVE_POSITION":
        return {}, {"status": "SKIPPED_NO_POSITIVE_POSITION", "accepted": False, "skipped": True,
                    "identity": identity(state)}
    deadline_at = state["window"].get("deadline_at")
    window_end = datetime.fromisoformat(deadline_at) if deadline_at else None
    if window_end and at >= window_end and window_end < cutoff:
        return {"continue": False, "stopReason": "已超过原预测窗口，任务未验收；保留原待办并报告错过窗口。"}, {
            "status": "PAUSED_WINDOW_EXPIRED", "accepted": False}
    if window_end:
        cutoff = min(cutoff, window_end)
    if control is None:
        path = directory / "commander.json"
        control = read(path) if path.is_file() else {}
    finished = control.get("status") == "SUCCEEDED" and control.get("identity") == identity(state)
    checked_at = at
    if timed_out:
        # 回调可能晚到，使用正式收尾回执的时间检查是否在上限内已经完成。
        finish = next((event["at"] for event in reversed(control.get("events", []))
                       if event.get("action") == "FINISH" and event.get("at")), None)
        if not finished or not finish or datetime.fromisoformat(finish) >= cutoff:
            return pause_for_time(ticket, at)
        checked_at = datetime.fromisoformat(finish)
    if snapshot is None:
        snapshot = Commander(directory, state, checked_at).snapshot()
    if report_snapshot is not None:
        report_snapshot.update(snapshot)
    # 不用回答文本、只审阅或外部等待代替完整业务；必须实时检查成功且finish已正式通过。
    from app.services.fund_daily_quality_readback import quality_passed

    quality = snapshot.get("daily_quality") or {}
    verified = quality_passed(state, quality)
    accepted = bool(snapshot.get("status") == "SUCCEEDED" and snapshot.get("can_finish")
                    and snapshot.get("live_verified") and finished and verified)
    if accepted:
        return {}, {"status": "ACCEPTED", "accepted": True, "identity": identity(state),
                    **({"daily_quality": quality} if quality else {})}
    if timed_out:
        return pause_for_time(ticket, at)
    counts = snapshot.get("counts", {})
    original_storage = snapshot.get("original_storage") or {}
    if original_storage.get("status") == "INCOMPLETE":
        storage_counts = original_storage["counts"]
        reason = (f"补件原件存储验收未通过，原目录：{directory}。问题数：{storage_counts}。"
                  "用 fund_daily_originals --action audit --run-dir <原目录> 查看文件和原因。"
                  "保留现场文件和原待办，核对共用回执及独立副本后再验收。"
                  f"本轮时长上限截止于北京时间 {cutoff:%H:%M:%S}。")
        return block(reason), {"status": "BLOCKED_INCOMPLETE", "accepted": False, "counts": counts,
                               "next_action": "REVIEW_ORIGINAL_STORAGE", "original_storage_counts": storage_counts}
    first = [{"code": row["fund_code"], "action": row["action"],
              "rating_missing": not row.get("rating_delivered"),
              "missing_horizons": row.get("missing_horizons"),
              "advice_missing": not row.get("advice_delivered")}
             for row in snapshot.get("funds", []) if row.get("action") != "COMPLETE"][:5]
    reason = (
        f"总指挥结束验收未通过，原任务仍未完成。原目录：{directory}。"
        f"下一步：{snapshot.get('next_action')}；基金状态：{counts}；首批续办：{first}。"
        "请实际执行fund_daily_commander --run-dir <原目录> --action status --details，"
        "按原队列逐项补件、读证据、复核、退回并再次验收；窗口结束不等于验收通过。"
        "逐只先用已核实资料生成可交付的评分、四周期方向和具体买卖建议，并正式保存读回。"
        "评分一时不齐时，按已核资料、当期预测和本人持仓照样保存建议，写清缺项和改判条件。"
        "依据不足以判断现有份额时，先给暂缓加仓和具体核对建议，原评分及资料缺口仍留待办。"
        "对缺结果的基金优先补影响结论的资料；已保存的暂不判断仍需继续审阅。"
        "全部条件满足后执行--action verify，再按结果续办，最后--action finish。"
        "不得只解释缺项或写一份未完成总结后再次结束，不得套用暂不判断或旧评分充数。"
        f"本轮时长上限截止于北京时间 {cutoff:%H:%M:%S}；到点保留缺口并停止续办。"
    )
    announcement_check = snapshot.get("announcement_check")
    if announcement_check and not all(announcement_check.values()):
        reason = ("公告验收未通过。核对本日公告页快照和正式建议的当期重仓公司依据，再验收。" + reason)
    if snapshot.get("advice_body_verified") is False:
        fields = "当时建议、理由、改判条件、持仓重叠、前十大公司"
        if fund_code not in {"008888", "002112"}:
            fields += "和操作限制"
        reason = f"建议正文验收未通过。核对正式保存的{fields}。" + reason
    if not verified:
        issues = quality.get("issues") or ["尚无本轮有效的专项验收记录"]
        reason = f"专项验收未通过。请按原清单补查并重新 verify。待处理项为 {issues}。" + reason
    # stop_hook_active=true仍按真实结果检查，不能把第二次想结束当成自动豁免。
    return block(reason), {"status": "BLOCKED_INCOMPLETE", "accepted": False, "counts": counts,
                           "next_action": snapshot.get("next_action"), "first": first,
                           **({"daily_quality": quality} if quality else {})}
