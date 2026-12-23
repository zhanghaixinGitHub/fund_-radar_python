"""按北京时间核查派发及首次执行。默认只读，可在恢复前留存指定基金的暂停凭据，绝不补跑。"""

import argparse
import json
import os
from contextlib import closing
from datetime import date, datetime, time, timedelta
from pathlib import Path

from app.services.direction_1d_protocol import ZONE
from app.services.fund_daily_budget import GATE_ROOT
from app.services.fund_daily_run_audit import (
    CODES,
    _reader,
    audit_runs,
    calendar_status,
    plan,
    save_pause,
    schedule_matches,
)
from app.services.fund_exposure_common import now
from app.services.prediction_daily_guidance import FUND_SCHEDULE_START


def record_pauses(root, home, code, at, day=None):
    """只为观察时已过、当前暂停覆盖且没有派发的计划时刻留存证据。"""
    from app.services.prediction_trial_v2 import storage_check

    at = at.astimezone(ZONE)
    first = day or max(FUND_SCHEDULE_START, at.date() - timedelta(days=30))
    last = day or at.date()
    if code not in CODES or first < FUND_SCHEDULE_START or last > at.date():
        raise ValueError("DAILY_PAUSE_SCOPE")
    with closing(_reader(home / "sqlite/codex.db")) as db:
        db.execute("BEGIN")
        task = db.execute("SELECT created_at,updated_at,rrule FROM automations WHERE id=? AND status='PAUSED'",
                          (code,)).fetchone()
        if not task:
            raise ValueError("DAILY_TASK_NOT_PAUSED")
        created, changed, rule = task
        since = datetime.fromtimestamp(changed / 1000, ZONE)
        days = []
        for delta in range((last - first).days + 1):
            due = plan(first + timedelta(days=delta), code)
            if not since <= due <= at:
                continue
            calendar = calendar_status(code, due.date())
            if calendar == "NON_TRADING_DAY":
                continue
            if calendar not in {None, "TRADING_DAY"}:
                raise ValueError(calendar)
            if not schedule_matches(code, due, rule):
                raise ValueError("DAILY_PAUSE_SCHEDULE")
            start = datetime.combine(due.date(), time.min, ZONE)
            stop = min(start + timedelta(days=1), at + timedelta(milliseconds=1))
            if not db.execute("SELECT 1 FROM automation_runs WHERE automation_id=? AND created_at>=? AND created_at<?",
                              (code, int(start.timestamp() * 1000), int(stop.timestamp() * 1000))).fetchone():
                days.append(due)
    if days:
        storage_check((at - timedelta(minutes=15)).isoformat())
    return [str(save_pause(root, home, code, created, changed, due, at)) for due in days]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--day", type=date.fromisoformat, help="北京时间日期，默认今天")
    parser.add_argument("--save-paused", choices=sorted(CODES),
                        help="只留存该任务的暂停日期，未指定日期时最多查近 31 天")
    args = parser.parse_args()
    at = now()
    day = args.day or at.date()
    if day > at.date():
        parser.error("只能查询当日或过去的日期")
    if args.save_paused:
        home = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")
        records = record_pauses(GATE_ROOT, home, args.save_paused, at, args.day)
        print(json.dumps({"fund_code": args.save_paused, "records": records}, ensure_ascii=False))
        return
    result = audit_runs(at, start_day=day, end_day=day, inspect_all=True, gate_base=GATE_ROOT / "funds")
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
