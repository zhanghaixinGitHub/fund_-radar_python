"""仅为已核实的 008888 原派发追加启动停止摘要，不写入业务票据或改变验收。"""

import argparse
import os
import sqlite3
import stat
import subprocess
from datetime import datetime
from pathlib import Path

from app.commands.fund_daily_start_check import _dispatch
from app.services.fund_daily_guard import PAUSES
from app.services.fund_daily_resource_tokens import ID
from app.services.fund_daily_run_audit import ZONE
from app.services.fund_exposure_common import PROJECT, now
from app.services.prediction_trial_v2 import storage_check

CODE = "008888"
LIMIT = 256 * 1024
# 不接收自由文本。无回执、存储异常、派发未核实等情况一律不补写。
REASONS = {
    "start_check": {"DAILY_START_SESSION_OR_TIME", "DAILY_START_ORIGINAL_TICKET_MISSING",
                    "DAILY_START_ORIGINAL_STATE_MISMATCH", "DAILY_START_CLOSED_OR_CHANGED"},
    "arm": PAUSES | {"SUPPLEMENT_CLOSED", "NO_POSITIVE_POSITION", "DAILY_START_TICKET_MISMATCH",
                     "DAILY_START_STATE_CHANGED", "DAILY_START_CLOCK_CHANGED", "DAILY_START_NOT_BOUND"},
    "prediction": PAUSES | {"DAILY_START_INITIALIZATION_FAILED"},
    "commander": {"DAILY_START_STATUS_MISMATCH"},
    "focus": PAUSES | {"DAILY_START_FOCUS_MISMATCH", "FOCUS_OUTPUT_LIMIT"},
}


def record(stage, reason):
    """调用者仍持有工作区单基金启动互斥锁。记忆只按当日唯一派发追加一次。"""
    if reason not in REASONS.get(stage, ()):
        return "UNCONFIRMED"
    home = Path(os.environ["CODEX_HOME"])
    thread = os.environ["CODEX_THREAD_ID"]
    path = home / "automations" / CODE / "memory.md"
    if (not ID.fullmatch(thread) or Path.cwd() != PROJECT or not home.is_absolute()
            or home.drive.upper() != "D:" or path.resolve() != path or not path.parent.is_dir()):
        return "UNCONFIRMED"
    at = now().astimezone(ZONE)
    stamp = _dispatch(CODE, thread, at)
    storage_check(at.replace(hour=0, minute=0, second=0, microsecond=0).isoformat())
    checked = now().astimezone(ZONE)
    if checked.date() != at.date() or checked < at or _dispatch(CODE, thread, checked) != stamp:
        return "UNCONFIRMED"
    dispatched = datetime.fromtimestamp(stamp / 1000, ZONE).isoformat(timespec="milliseconds")
    key = f" | {CODE} | daily-start STOP（原派发 {dispatched}）"
    line = f"{checked:%Y-%m-%d %H:%M:%S} +08:00{key} {stage} / {reason}。启动已停止，结束钩子待核。"
    with path.open("a+b") as handle:
        info = os.fstat(handle.fileno())
        if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > LIMIT
                or path.resolve(strict=True) != path or not os.path.samestat(info, path.stat())):
            return "UNCONFIRMED"
        handle.seek(0)
        existing = handle.read(LIMIT + 1)
        if len(existing) != info.st_size:
            return "UNCONFIRMED"
        if key in existing.decode("utf-8-sig"):
            return "ALREADY_RECORDED"
        data = (("" if not existing or existing.endswith(b"\n") else "\n") + line + "\n").encode()
        if len(existing) + len(data) > LIMIT:
            return "UNCONFIRMED"
        handle.write(data)
        handle.flush()
        os.fsync(handle.fileno())
        handle.seek(info.st_size)
        return "RECORDED" if handle.read(len(data) + 1) == data else "UNCONFIRMED"


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--stage", required=True)
    parser.add_argument("--reason", required=True)
    args = parser.parse_args(argv)
    try:
        result = record(args.stage, args.reason)
    except (KeyError, ValueError, TypeError, OSError, sqlite3.Error, OverflowError, subprocess.SubprocessError):
        result = "UNCONFIRMED"
    print(result)


if __name__ == "__main__":
    main()
