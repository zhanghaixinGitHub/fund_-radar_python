"""复用已登录用户的账户巡检尾段，按北京时间保存有限次资源观测。"""

import os
from datetime import datetime, timedelta
from pathlib import Path

from app.services import simulation_recovery as recovery
from app.services.direction_1d_protocol import ZONE
from app.services.fund_exposure_common import PROJECT, now, read, save

GATE = PROJECT / ".local-runs/daily-recovery"
MAX_ATTEMPTS = 3


def _slot(gate, at):
    minute = at.hour * 60 + at.minute
    # 避开正式开启和跨午夜，错过首点只记实际时刻，不回填。
    if 20 <= minute < 35 or minute >= 23 * 60 + 55:
        return None
    if minute >= 23 * 60 + 40:
        return "EVENING"
    if minute >= 160:
        return "AFTER_WINDOW"
    if minute >= 35:
        path = gate / "funds/008888/reports" / str(at.date()) / "execution-quality.json"
        if path.is_file() and not path.is_symlink() and path.stat().st_size <= 1024 * 1024:
            report = read(path)
            if (report.get("day") == str(at.date()) and report.get("fund_code") == "008888"
                    and report.get("phase") == "STOP" and report.get("stop_checked_at")
                    and datetime.fromisoformat(report["stop_checked_at"]) + timedelta(minutes=2) <= at):
                return "AFTER_STOP"
    return "FIRST"


def _collect(gate, at):
    from app.commands.fund_daily_resources import collect
    from app.services.fund_daily_resource_database import sample

    home = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")
    _, data = collect(PROJECT, gate, home, at, database_probe=sample)
    return data


def _observe(gate, at, previous, slot):
    same = previous.get("day") == str(at.date()) and previous.get("slot") == slot
    attempts = previous["attempts"] if same else 0
    if same and (previous["status"] == "RECORDED" or attempts >= MAX_ATTEMPTS
                 or at - datetime.fromisoformat(previous["at"]) < timedelta(minutes=5)):
        return None
    status = dict(day=str(at.date()), at=at.isoformat(), slot=slot, attempts=attempts + 1)
    try:
        data = _collect(gate, at)
        # 分片和用量游标可续读。永久性缺项照实列示，不能让无进展轮询占满预算。
        pending = any(issue.endswith(("/ENTRY_LIMIT", "/FILE_LIMIT", "/INCOMPLETE_READ"))
                      for issue in data["issues"])
        return dict(status, status="PARTIAL" if pending else "RECORDED", samples=data["sample_count"],
                    issue_count=len(data["issues"]))
    except (OSError, recovery.StorageStop):
        raise
    except Exception as error:
        # 只记录类别，避免原始异常、路径、账户信息进入巡检状态。
        return dict(status, status="FAILED", error=type(error).__name__)


def after_recovery():
    """仅由原登录巡检调用。先完成账户检查，采样不持有账户锁、业务锁或 Stop 钩子。"""
    logon = os.environ.get("FUND_RECOVERY_LOGON", "")
    if not logon.isdecimal() or int(logon) <= 0 or os.environ.get("FUND_DAILY_RESOURCE_AUTO") == "0":
        return
    manual = GATE.parent / "workspace-runtime/recovery-manual-stop.txt"
    if manual.is_file() and abs(int(manual.read_text(encoding="utf-8-sig").strip()) - int(logon)) <= 10:
        return
    at = now().astimezone(ZONE)
    if not GATE.is_dir() or not (slot := _slot(GATE, at)):
        return
    path = GATE / "resource-watch.json"
    previous = read(path) if path.is_file() else {}
    if current := _observe(GATE, at, previous, slot):
        recovery.check_storage()
        save(path, current, replace=True, share_materials=False)
