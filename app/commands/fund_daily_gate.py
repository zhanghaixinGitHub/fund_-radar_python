"""开启、查看每日总指挥的原生结束检查，或接受Codex Stop事件。"""

import argparse
import json
import os
import sys
from datetime import datetime
from pathlib import Path
from time import perf_counter
from uuid import uuid4

from app.services import fund_daily_guard as guard
from app.services.fund_daily_budget import (
    GATE_ROOT,
    assert_daily_budget,
    complete_round,
    round_progress,
    runtime_deadline,
)
from app.services.fund_daily_scope import check_scheduled_runner, single_run_name
from app.services.fund_exposure_common import PROJECT, now, read
from app.services.fund_materials_store import versioned_save

PROGRESS_PAUSES = guard.PAUSES
# 外层命令时限 60 秒。Python 计时不包含 PowerShell 启动，预留回写时间。
CALLBACK_RESERVE_AT = 50


def callback_health(root, ticket, at):
    """只读最后一次入口和同次决定。一个 turn 可连续触发多次，不能只比 turn_id。"""
    path = root / "last-hook-invocation.json"
    entry = read(path) if path.is_file() else {}
    if (not entry.get("applicable") or entry.get("session_id") != ticket["thread_id"]
            or not entry.get("received_at")
            or datetime.fromisoformat(entry["received_at"]) < datetime.fromisoformat(ticket["armed_at"])):
        return {"stage": "NO_MATCHING_ENTRY"}
    start = datetime.fromisoformat(entry["received_at"])
    age = (at - start).total_seconds()
    info = {"received_at": entry["received_at"], "turn_id": entry.get("turn_id")}
    path = root / "last-stop-check.json"
    check = read(path) if path.is_file() else {}
    token = entry.get("invocation_id")
    if not token:
        return {**info, "stage": "LEGACY_ENTRY", "matching_turn": (
            check.get("thread_id") == ticket["thread_id"] and check.get("turn_id") == entry.get("turn_id")
            and check.get("checked_at") == entry["received_at"])}
    wrapper = root / "last-hook-wrapper.json"
    if wrapper.is_file() and ticket.get("stop_protocol") == "R05_V1":
        try:
            outer = json.loads(wrapper.read_text("utf-8"))
            if outer.get("invocation_id") == token and outer.get("fund_code") == ticket["fund_code"]:
                info.update(wrapper=outer["stage"], wrapper_ms=outer["elapsed_ms"])
                if outer["stage"] != "RESPONSE_VALIDATED":
                    return {**info, "stage": outer["stage"]}
        except (KeyError, ValueError, AttributeError):
            info["wrapper"] = "INVALID"
    if (check.get("invocation_id") != token or check.get("thread_id") != ticket["thread_id"]
            or check.get("turn_id") != entry.get("turn_id")):
        return {**info, "stage": "CHECK_MISSING" if age >= 60 else "CHECK_PENDING"}
    info.update(check_status=check["status"], timing_ms=check.get("timing_ms"))
    path = root / "last-hook-response.json"
    response = read(path) if path.is_file() else {}
    if response.get("invocation_id") != token:
        return {**info, "stage": "RESPONSE_MISSING" if age >= 60 else "RESPONSE_PENDING"}
    # 仅说明 Python 已准备返回，不证明平台已收到或业务通过。
    stage = "RESPONSE_VALIDATED" if info.get("wrapper") == "RESPONSE_VALIDATED" else "RESPONSE_PREPARED"
    if ticket.get("stop_protocol") == "R05_V1" and age >= 60 and stage == "RESPONSE_PREPARED":
        stage = "WRAPPER_UNCONFIRMED"
    return {**info, "stage": stage, "elapsed_ms": response["elapsed_ms"],
            "report": response["report"]}


def _save_ticket(path, ticket):
    """只存结束分流所需身份和截止时间，主票缺失或损坏时仍能识别该会话。"""
    if not ticket.get("fund_code"):
        versioned_save(path, ticket)
        return
    deadline = runtime_deadline(ticket)
    window_end = ((ticket.get("identity") or {}).get("window") or {}).get("deadline_at")
    if window_end:
        deadline = min(deadline, datetime.fromisoformat(window_end))
    marker = {key: ticket[key] for key in ("fund_code", "thread_id", "day", "enabled", "armed_at")}
    marker["deadline_at"] = deadline.isoformat()
    session_path = path.with_name("active-session.json")
    # 先登记再开启，确认主票关闭后再停用分流标记；任一中途失败均不视作验收。
    if ticket["enabled"]:
        versioned_save(session_path, marker)
    versioned_save(path, ticket)
    if not ticket["enabled"]:
        versioned_save(session_path, marker)


def _light_decision(root, ticket, payload, at, previous, mode, block):
    from app.services.fund_daily_continuation import apply_plan, busy_lock
    from app.services.fund_daily_stop_receipt import deadline, evaluate_ready, missing_receipt
    from app.services.fund_daily_stop_wait import wait_for_signal

    code = ticket["fund_code"]
    path = root / "armed.json"
    waited = None
    durations = {"receipt": 0, "plan": 0, "wait": 0}
    for attempt in range(2):
        started = perf_counter()
        snapshot = {}
        lock = busy_lock(ticket) if at < deadline(ticket) else None
        control_path = Path(ticket["run_dir"]) / "commander.json"
        # 在途先看控制表。即使旧检查点过期也必须先核交接，不能让旧回执授予成功。
        control = read(control_path) if not lock and control_path.is_file() and at < deadline(ticket) else {}
        worker = control.get("assignments", {}).get(code) if control.get("identity") == ticket["identity"] else None
        if lock or worker:
            snapshot = {"identity": ticket["identity"], "next_action": "CONTINUE", "busy_lock": lock,
                        "funds": [{"fund_code": code, "action": "COLLECT_WORKER", "worker": worker}]}
            decision = block("原任务仍在执行或等待交回，未通过。请等待原锁或仅核对原派工交回，不能重派。")
            record = {"status": "BLOCKED_INCOMPLETE", "accepted": False}
        else:
            try:
                decision, record = evaluate_ready(root, payload, ticket, at, snapshot)
            except (FileNotFoundError, KeyError, TypeError, ValueError, AttributeError, IndexError) as error:
                decision, record = missing_receipt(error, ticket, previous, mode)
        durations["receipt"] += round((perf_counter() - started) * 1000)
        if record["status"] != "BLOCKED_INCOMPLETE":
            break
        started = perf_counter()
        try:
            decision, record = apply_plan(ticket, snapshot, previous, at, decision, record, mode)
        except (ValueError, TypeError, KeyError, AttributeError, FileNotFoundError, IndexError) as error:
            decision, record = missing_receipt(error, ticket, previous, mode)
            break
        durations["plan"] += round((perf_counter() - started) * 1000)
        step = record.get("continuation") or {}
        if mode == "enforce" and not step:
            decision, record = missing_receipt(ValueError("R05_UNCLASSIFIED"), ticket, previous, mode)
            break
        if mode != "enforce" or attempt or step.get("decision") != "WAIT":
            break
        started = perf_counter()
        waited = wait_for_signal(path, ticket, step, seconds=3, clock=now)
        durations["wait"] = round((perf_counter() - started) * 1000)
        if waited not in {"CHANGED", "RETRY_DUE", "EXPIRED"}:
            break
        at = now()
    if waited:
        record["wait_result"] = waited
    record["detail_ms"] = durations
    return decision, record, snapshot


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--action", choices=("arm", "status", "round-complete", "hook", "wait", "check"),
                        required=True)
    parser.add_argument("--thread-id")
    parser.add_argument("--fund-code")
    parser.add_argument("--run-dir", type=Path)
    parser.add_argument("--rerun-current-window", action="store_true")
    args = parser.parse_args()
    if not args.fund_code and not args.thread_id:
        parser.error("总任务必须指定原会话")
    if args.fund_code and args.rerun_current_window:
        parser.error("单基金原批次重跑使用 --run-dir 指定独立重跑目录，不使用跨窗口参数")
    if args.fund_code and args.run_dir:
        from app.services.fund_daily_budget import INDEPENDENT_RERUN_TICKET

        if not (args.run_dir / INDEPENDENT_RERUN_TICKET).is_file():
            parser.error("单基金指定重跑目录前，必须先由 fund_daily_prediction --rerun-from 初始化")
    if args.action in {"wait", "check"} and not args.fund_code:
        parser.error("等待和用量核对仅用于原单基金票据")
    if args.fund_code and args.action in {"arm", "round-complete", "wait", "check"}:
        check_scheduled_runner(args.fund_code)
        args.thread_id = os.environ.get("CODEX_THREAD_ID")
        if not args.thread_id:
            parser.error("请在该基金定时任务会话内执行")
    if args.rerun_current_window and (args.action != "arm" or args.run_dir):
        parser.error("当前窗口补跑只用于DailyArm，目录按真实窗口绑定")
    from app.services.fund_daily_stop_receipt import PROTOCOL
    from app.services.prediction_trial_v2 import storage_check

    at = now()
    name = single_run_name(at, args.fund_code) if args.fund_code else f"daily-prediction-{at:%Y%m%d}"
    gate_root = GATE_ROOT / "funds" / args.fund_code if args.fund_code else GATE_ROOT
    ticket_path = gate_root / "armed.json"
    ticket = read(ticket_path) if ticket_path.is_file() else {}
    if args.action == "check":
        if ticket.get("thread_id") != args.thread_id or not ticket.get("enabled") or not ticket.get("work_guard"):
            raise ValueError("R05_ORIGINAL_GUARDED_SESSION_REQUIRED")
        if not ticket.get("identity"):
            info = guard.current(gate_root, ticket, at=at)
            print(json.dumps({**info, "stop_new_work": True, "before_new_work": "STOP", "ticket": "NOT_BOUND",
                              "error": "DAILY_WORK_GUARD_NOT_BOUND"}, ensure_ascii=False))
            raise SystemExit(2)
        info = guard.before_work(Path(ticket["run_dir"]), at, "check")
        if not info:
            raise ValueError("R05_ORIGINAL_GUARDED_SESSION_REQUIRED")
        print(json.dumps(info, ensure_ascii=False))
        raise SystemExit(2 if info["stop_new_work"] else 0)
    if args.action == "wait":
        from app.services.fund_daily_continuation import segment_summary
        from app.services.fund_daily_stop_wait import wait_for_signal

        if ticket.get("thread_id") != args.thread_id or not ticket.get("enabled"):
            raise ValueError("R05_ORIGINAL_SESSION_REQUIRED")
        assert_daily_budget(Path(ticket["run_dir"]), at)
        previous = read(gate_root / "last-stop-check.json")
        mode = guard.mode(ticket)
        if not segment_summary(ticket, previous, mode) or previous["continuation"]["decision"] != "WAIT":
            raise ValueError("R05_NO_BOUND_WAIT")
        changed = wait_for_signal(ticket_path, ticket, previous["continuation"],
                                  seconds=3 if ticket.get("work_guard") else 7200)
        print(json.dumps({"wait": changed, "accepted": False}))
        return
    if args.action == "status":
        info = {**ticket, "round_progress": round_progress(ticket, at)} if ticket else {"enabled": False}
        if args.fund_code and ticket:
            from app.services.fund_daily_execution import enabled, report_path

            if ticket.get("work_guard"):
                info["guard"] = guard.current(gate_root, ticket, at=at)
            info["callback"] = callback_health(gate_root, ticket, at)
            if enabled(ticket):
                path = report_path(gate_root, ticket)
                if path.is_file():
                    saved = read(path)
                    info["execution"] = {"report": str(path.with_suffix(".md")), "warnings": saved["warnings"],
                                         "stop_status": saved["stop_status"]}
                    if (ticket.get("stop_protocol") == PROTOCOL
                            and info["execution"]["stop_status"] in {"ACCEPTED", "SKIPPED_NO_POSITIVE_POSITION"}
                            and info["callback"]["stage"] != "RESPONSE_VALIDATED"):
                        info["execution"]["stop_status"] = "UNCONFIRMED"
        print(json.dumps(info, ensure_ascii=False))
        return
    if args.action == "round-complete":
        from app.commands.fund_daily_prediction import run_lock
        from app.services.fund_daily_commander import Commander

        with run_lock():
            storage_check(at.replace(hour=0, minute=0, second=0, microsecond=0).isoformat())
            ticket = read(ticket_path)
            if ticket.get("thread_id") != args.thread_id or not ticket.get("enabled"):
                raise ValueError("DAILY_ROUND_TICKET_NOT_ACTIVE")
            directory = Path(ticket["run_dir"])
            assert_daily_budget(directory, now())
            state = read(directory / "run.json")
            commander = Commander(directory, state, at)
            if ticket.get("identity") != commander.binding:
                raise ValueError("DAILY_ROUND_ORIGINAL_IDENTITY_CHANGED")
            ticket, result = complete_round(ticket, commander, now())
            if result == "RECORDED":
                assert_daily_budget(directory, now())
                _save_ticket(ticket_path, ticket)
        print(json.dumps({"status": result, "round_progress": round_progress(ticket, at)}, ensure_ascii=False))
        return
    if args.action == "arm":
        storage_check(at.replace(hour=0, minute=0, second=0, microsecond=0).isoformat())
        if args.fund_code:
            from app.commands.fund_daily_prediction import run_lock

            with run_lock(gate_root / "arm.lock"):
                arm(args, at, name, ticket_path)
                current = read(ticket_path)
                if current.get("enabled") and current["thread_id"] == args.thread_id:
                    from app.services.fund_daily_execution import save_report

                    save_report(gate_root, current, now(), phase="BOUND" if current.get("identity") else "ARM")
        else:
            arm(args, at, name, ticket_path)
        return
    payload = json.load(sys.stdin)
    if args.fund_code:
        # 单基金钩子只为已绑定的会话留回执，避免普通会话刷新它的验收记录。
        args.thread_id = ticket.get("thread_id")
        if (not args.thread_id or not ticket.get("enabled") or ticket.get("fund_code") != args.fund_code
                or payload.get("session_id") != args.thread_id
                or payload.get("hook_event_name") != "Stop"):
            print("{}")
            return
    applicable = bool(payload.get("session_id") == args.thread_id and ticket.get("thread_id") == args.thread_id
                      and payload.get("hook_event_name") == "Stop" and ticket.get("enabled"))
    mode = guard.mode(ticket)
    mode = mode if mode in {"enforce", "off"} else "observe"
    fast = bool(applicable and args.fund_code and ticket.get("stop_protocol") == PROTOCOL and mode != "off")
    if fast:
        from app.commands.fund_daily_prediction import run_lock

        try:
            with run_lock(gate_root / "arm.lock"):
                if read(ticket_path) != ticket:
                    raise ValueError("R05_TICKET_CHANGED")
                return _hook(args, gate_root, ticket_path, ticket, payload, at, applicable, fast, mode)
        except (ValueError, OSError):
            print(json.dumps({"continue": False, "stopReason": "票据被占用或发生变化，保留原待办，未通过。"},
                             ensure_ascii=False))
            return
    _hook(args, gate_root, ticket_path, ticket, payload, at, applicable, fast, mode)


def _hook(args, gate_root, ticket_path, ticket, payload, at, applicable, fast, mode):
    from app.services.fund_daily_stop_gate import block, evaluate_stop
    from app.services.prediction_trial_v2 import storage_check

    try:
        started = perf_counter()
        invocation_id = os.environ.get("FUND_DAILY_CALLBACK_ID") or uuid4().hex
        storage_check(at.replace(hour=0, minute=0, second=0, microsecond=0).isoformat())
        storage_ms = round((perf_counter() - started) * 1000)
        # 先留下入口回执，区分未被调用与被调用后因身份/票据不匹配而跳过；不保存对话正文。
        versioned_save(gate_root / "last-hook-invocation.json", {
            "invocation_id": invocation_id,
            "received_at": at.isoformat(), "event_name": payload.get("hook_event_name"),
            "session_id": payload.get("session_id"), "turn_id": payload.get("turn_id"),
            "expected_thread_id": args.thread_id, "ticket_thread_id": ticket.get("thread_id"),
            "ticket_enabled": bool(ticket.get("enabled")), "applicable": applicable,
            "payload_keys": sorted(payload),
        })
        if not applicable:
            print("{}")
            return
        report_snapshot = {}
        evaluate_started = perf_counter()
        check_path = gate_root / "last-stop-check.json"
        busy = None
        if not fast and args.fund_code and ticket.get("identity") and mode == "enforce":
            from app.services.fund_daily_continuation import busy_lock
            from app.services.fund_daily_execution import enabled

            if (enabled(ticket) and ticket["day"] == at.date().isoformat()
                    and ticket["identity"].get("scope") == [args.fund_code]):
                busy = busy_lock(ticket)
        if fast and ticket.get("identity"):
            previous = read(check_path) if check_path.is_file() else {}
            previous = guard.previous_step(gate_root, ticket, previous)
            decision, record, report_snapshot = _light_decision(
                gate_root, ticket, payload, now(), previous, mode, block)
            busy = report_snapshot.get("busy_lock")
        elif fast:
            # 未绑定不能从已有目录猜测完成或跳过。
            decision, record = evaluate_stop(payload, ticket, at, state={}, snapshot={}, control={})
            if (Path(ticket["run_dir"]) / "run.json").is_file() and record["status"] == "BLOCKED_NOT_STARTED":
                decision = block("本轮已初始化但未绑定，请在原会话执行 DailyArm，禁止新建目录或重新计时。")
        elif busy:
            # 在途仅做轻量等待，不能读取正在改写的清单，更不能由此放行。
            report_snapshot = {"identity": ticket["identity"], "busy_lock": busy, "next_action": "CONTINUE",
                               "funds": [{"fund_code": args.fund_code, "action": "COLLECT_WORKER"}]}
            decision, record = block("原锁仍占用，未通过。"), {"status": "BLOCKED_INCOMPLETE", "accepted": False}
        else:
            decision, record = evaluate_stop(payload, ticket, at, report_snapshot=report_snapshot)
        checked = perf_counter()
        if args.fund_code and record["status"] == "BLOCKED_INCOMPLETE":
            from app.services.fund_daily_continuation import apply_plan
            from app.services.fund_daily_stop_gate import pause_for_time

            if not fast and mode in {"observe", "enforce"} and ticket.get("identity"):
                previous = read(check_path) if check_path.is_file() else {}
                try:
                    decision, record = apply_plan(ticket, report_snapshot, previous, now(), decision, record, mode)
                except (ValueError, TypeError, KeyError, AttributeError) as exc:
                    # 损坏或写到一半的回执不应让观察判断覆盖原验收结论。
                    record["continuation_error"] = type(exc).__name__
            # 重读原件或核对业务可能跨过截止时刻。此时不再发出下一条模型指令。
            after = now()
            end = ((ticket.get("identity") or {}).get("window") or {}).get("deadline_at")
            if end and datetime.fromisoformat(end) < runtime_deadline(ticket) and after >= datetime.fromisoformat(end):
                decision = {"continue": False, "stopReason": "核查期间原预测窗口到期，保留待办，本轮未通过。"}
                record = {"status": "PAUSED_WINDOW_EXPIRED", "accepted": False}
            elif after >= runtime_deadline(ticket):
                decision, record = pause_for_time(ticket, after)
            at = after
        if fast:
            from app.services.fund_daily_stop_receipt import deadline

            if ticket.get("work_guard") and at < deadline(ticket) and ticket["day"] == at.date().isoformat():
                info = guard.checkpoint(gate_root, ticket, now(), "stop", stop_record=record)
                record["guard"] = info
                if (not record.get("accepted") and not record.get("skipped")
                        and record["status"] != "WAITING_IN_FLIGHT" and not busy):
                    if info["stop_new_work"] and info["status"] != record["status"]:
                        decision, record = guard.pause_response(info, record)
                    elif (info.get("supplement_closed") and record["status"] == "BLOCKED_NOT_STARTED"
                          and not (Path(ticket["run_dir"]) / "run.json").is_file()):
                        decision, record = guard.pause_response({
                            "status": "PAUSED_NO_PROGRESS", "reason": guard.CLOSED_REASON
                        }, record)
                    elif record["status"] in {"BLOCKED_NOT_STARTED", "BLOCKED_IDENTITY_CHANGED"}:
                        previous = read(check_path) if check_path.is_file() else {}
                        record["guard_start"] = ticket["armed_at"]
                        if (previous.get("thread_id") == ticket["thread_id"]
                                and previous.get("guard_start") == ticket["armed_at"]
                                and previous.get("status") == record["status"]):
                            decision, record = guard.pause_response({
                                "status": "PAUSED_NO_PROGRESS", "reason": "重复核对仍未完成本轮初始化或身份绑定。"
                            }, record)

            after = now()
            # 核查或读取用量期间跨过补件截止时，丢弃尚未发出的旧取件建议，重算收尾步骤。
            step = record.get("continuation") or {}
            if (record["status"] == "BLOCKED_INCOMPLETE" and step.get("decision") == "CONTINUE"
                    and step.get("action") in guard.CLOSEOUT_ACTIONS and not step.get("supplement_closed")
                    and after < deadline(ticket) and guard.supplement_status(ticket, after).get("supplement_closed")):
                from app.services.fund_daily_continuation import apply_plan

                record.pop("continuation")
                decision, record = apply_plan(ticket, report_snapshot, previous, after, decision, record, mode)
                record["guard"].update(guard.supplement_status(ticket, after))
            if after >= deadline(ticket) or after.date() != at.date():
                from app.services.fund_daily_stop_gate import pause_for_time

                if after >= runtime_deadline(ticket) == deadline(ticket):
                    decision, record = pause_for_time(ticket, after)
                else:
                    decision, record = evaluate_stop(payload, ticket, after, snapshot={}, state={}, control={})
                at = after
            if record.get("accepted") or record.get("skipped"):
                if not payload.get("turn_id") or read(ticket_path) != ticket:
                    decision = block("结束事件或原票据无法核实，未通过。")
                    record = {"status": "BLOCKED_IDENTITY_CHANGED", "accepted": False}
        if args.fund_code:
            if (ticket.get("identity") and "continuation" not in record and check_path.is_file()
                    and (record.get("accepted") or record.get("skipped") or record["status"].startswith("PAUSED_"))):
                from app.services.fund_daily_continuation import segment_summary

                try:
                    summary = segment_summary(ticket, read(check_path), mode)
                    if summary:
                        record["previous_segment"] = summary
                except (ValueError, TypeError, KeyError, AttributeError) as exc:
                    record["segment_error"] = type(exc).__name__
            if (((mode == "enforce" or fast) and perf_counter() - started >= CALLBACK_RESERVE_AT)
                    or (fast and _wrapper_expired())) and not record["status"].startswith("PAUSED_"):
                reason = "结束核查过慢，未登记通过。请核对原回执与剩余期限。"
                decision = {"continue": False, "stopReason": reason} if fast else block(reason)
                record = {"status": "BLOCKED_SLOW_CHECK", "accepted": False}
            record["timing_ms"] = {"entry": round((evaluate_started - started) * 1000),
                                   "storage": storage_ms, **record.pop("detail_ms", {}),
                                   "evaluate": round((checked - evaluate_started) * 1000),
                                   "continuation": round((perf_counter() - checked) * 1000)}
        record.update(checked_at=at.isoformat(), turn_id=payload.get("turn_id"), thread_id=args.thread_id,
                      invocation_id=invocation_id)
        writing = perf_counter()
        versioned_save(check_path, record)
        if record.get("accepted"):
            _save_ticket(ticket_path, {**ticket, "enabled": False, "accepted_at": at.isoformat()})
        elif record.get("skipped"):
            _save_ticket(ticket_path, {**ticket, "enabled": False, "skipped_at": at.isoformat()})
        elif record["status"] in PROGRESS_PAUSES | {
                "PAUSED_TIME_LIMIT", "PAUSED_WINDOW_EXPIRED", "PAUSED_DATE_CHANGED"}:
            _save_ticket(ticket_path, {**ticket, "enabled": False, "paused_at": at.isoformat(),
                                       "pause_status": record["status"]})
        if args.fund_code:
            # 先保存原验收决定并读回真实关闭状态。报告失败不能把已拒绝的任务放行，也不能重开已关闭的票据。
            from app.services.fund_daily_execution import save_report

            reporting = perf_counter()
            report = "DEFERRED_BUSY" if busy else "DEFERRED_SLOW"
            if not busy and (not (fast or mode == "enforce") or perf_counter() - started < CALLBACK_RESERVE_AT):
                try:
                    if fast:
                        from app.services.fund_daily_execution import finalize_report

                        report = finalize_report(gate_root, read(ticket_path), at, record)
                    else:
                        saved = save_report(gate_root, read(ticket_path), at, phase="STOP",
                                            snapshot=report_snapshot, record=record)
                        report = "SAVED" if saved else "SKIPPED"
                except OSError:
                    reason = "结束回执已记录，质量报告读写异常。停止写入，按原票据核对结果。"
                    print(json.dumps({"continue": False, "stopReason": reason}, ensure_ascii=False))
                    return
                except Exception as exc:
                    report = "ERROR"
                    print(f"本轮执行报告未更新，请核对原结束回执（{type(exc).__name__}）。", file=sys.stderr)
            versioned_save(gate_root / "last-hook-response.json", {
                "invocation_id": invocation_id, "elapsed_ms": round((perf_counter() - started) * 1000),
                "report": report, "write_ms": round((reporting - writing) * 1000),
                "report_ms": round((perf_counter() - reporting) * 1000),
                "status": record["status"],
            })
    except OSError:
        decision = ({"continue": False, "stopReason": "存储检查或读写失败，停止写入；每日任务仍未验收完成。"}
                    if applicable else {})
    except Exception as error:
        decision = {}
        if applicable:
            cutoff = runtime_deadline(ticket)
            end = ((ticket.get("identity") or {}).get("window") or {}).get("deadline_at")
            if end:
                cutoff = min(cutoff, datetime.fromisoformat(end))
            decision = ({"continue": False, "stopReason": "已到本轮截止时间，结束检查异常，仍未验收。"}
                        if now() >= cutoff else
                        {"continue": False, "stopReason": "本轮检查异常，未通过。停止自动续办，保留原待办。"}
                        if ticket.get("work_guard") else
                        block(f"结束检查未能完成（{type(error).__name__}），不能登记任务完成。"
                              "先修复检查入口，再恢复原队列；不要关闭或修改钩子来绕过验收。"))
    print(json.dumps(decision, ensure_ascii=False))


def _wrapper_expired():
    until = os.environ.get("FUND_DAILY_CALLBACK_UNTIL")
    return bool(until and datetime.now().timestamp() * 1000 >= int(until))


def arm(args, at, name, ticket_path):
    from app.services.fund_008888_schedule import require_research_day
    from app.services.fund_daily_stop_gate import allow_current_window_rerun, armed_ticket

    root = (PROJECT / ".local-runs").resolve()
    ticket = read(ticket_path) if ticket_path.is_file() else {}
    same_day = ticket.get("day") == at.date().isoformat()
    if args.fund_code and not same_day:
        from app.services.prediction_daily_guidance import FUND_SCHEDULE_START, scheduled_information_cutoff

        if not getattr(args, "run_dir", None):
            require_research_day(args.fund_code, at.date())
        marker_path = ticket_path.with_name("active-session.json")
        if marker_path.is_file() and read(marker_path).get("day") == at.date().isoformat():
            raise ValueError("STOP_GATE_ORIGINAL_TICKET_MISSING：本轮已经开启，请核查原票据，不能重新计时")
        if at.date() >= FUND_SCHEDULE_START:
            midnight = at.replace(hour=0, minute=0, second=0, microsecond=0)
            scheduled = scheduled_information_cutoff({"window_open_at": midnight.isoformat()}, args.fund_code)
            if at < scheduled:
                raise ValueError(f"DAILY_BEFORE_SCHEDULE：请等到北京时间 {scheduled:%H:%M} "
                                 f"再开启 {args.fund_code}，尚未开始计时。")
    if args.rerun_current_window:
        from app.services.fund_daily_runtime import LocalDailyBackend

        backend = LocalDailyBackend(root / name)
        try:
            clock, owner, scope, window = backend.context()
        finally:
            backend.close()
        directory = root / (name + "-target-" + window["target_nav_date"].replace("-", ""))
        state = read(directory / "run.json")
        at = datetime.fromisoformat(clock)
        if (not scope or state["scope"] != scope or state["owner_user_id"] != owner
                or state["window"] != window or at >= datetime.fromisoformat(window["deadline_at"])):
            raise ValueError("STOP_GATE_RERUN_LIVE_SCOPE_OR_WINDOW_CHANGED")
    else:
        active = ticket.get("run_dir") if same_day and ticket.get("current_window_rerun") else None
        directory = Path(args.run_dir or active or root / name).resolve()
        state = read(directory / "run.json") if (directory / "run.json").is_file() else {}
    if directory.parent != root:
        raise ValueError("STOP_GATE_RUN_DIRECTORY_OUTSIDE_WORKSPACE")
    rerun = args.rerun_current_window or bool(same_day and ticket.get("current_window_rerun"))
    current = armed_ticket(directory, state, args.thread_id, at, rerun=rerun, fund_code=args.fund_code)
    if args.fund_code:
        from app.services.fund_daily_execution import enabled
        from app.services.fund_daily_stop_receipt import PROTOCOL

        if enabled(current):
            current["stop_protocol"] = PROTOCOL
    if args.fund_code and args.run_dir:
        from app.services.fund_daily_stop_gate import allow_independent_rerun

        if not ticket or ticket.get("pause_status") not in {"PAUSED_TIME_LIMIT", "PAUSED_ROUND_LIMIT"}:
            raise ValueError("DAILY_RERUN_REQUIRES_PAUSED_ORIGINAL")
        current = allow_independent_rerun(ticket, current, at)
        _save_ticket(ticket_path, current)
        print(json.dumps(current, ensure_ascii=False))
        return
    if args.rerun_current_window and ticket.get("run_dir") != str(directory):
        allow_current_window_rerun(ticket, current, at)
        current["current_window_rerun"] = True
        current["previous_run_dir"] = ticket["run_dir"]
        _save_ticket(ticket_path, current)
        print(json.dumps(current, ensure_ascii=False))
        return
    if ticket and ticket.get("day") == current["day"]:
        if any(ticket.get(key) != current.get(key) for key in ("thread_id", "run_dir")):
            raise ValueError("STOP_GATE_ORIGINAL_TICKET_CHANGED")
        # 同日重入不清空原绑定；首次初始化前的空绑定可在初始化后补记。
        if ticket.get("identity") and ticket["identity"] != current["identity"]:
            raise ValueError("STOP_GATE_ORIGINAL_IDENTITY_CHANGED")
        # 旧的时间或轮数暂停可在适用时限及预测窗口内续办，保留原开始时间和轮数。
        current = {**current, **ticket, "identity": ticket.get("identity") or current["identity"],
                   "mode": current["mode"]}
        current.pop("limits", None)
        deadline = (state.get("window") or {}).get("deadline_at")
        if (not ticket.get("work_guard")
                and ticket.get("pause_status") in PROGRESS_PAUSES | {"PAUSED_TIME_LIMIT", "PAUSED_ROUND_LIMIT"}
                and not ticket.get("accepted_at") and at < runtime_deadline(current)
                and (not deadline or at < datetime.fromisoformat(deadline))):
            current["enabled"] = True
            current["previous_pause"] = {"status": current.pop("pause_status"),
                                         "at": current.pop("paused_at", None)}
    else:
        guard.configure(current)
    info = {}
    if current.get("work_guard"):
        info = (guard.checkpoint(ticket_path.parent, current, at, "arm", create=not same_day)
                if current.get("enabled") else guard.current(ticket_path.parent, current))
    _save_ticket(ticket_path, current)
    print(json.dumps({**current, **({"guard": info} if info else {})}, ensure_ascii=False))


if __name__ == "__main__":
    main()
