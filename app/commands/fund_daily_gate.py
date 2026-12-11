"""开启、查看每日总指挥的原生结束检查，或接受Codex Stop事件。"""

import argparse
import json
import os
import sys
from datetime import datetime
from pathlib import Path

from app.services.fund_daily_budget import GATE_ROOT, complete_round, round_progress, runtime_deadline
from app.services.fund_daily_scope import single_run_name
from app.services.fund_exposure_common import PROJECT, now, read
from app.services.fund_materials_store import versioned_save


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--action", choices=("arm", "status", "round-complete", "hook"), required=True)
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
    if args.fund_code and args.action in {"arm", "round-complete"}:
        args.thread_id = os.environ.get("CODEX_THREAD_ID")
        if not args.thread_id:
            parser.error("请在该基金定时任务会话内执行")
    if args.rerun_current_window and (args.action != "arm" or args.run_dir):
        parser.error("当前窗口补跑只用于DailyArm，目录按真实窗口绑定")
    from app.services.fund_daily_stop_gate import block, evaluate_stop
    from app.services.prediction_trial_v2 import storage_check

    at = now()
    name = single_run_name(at, args.fund_code) if args.fund_code else f"daily-prediction-{at:%Y%m%d}"
    gate_root = GATE_ROOT / "funds" / args.fund_code if args.fund_code else GATE_ROOT
    ticket_path = gate_root / "armed.json"
    ticket = read(ticket_path) if ticket_path.is_file() else {}
    if args.action == "status":
        print(json.dumps({**ticket, "round_progress": round_progress(ticket, at)} if ticket else {"enabled": False},
                         ensure_ascii=False))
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
            state = read(directory / "run.json")
            commander = Commander(directory, state, at)
            if ticket.get("identity") != commander.binding:
                raise ValueError("DAILY_ROUND_ORIGINAL_IDENTITY_CHANGED")
            ticket, result = complete_round(ticket, commander, now())
            if result == "RECORDED":
                versioned_save(ticket_path, ticket)
        print(json.dumps({"status": result, "round_progress": round_progress(ticket, at)}, ensure_ascii=False))
        return
    if args.action == "arm":
        storage_check(at.replace(hour=0, minute=0, second=0, microsecond=0).isoformat())
        if args.fund_code:
            from app.commands.fund_daily_prediction import run_lock

            with run_lock(gate_root / "arm.lock"):
                arm(args, at, name, ticket_path)
        else:
            arm(args, at, name, ticket_path)
        return
    payload = json.load(sys.stdin)
    if args.fund_code:
        # 单基金钩子只为已绑定的会话留回执，避免普通会话刷新它的验收记录。
        args.thread_id = ticket.get("thread_id")
        if (not args.thread_id or not ticket.get("enabled") or payload.get("session_id") != args.thread_id
                or payload.get("hook_event_name") != "Stop"):
            print("{}")
            return
    applicable = bool(payload.get("session_id") == args.thread_id and ticket.get("thread_id") == args.thread_id
                      and payload.get("hook_event_name") == "Stop" and ticket.get("enabled"))
    try:
        storage_check(at.replace(hour=0, minute=0, second=0, microsecond=0).isoformat())
        # 先留下入口回执，区分未被调用与被调用后因身份/票据不匹配而跳过；不保存对话正文。
        versioned_save(gate_root / "last-hook-invocation.json", {
            "received_at": at.isoformat(), "event_name": payload.get("hook_event_name"),
            "session_id": payload.get("session_id"), "turn_id": payload.get("turn_id"),
            "expected_thread_id": args.thread_id, "ticket_thread_id": ticket.get("thread_id"),
            "ticket_enabled": bool(ticket.get("enabled")), "applicable": applicable,
            "payload_keys": sorted(payload),
        })
        if not applicable:
            print("{}")
            return
        decision, record = evaluate_stop(payload, ticket, at)
        record.update(checked_at=at.isoformat(), turn_id=payload.get("turn_id"), thread_id=args.thread_id)
        versioned_save(gate_root / "last-stop-check.json", record)
        if record.get("accepted"):
            versioned_save(ticket_path, {**ticket, "enabled": False, "accepted_at": at.isoformat()})
        elif record.get("skipped"):
            versioned_save(ticket_path, {**ticket, "enabled": False, "skipped_at": at.isoformat()})
        elif record["status"] in {"PAUSED_TIME_LIMIT", "PAUSED_WINDOW_EXPIRED", "PAUSED_DATE_CHANGED"}:
            versioned_save(ticket_path, {**ticket, "enabled": False, "paused_at": at.isoformat(),
                                        "pause_status": record["status"]})
    except OSError:
        decision = ({"continue": False, "stopReason": "存储检查或读写失败，停止写入；每日任务仍未验收完成。"}
                    if applicable else {})
    except Exception as error:
        decision = (block(f"结束检查未能完成（{type(error).__name__}），不能登记任务完成。"
                          "先修复检查入口，再恢复原总指挥队列；不要关闭或修改hook来绕过验收。")
                    if applicable else {})
    print(json.dumps(decision, ensure_ascii=False))


def arm(args, at, name, ticket_path):
    from app.services.fund_daily_stop_gate import allow_current_window_rerun, armed_ticket

    root = (PROJECT / ".local-runs").resolve()
    ticket = read(ticket_path) if ticket_path.is_file() else {}
    same_day = ticket.get("day") == at.date().isoformat()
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
    if args.fund_code and args.run_dir:
        from app.services.fund_daily_stop_gate import allow_independent_rerun

        if not ticket or ticket.get("pause_status") not in {"PAUSED_TIME_LIMIT", "PAUSED_ROUND_LIMIT"}:
            raise ValueError("DAILY_RERUN_REQUIRES_PAUSED_ORIGINAL")
        current = allow_independent_rerun(ticket, current, at)
        versioned_save(ticket_path, current)
        print(json.dumps(current, ensure_ascii=False))
        return
    if args.rerun_current_window and ticket.get("run_dir") != str(directory):
        allow_current_window_rerun(ticket, current, at)
        current["current_window_rerun"] = True
        current["previous_run_dir"] = ticket["run_dir"]
        versioned_save(ticket_path, current)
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
        if (ticket.get("pause_status") in {"PAUSED_TIME_LIMIT", "PAUSED_ROUND_LIMIT"}
                and not ticket.get("accepted_at") and at < runtime_deadline(current)
                and (not deadline or at < datetime.fromisoformat(deadline))):
            current["enabled"] = True
            current["previous_pause"] = {"status": current.pop("pause_status"),
                                         "at": current.pop("paused_at", None)}
    versioned_save(ticket_path, current)
    print(json.dumps(current, ensure_ascii=False))


if __name__ == "__main__":
    main()
