"""Codex 启动钩子。只读原派发身份，在 008888 第一次模型请求前核对北京时间交易日。"""

import json
import os
import re
import sqlite3
import sys
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from time import sleep

PROJECT = Path(__file__).resolve().parents[2]
ROOT = PROJECT.parent
GATE = PROJECT / ".local-runs/daily-recovery/funds/008888/calendar"
ZONE = timezone(timedelta(hours=8))
CODE = "008888"
OTHER = object()


def _created(home, session):
    path = home / "sqlite/codex.db"
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=0.4)) as db:
        db.execute("PRAGMA query_only=ON")
        db.execute("PRAGMA temp_store=MEMORY")
        rows = db.execute(
            "SELECT automation_id,source_cwd,created_at FROM automation_runs WHERE thread_id=? LIMIT 2",
            (session,),
        ).fetchall()
    if not rows:
        return None
    if len(rows) != 1 or rows[0][0] != CODE or not rows[0][1] or Path(rows[0][1]) != ROOT:
        return OTHER
    return rows[0][2]


def _starting_automation(event, home):
    # 部分客户端会先创建会话再绑定派发记录。普通会话只检查第一行来源。
    raw = event.get("transcript_path")
    if not raw:
        return False
    try:
        path = Path(raw).resolve()
        if not path.is_relative_to((home / "sessions").resolve()) or not path.name.endswith(
                "-" + event["session_id"] + ".jsonl"):
            return False
        with path.open("rb") as stream:
            row = json.loads(stream.readline(65536))
        meta = row["payload"]
        if (row["type"] == "session_meta" and meta.get("thread_source") == "automation"
                and meta.get("id") == event["session_id"]):
            return path
    except (OSError, KeyError, ValueError, TypeError, AttributeError):
        return False


def _scheduled_header(path):
    """派发库暂时不可读时，只有本会话首轮定时触发和系统派发头同时匹配才能拦截。"""
    if not path:
        return False
    try:
        scheduled = False
        with path.open("rb") as stream:
            for _ in range(24):
                if stream.tell() >= 384 * 1024:
                    return False
                raw = stream.readline(65536)
                if not raw.endswith(b"\n"):
                    return False
                row = json.loads(raw)
                body = row["payload"]
                if row["type"] == "event_msg" and body.get("type") == "task_started":
                    if scheduled or body.get("turn_attribution", {}).get("turn_trigger") != "automation_cron_scheduled":
                        return False
                    scheduled = True
                if row["type"] != "response_item":
                    continue
                if body.get("role") == "assistant" or body.get("type") in {"function_call", "reasoning"}:
                    return False
                if body.get("type") == "function_call_output":
                    header = body["output"].splitlines()[:2]
                    return (scheduled and len(header) == 2 and header[0].startswith("Automation: ")
                            and header[1] == "Automation ID: " + CODE)
    except (OSError, KeyError, ValueError, TypeError, AttributeError):
        return False
    return False


def _receipt(gate, session, at, status, version):
    from app.services.direction_1d_protocol import digest
    from app.services.fund_exposure_common import read, save

    path = gate / (str(at.date()) + ".json")
    if path.resolve() != path:
        raise ValueError("CALENDAR_RECEIPT_PATH")
    record = dict(fund_code=CODE, day=str(at.date()), status=status, calendar_hash=version,
                  decision="ALLOW" if status == "TRADING_DAY" else "BLOCK",
                  checked_at=at.isoformat(), session_hash=digest(session))
    # 一个计划日只保留首次判断，不能把另一次派发覆盖为正常跳过。
    if not path.is_file():
        save(path, record, share_materials=False)
    if read(path) != record:
        raise ValueError("CALENDAR_RECEIPT_CONFLICT")


def _block(reason):
    return {"continue": False, "stopReason": "008888 " + reason}


def decide(event, *, home, at=None, gate=GATE):
    session = event.get("session_id")
    if (event.get("hook_event_name") != "SessionStart" or event.get("source") != "startup"
            or not isinstance(session, str) or not re.fullmatch(r"[a-zA-Z0-9-]{8,80}", session)
            or not event.get("cwd") or Path(event["cwd"]).resolve() != ROOT):
        return None
    # 正式派发首条内容由桌面端作为工具结果注入。不得通过普通聊天中的基金代码识别任务。
    transcript = None
    for attempt in range(5):
        try:
            created = _created(home, session)
        except (sqlite3.Error, OSError):
            created = None
        if created is OTHER:
            return None
        if created is not None:
            break
        transcript = transcript or _starting_automation(event, home)
        if not transcript or attempt == 4:
            if _scheduled_header(transcript):
                return _block("原派发登记待核，未启动研究")
            return None
        sleep(0.15)
    try:
        from app.services.fund_008888_schedule import EFFECTIVE, research_day

        at = (at or datetime.now(ZONE)).astimezone(ZONE)
        if at.date() < EFFECTIVE:
            return None
        if (type(created) is not int or datetime.fromtimestamp(created / 1000, ZONE).date() != at.date()
                or created > int(at.timestamp() * 1000)):
            return _block("派发日期不符，未启动研究")
        status, version = research_day(at.date())
    except Exception:
        return _block("交易日历不可核实，未启动研究")
    reason = {"NON_TRADING_DAY": "当日休市",
              "PREDICTION_WINDOW_UNAVAILABLE": "当日为交易日，正式预测日期待核"}.get(status, "交易日历待核")
    try:
        _receipt(gate, session, at, status, version)
    except Exception:
        reason += "，拦截记录待核"
    if status == "TRADING_DAY":
        return None
    return _block(reason + "，未启动研究")


def main():
    # 直接用工程解释器隔离运行，不加载 shell 配置或继承外部 PYTHONPATH。
    sys.path.insert(0, str(PROJECT))
    home = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")
    try:
        event = json.loads(sys.stdin.buffer.read(65537))
        answer = decide(event, home=home)
    except (ValueError, OSError, AttributeError, TypeError):
        return
    if answer:
        print(json.dumps(answer, ensure_ascii=True))


if __name__ == "__main__":
    main()
