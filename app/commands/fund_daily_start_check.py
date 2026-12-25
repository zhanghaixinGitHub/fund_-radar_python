"""只读校验原定时派发和当日票据。普通聊天不得代开正式批次。"""

import argparse
import json
import os
import sqlite3
from contextlib import closing
from datetime import date, datetime, timedelta
from pathlib import Path
from time import sleep

from app.core.service_version import verify_running_services
from app.services.direction_1d_protocol import digest
from app.services.fund_daily_budget import runtime_deadline
from app.services.fund_daily_commander import identity
from app.services.fund_daily_resource_tokens import ID
from app.services.fund_daily_run_audit import CODES, ZONE, _reader, plan
from app.services.fund_daily_scope import check_scheduled_runner, single_run_name
from app.services.fund_daily_stop_gate import single_scope_matches
from app.services.fund_exposure_common import PROJECT, now, read

JOINT_FROM = date(2026, 12, 24)


def _dispatch(code, thread, at):
    home = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")
    start = at.replace(hour=0, minute=0, second=0, microsecond=0)
    end = start + timedelta(days=1)
    with closing(_reader(home / "sqlite/codex.db")) as db:
        rows = db.execute(
            "SELECT r.automation_id,r.thread_id,r.created_at,r.source_cwd,r.status,a.status "
            "FROM automation_runs r LEFT JOIN automations a ON r.automation_id=a.id "
            "WHERE r.thread_id=? OR (r.automation_id=? AND r.created_at>=? AND r.created_at<?) LIMIT 2",
            (thread, code, int(start.timestamp() * 1000), int(end.timestamp() * 1000)),
        ).fetchall()
    if (len(rows) != 1 or rows[0][:2] != (code, thread) or type(rows[0][2]) is not int
            or not int(start.timestamp() * 1000) <= rows[0][2] <= int(at.timestamp() * 1000)
            or Path(rows[0][3]) != PROJECT.parent or rows[0][4] in ("ACCEPTED", "ARCHIVED", "CANCELLED", "FAILED")
            or (code == "008888" and rows[0][4] not in ("IN_PROGRESS", "RUNNING"))
            or rows[0][5] != "ACTIVE"):
        raise ValueError("DAILY_START_DISPATCH_MISMATCH")
    return rows[0][2]


def _scheduled_session(code):
    """008888 提前唤醒时仅等原派发。等待前关闭只读连接，到点重新核对，再读取票据。"""
    from app.services.fund_008888_schedule import require_research_day

    check_scheduled_runner(code)
    thread, at = os.getenv("CODEX_THREAD_ID", ""), now().astimezone(ZONE)
    if code not in CODES or not ID.fullmatch(thread):
        raise ValueError("DAILY_START_SESSION_OR_TIME")
    require_research_day(code, at.date())
    due = plan(at.date(), code)
    if at >= due:
        _dispatch(code, thread, at)
        return thread, at
    if code != "008888":
        raise ValueError("DAILY_START_SESSION_OR_TIME")

    created = _dispatch(code, thread, at)
    sleep((due - at).total_seconds())
    resumed = now().astimezone(ZONE)
    if resumed < due or resumed.date() != due.date() or os.getenv("CODEX_THREAD_ID") != thread:
        raise ValueError("DAILY_START_SESSION_OR_TIME")
    if _dispatch(code, thread, resumed) != created:
        raise ValueError("DAILY_START_DISPATCH_MISMATCH")
    return thread, resumed


def _prior(root, code, at):
    """启动前只读最近一次同账户清单。跳过未建清单的中断日，不复制原文或结论。"""
    from app.services.fund_daily_run_audit import calendar_status
    from app.services.fund_ready_index_precision import owner_id

    # 长假不占用最近八次应研究日的名额，仍给日历回看设置上限。
    checked = 0
    for offset in range(1, 25):
        date = at - timedelta(days=offset)
        if calendar_status(code, date.date()) not in {None, "TRADING_DAY"}:
            continue
        checked += 1
        path = root / single_run_name(date, code) / "commander-next.json"
        if not path.is_file():
            if checked == 8:
                break
            continue
        try:
            if path.resolve() != path or path.stat().st_size > 1024 * 1024:
                raise ValueError("PRIOR_FILE")
            previous = read(path)
            binding = previous["identity"]
            row, = previous["funds"]
            if (binding["day"] != date.date().isoformat() or binding["scope"] != [code]
                    or binding["owner_hash"] != digest(owner_id()) or row["fund_code"] != code
                    or not isinstance(row["remaining"], list) or datetime.fromisoformat(previous["checked_at"]) > at):
                raise ValueError("PRIOR_SCOPE")
            return {"day": binding["day"], "open_items": len(row["remaining"]), "historical_only": True}
        except (AttributeError, KeyError, TypeError, ValueError, FileNotFoundError):
            return {"status": "PRIOR_REVIEW", "historical_only": True}
    return None


def inspect_start(code):
    thread, at = _scheduled_session(code)
    root = PROJECT / ".local-runs"
    directory = root / single_run_name(at, code)
    gate = root / "daily-recovery/funds" / code
    ticket = read(gate / "armed.json") if (gate / "armed.json").is_file() else {}
    marker = read(gate / "active-session.json") if (gate / "active-session.json").is_file() else {}
    day = str(at.date())
    state_path = directory / "run.json"
    if directory.resolve() != directory or ticket.get("day", "") > day or marker.get("day", "") > day:
        raise ValueError("DAILY_START_DAY_OR_DIRECTORY")
    if ticket.get("day") == day:
        if (ticket.get("thread_id") != thread or ticket.get("fund_code") != code
                or ticket.get("run_dir") != str(directory) or ticket.get("enabled") is not True
                or ticket.get("pause_status") or ticket.get("accepted_at") or at >= runtime_deadline(ticket)
                or datetime.fromisoformat(ticket["armed_at"]) > at
                or any(marker.get(k) != ticket[k] for k in ("day", "thread_id", "fund_code", "armed_at", "enabled"))
                or (ticket.get("identity") and not state_path.is_file())):
            raise ValueError("DAILY_START_CLOSED_OR_CHANGED")
    elif state_path.is_file() or marker.get("day") == day:
        raise ValueError("DAILY_START_ORIGINAL_TICKET_MISSING")
    initialized = state_path.is_file()
    if initialized:
        state = read(state_path)
        if (not single_scope_matches(state, code) or state["checked_at"][:10] != day
                or at >= datetime.fromisoformat(state["window"]["deadline_at"])
                or (ticket.get("identity") and ticket["identity"] != identity(state))):
            raise ValueError("DAILY_START_ORIGINAL_STATE_MISMATCH")
    result = {"run_dir": str(directory), "initialize": not initialized, "day": day,
              "no_position": initialized and state["status"] == "NO_POSITIVE_POSITION"}
    if code == "008888":
        result["service_versions"] = verify_running_services()
    if code == "008888" and not initialized:
        result["prior"] = _prior(root, code, at)
        if at.date() >= JOINT_FROM:
            result["joint_review"] = True
    return result


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--fund-code", required=True, choices=sorted(CODES))
    try:
        result = inspect_start(parser.parse_args(argv).fund_code)
    except (KeyError, TypeError, AttributeError, ValueError, OSError, sqlite3.Error, OverflowError) as exc:
        code = str(exc) if str(exc).startswith("DAILY_START_") else "DAILY_START_UNVERIFIED"
        print(json.dumps({"error": code}))
        return 2
    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
