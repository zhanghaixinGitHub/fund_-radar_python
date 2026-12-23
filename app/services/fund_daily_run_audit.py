"""只读核对应用派发、实际执行轮次和基金计时。缺日志时绝不从设置推断实际模型。"""

import json
import os
import re
import shutil
import sqlite3
import subprocess
from contextlib import closing
from datetime import datetime, time, timedelta
from itertools import pairwise
from pathlib import Path

from app.services.direction_1d_protocol import ZONE, digest
from app.services.fund_008888_schedule import PENDING
from app.services.fund_daily_quality import CODES
from app.services.fund_daily_scope import single_run_name
from app.services.prediction_daily_guidance import FUND_SCHEDULE_START, scheduled_information_time

TARGET = ("gpt-6.3-astra", "xhigh")
GRACE = timedelta(minutes=15)
MAX_TRACE_BYTES = 32 * 1024 * 1024


def plan(day, code):
    return datetime.combine(day, scheduled_information_time(day, code), ZONE)


def calendar_status(code, day):
    """只对 008888 的新计划生效，旧批次仍是每天派发。"""
    if code == "008888":
        from app.services import fund_008888_schedule as schedule

        if day >= schedule.EFFECTIVE:
            return schedule.day_status(day)
    return None


def schedule_matches(code, due, rule, *, current_config=False):
    """核当前调度配置。周内是否休市另按基金日历核实。"""
    from app.services.fund_008888_schedule import EFFECTIVE

    target = {"FREQ=DAILY", f"BYHOUR={due.hour}", f"BYMINUTE={due.minute}"}
    if not isinstance(rule, str):
        return False
    # 前一天已执行的批次仍按旧规核实。当晚切换后的当前配置也可接受下一天起的周频。
    transition = current_config and due.date() == EFFECTIVE - timedelta(days=1)
    if code != "008888" or (due.date() < EFFECTIVE and not transition):
        return set(rule.split(";")) == target
    if transition and set(rule.split(";")) == target:
        return True
    fields = {}
    for part in rule.removeprefix("RRULE:").split(";"):
        name, sep, value = part.partition("=")
        if not sep or name in fields or not value:
            return False
        fields[name] = value
    days = fields.pop("BYDAY", "").split(",")
    return (sorted(days) == ["FR", "MO", "TH", "TU", "WE"]
            and fields.pop("INTERVAL", "1") == "1" and fields.pop("BYSECOND", "0") == "0"
            and fields.pop("WKST", "MO") in {"MO", "TU", "WE", "TH", "FR", "SA", "SU"}
            and fields == {"FREQ": "WEEKLY", "BYHOUR": str(due.hour), "BYMINUTE": str(due.minute)})


def _reader(path):
    db = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=0.75)
    db.execute("PRAGMA query_only=ON")
    db.execute("PRAGMA temp_store=MEMORY")
    return db


def _session_path(home, raw, thread_id):
    """Windows 调度库可能保存扩展长度盘符路径。转换后再解链接，并核同一文件。"""
    original = path = Path(raw)
    if os.name == "nt" and re.match(r"^\\\\\?\\[A-Za-z]:\\", str(path)):
        path = Path(str(path)[4:])
    if not path.is_absolute():
        return None
    path = path.resolve()
    if path.name.endswith(f"-{thread_id}.jsonl") and any(
            path.is_relative_to((home / folder).resolve()) for folder in ("sessions", "archived_sessions")):
        return path if original == path or path.samefile(original) else None
    return None


def _thread_trace(home, thread_id, at, *, block_check=False):
    """仅解析轮次元数据，不保存会话正文。限制路径、总读取量和单行长度。"""
    if not re.fullmatch(r"[a-zA-Z0-9-]{8,80}", thread_id):
        return {}
    stores = [p for p in home.glob("state_*.sqlite") if p.stem[6:].isdigit()]
    for path in sorted(stores, key=lambda p: int(p.stem[6:]), reverse=True)[:2]:
        with closing(_reader(path)) as db:
            found = db.execute("SELECT rollout_path FROM threads WHERE id=?", (thread_id,)).fetchone()
        if found:
            break
    else:
        return {}
    path = _session_path(home, found[0], thread_id)
    if path is None:
        return {}
    started, turn, models, partial, aborted = None, None, [], False, False
    identified, completed, activity, failed = False, None, False, False
    with path.open("rb") as stream:
        # 一次定时派发对应首个主轮次。其后人工继续的轮次不回填原轮模型。
        while stream.tell() < MAX_TRACE_BYTES:
            line = stream.readline(256 * 1024)
            if not line:
                break
            head = line[:180]
            watch = block_check or any(key in head for key in (b'"session_meta"', b'"turn_context"', b'"task_started"',
                                                b'"task_complete"', b'"turn_aborted"'))
            if not line.endswith(b"\n"):
                partial |= watch
                while line and not line.endswith(b"\n") and stream.tell() < MAX_TRACE_BYTES:
                    line = stream.readline(256 * 1024)
                continue
            if not watch:
                continue
            try:
                obj = json.loads(line)
                stamp = datetime.fromisoformat(obj["timestamp"])
                if stamp.tzinfo is None:
                    partial |= block_check
                    continue
                if stamp > at:
                    continue
                body = obj["payload"]
                if obj["type"] == "session_meta":
                    if body.get("id") != thread_id:
                        return {}
                    identified = True
                if block_check:
                    if obj["type"] == "event_msg":
                        # 实测拦截也写入 turn_context 和 thread_settings_applied，只说明选用了哪套配置。
                        # 请求失败可能没有 token_count，仍会有已提交的消息或 task_complete.error。
                        failed |= body.get("type") in {"error", "stream_error"} or body.get("error") is not None
                        partial |= body.get("type") in {"item_completed", "user_message"}
                        activity |= (body.get("type") == "token_count" and body.get("info") is not None
                                     or body.get("type") in {"agent_message", "agent_reasoning"}
                                     or bool(body.get("last_agent_message")))
                    elif obj["type"] == "response_item":
                        activity |= body.get("role") == "assistant" or body.get("type") in {
                            "reasoning", "function_call", "custom_tool_call", "web_search_call"}
                    elif obj["type"] == "turn_context" and (not turn or body.get("turn_id") != turn):
                        partial = True
                if obj["type"] == "event_msg":
                    if body.get("type") == "task_started":
                        if turn and turn != body.get("turn_id"):
                            break
                        turn, started = body.get("turn_id"), stamp.astimezone(ZONE)
                    elif turn and body.get("type") in {"task_complete", "turn_aborted"} and body.get("turn_id") == turn:
                        aborted = body.get("type") == "turn_aborted"
                        completed = stamp
                        if block_check:
                            # 结束事件之后也可能补写用量，到下一轮开始为止一并核对。
                            continue
                        break
                if obj["type"] == "turn_context" and turn and body.get("turn_id") == turn:
                    model = body.get("model")
                    effort = body.get("effort")
                    if not model or not isinstance(model, str):
                        partial = True
                        continue
                    if not models or (models[-1]["model"], models[-1]["effort"]) != (model, effort):
                        models.append({"at": stamp.astimezone(ZONE).isoformat(), "model": model, "effort": effort})
            except (ValueError, KeyError, TypeError, AttributeError):
                partial = True
        partial |= stream.tell() >= MAX_TRACE_BYTES
    if block_check:
        return dict(identified=identified, started=started, completed=completed, partial=partial,
                    activity=activity, failed=failed or aborted)
    return {"task_started_at": started.isoformat() if started else None, "models": models, "partial": partial,
            "turn_aborted": aborted}


def _trace_result(home, thread_id, at, due):
    try:
        trace = _thread_trace(home, thread_id, at)
    except (sqlite3.Error, OSError, TypeError, ValueError):
        trace = {}
    items = trace.get("models", [])
    mismatch = any(m["model"] != TARGET[0] or m["effort"] and m["effort"] != TARGET[1] for m in items)
    unknown = not items or trace.get("partial") or any(not m["effort"] for m in items)
    first = trace.get("task_started_at")
    return {**trace, "model_check": "DIFFERENT" if mismatch else "UNKNOWN" if unknown else "MATCH",
            "model_changed": len(items) > 1,
            "start_delay_seconds": int((datetime.fromisoformat(first) - due).total_seconds()) if first else None}


def _trace_warnings(cur):
    flags = []
    if cur.get("turn_aborted"):
        flags.append("TURN_ABORTED")
    if cur["model_check"] != "MATCH":
        flags.append("MODEL_" + cur["model_check"])
    if cur["model_changed"]:
        flags.append("MODEL_CHANGED")
    if cur["start_delay_seconds"] is None:
        flags.append("START_UNKNOWN")
    elif cur["start_delay_seconds"] >= GRACE.total_seconds():
        flags.append("START_DELAY")
    return flags


def windows_power_intervals(at):
    """只取最近七天系统启动和关机事件的时间、类型与记录号，不读取消息或机器身份。"""
    if at.tzinfo is None:
        raise ValueError("DAILY_AUDIT_TIMEZONE_REQUIRED")
    since = at - timedelta(days=7)
    command = (
        "$ErrorActionPreference='Stop';"
        f"$from=[datetimeoffset]::Parse('{since.isoformat()}').LocalDateTime;"
        f"$to=[datetimeoffset]::Parse('{at.isoformat()}').LocalDateTime;"
        "$provider='Microsoft-Windows-Kernel-General';"
        "try {$events=@(Get-WinEvent -FilterHashtable @{LogName='System';ProviderName=$provider;"
        "Id=12,13;StartTime=$from;EndTime=$to} -MaxEvents 128 -ErrorAction Stop)}"
        "catch {if ($_.FullyQualifiedErrorId -like 'NoMatchingEventsFound*') {$events=@()} else {throw}};"
        "$result=@(foreach($e in $events){"
        "if($e.ProviderName -ne $provider -or $e.LogName -ne 'System'){throw 'POWER_SOURCE'};"
        "$key=if($e.Id -eq 13){'StopTime'}else{'StartTime'};"
        "$body=([xml]$e.ToXml()).Event.EventData.Data | Where-Object {$_.Name -eq $key};"
        "if(!$body){throw 'POWER_TIME'};"
        "@{id=$e.Id;record=$e.RecordId;stamp=$body.InnerText}});"
        "ConvertTo-Json -InputObject $result -Compress"
    )
    process = subprocess.run(
        [shutil.which("pwsh.exe") or "powershell.exe", "-NoProfile", "-NonInteractive", "-Command", command],
        capture_output=True, text=True, check=True, timeout=4, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    # Get-WinEvent 倒序。只匹配相邻的 13/12，不能用单条重启或缺少派发推算关机。
    events = list(reversed(json.loads(process.stdout)))
    return [{"shutdown_at": stop["stamp"], "boot_at": boot["stamp"],
             "shutdown_record_id": stop["record"], "boot_record_id": boot["record"]}
            for stop, boot in pairwise(events) if stop["id"] == 13 and boot["id"] == 12]


def _local_receipt(path, limit=262144):
    with path.open("rb") as stream:
        raw = stream.read(limit + 1)
    if len(raw) > limit:
        raise ValueError("DAILY_AUDIT_RECEIPT_TOO_LARGE")
    record = json.loads(raw)
    if set(record) != {"hash", "payload"} or record["hash"] != digest(record["payload"]):
        raise ValueError("DAILY_AUDIT_RECEIPT_INVALID")
    return record["payload"]


def _pause_path(root, code, due):
    return root / "schedule-pauses" / code / f"{due.date()}.json"


def _paused_then(root, home, code, created, due, at, warnings):
    """仅采信同一任务、同一计划时刻的已存暂停凭据。当前状态改变不影响已核实的过去。"""
    if root is None or type(created) is not int or due > at:
        return False
    path = _pause_path(root, code, due)
    try:
        if path.is_symlink():
            raise ValueError("PAUSE_LINK")
        proof = _local_receipt(path)
        checked = datetime.fromisoformat(proof["checked_at"])
        changed = proof["paused_since_ms"]
        if (proof["task"] != digest([str(home.resolve()), code, created]) or proof["fund_code"] != code
                or proof["planned_at"] != due.isoformat() or proof["status"] != "PAUSED"
                or type(proof["dispatch_count"]) is not int or proof["dispatch_count"] != 0
                or type(changed) is not int or not 10**12 <= created <= changed <= int(due.timestamp() * 1000)
                or not due <= checked <= at):
            raise ValueError("PAUSE_SCOPE")
        return True
    except FileNotFoundError:
        return False
    except (OSError, AttributeError, TypeError, ValueError, KeyError):
        warnings.append(f"{due.date()}/{code}/PAUSE_EVIDENCE_INVALID")
        return False


def save_pause(root, home, code, created, changed, due, checked):
    """保存切换前已核对的单次暂停。账本、任务库及现有回执均不改写。"""
    from app.services.fund_exposure_common import save

    if (code not in CODES or due != plan(due.date(), code) or due > checked
            or not 10**12 <= created <= changed <= int(due.timestamp() * 1000)):
        raise ValueError("DAILY_PAUSE_NOT_CONFIRMED")
    proof = dict(fund_code=code, task=digest([str(home.resolve()), code, created]), paused_since_ms=changed,
                 planned_at=due.isoformat(), checked_at=checked.isoformat(), status="PAUSED", dispatch_count=0)
    path = _pause_path(root, code, due)
    if not path.exists():
        save(path, proof, share_materials=False)
    if not _paused_then(root, home, code, created, due, checked, []):
        raise ValueError("DAILY_PAUSE_READBACK")
    return path


def _offline_periods(at, periods, runs):
    result = []
    previous = 0
    for period in periods:
        stop, boot = (datetime.fromisoformat(period[key]) for key in ("shutdown_at", "boot_at"))
        first, last = period["shutdown_record_id"], period["boot_record_id"]
        if (type(first) is not int or type(last) is not int or not previous < first < last
                or stop.tzinfo is None or boot.tzinfo is None or not stop < boot <= at
                or (result and stop < result[-1][1])
                or any(stop <= stamp < boot for rows in runs.values() for _, stamp, _ in rows)):
            raise ValueError("DAILY_AUDIT_POWER_CONFLICT")
        previous = last
        if stop >= at - timedelta(days=7):
            result.append((stop, boot, first, last))
    return result


def _arm_confirmed(gate_base, code, due, rows, at):
    """仅凭同名报告存在不能认定已开启。核对摘要、轮次和对应派发。"""
    day = str(due.date())
    directory = str((gate_base.parent.parent / single_run_name(due, code)).resolve())
    gate = gate_base / code
    for path in (gate / "armed.json", gate / "reports" / day / "execution-quality.json"):
        try:
            row = _local_receipt(path)
            stamp = datetime.fromisoformat(row["armed_at"])
            if (row["fund_code"] != code or row["day"] != day or row.get("independent_rerun")
                    or stamp.tzinfo is None or stamp.astimezone(ZONE).date() != due.date() or stamp > at):
                continue
            for thread, when, _ in rows:
                if not thread or stamp < when:
                    continue
                if path.name == "armed.json":
                    if row["thread_id"] == thread and row["run_dir"] == directory:
                        return True
                elif row["key"] == digest([code, day, thread, directory, row["armed_at"]]):
                    return True
        except FileNotFoundError:
            continue
        except (KeyError, AttributeError, ValueError, TypeError):
            continue
    return False


def _has_business(base, code, due):
    if base is None:
        return False
    gate, day = base / code, str(due.date())
    armed = gate / "armed.json"
    return ((armed.is_file() and _local_receipt(armed)["day"] == day)
            or (gate / "reports" / day).exists() or (base.parent.parent / single_run_name(due, code)).exists())


def _calendar_block(base, home, code, due, status, rows, at):
    """调度器已唤醒不等于已调用模型。只认同次拦截、完整首轮轨迹和未开票的组合。"""
    from app.services.trading_calendar import load_prediction_calendar

    if base is None or len(rows) != 1:
        return None
    thread, sent, _ = rows[0]
    day = str(due.date())
    gate = base / code
    path = gate / "calendar" / f"{day}.json"
    if not path.is_file():
        return None
    try:
        record = _local_receipt(path)
        checked = datetime.fromisoformat(record["checked_at"])
        version = None if status == "CALENDAR_UNAVAILABLE" else load_prediction_calendar(due.date()).content_hash
        if (path.resolve() != path.absolute() or not thread or record["session_hash"] != digest(thread)
                or record["fund_code"] != code or record["day"] != day or record["status"] != status
                or record["decision"] != "BLOCK" or record["calendar_hash"] != version
                or not sent <= checked <= at or checked.astimezone(ZONE).date() != due.date()):
            return "INVALID"
        if _has_business(base, code, due):
            return "BUSINESS_PRESENT"
        usage = base.parent / "reports" / day / "resource-usage.json"
        if usage.is_file():
            ledger = _local_receipt(usage, 4 * 1024 * 1024)["usage"]
            if ledger["day"] != day:
                return "INVALID"
            for tid, item in ledger["threads"].items():
                if tid == thread or item["root"] == thread:
                    if item["models"] or item.get("total_tokens") or tid != thread:
                        return "MODEL_ACTIVITY"
                    # 无用量事件的正常拦截也会有这一条。仍须核全首轮日志，且不据此推算零消耗。
                    if set(item.get("issues", [])) - {"NO_MEASURED_USAGE"} or item.get("pending"):
                        return "RECEIPT_ONLY"
        trace = _thread_trace(home, thread, at, block_check=True)
        if trace.get("activity"):
            return "MODEL_ACTIVITY"
        if trace.get("failed"):
            return "TURN_ERROR"
        if (trace.get("identified") and not trace["partial"] and trace["started"] and trace["completed"]
                and sent <= trace["started"] <= trace["completed"] and checked <= trace["completed"]):
            return "VERIFIED"
        return "RECEIPT_ONLY"
    except (OSError, sqlite3.Error, TypeError, ValueError, KeyError, AttributeError):
        return "INVALID"


def audit_runs(at, *, ticket=None, home=None, start_day=None, end_day=None, inspect_all=False, gate_base=None,
               check_power=False, power_intervals=None, pause_root=None):
    """只看指定三条任务。缺派发记录在当日预警，已过日才列疑似漏跑，数据库不可用单列。"""
    if at.tzinfo is None:
        raise ValueError("DAILY_AUDIT_TIMEZONE_REQUIRED")
    at = at.astimezone(ZONE)
    today = at.date()
    end = end_day or today
    start = start_day or max(FUND_SCHEDULE_START, end - timedelta(days=6))
    if start > end or end > today or (end - start).days > 30:
        raise ValueError("DAILY_AUDIT_DATE_RANGE")
    data = {"checked_at": at.isoformat(), "from_day": str(start), "to_day": str(end),
            "expected_model": TARGET[0], "expected_effort": TARGET[1], "grace_minutes": 15,
            "schedule": [], "current": None, "warnings": []}
    local = home is None and "PYTEST_CURRENT_TEST" not in os.environ and os.name == "nt"
    if pause_root is None and gate_base is not None:
        pause_root = gate_base.parent
    if local and pause_root is None:
        from app.services.fund_daily_budget import GATE_ROOT

        pause_root = GATE_ROOT
    block_base = gate_base or (pause_root / "funds" if pause_root else None)
    home = Path(home or os.environ.get("CODEX_HOME") or Path.home() / ".codex")
    lo = int(datetime.combine(start, time.min, ZONE).timestamp() * 1000)
    following = datetime.combine(end + timedelta(days=1), time.min, ZONE)
    hi = min(int(at.timestamp() * 1000) + 1, int(following.timestamp() * 1000))
    runs = {}
    configured = {}
    paused_at = {}
    created_at = {}
    try:
        with closing(_reader(home / "sqlite/codex.db")) as db:
            columns = {col[1] for col in db.execute("PRAGMA table_info(automations)")}
            if "updated_at" in columns:
                for code, changed in db.execute(
                    "SELECT id,updated_at FROM automations WHERE status='PAUSED' AND id IN (?,?,?)", sorted(CODES)
                ):
                    # 只对已确认暂停后的计划时刻免报漏跑，不能用今天的状态抹掉之前的漏跑。
                    if isinstance(changed, int) and 10**12 <= changed <= int(at.timestamp() * 1000):
                        paused_at[code] = datetime.fromtimestamp(changed / 1000, ZONE)
            schedule = "rrule" if "rrule" in columns else "NULL"
            created = "created_at" if "created_at" in columns else "NULL"
            for code, status, model, effort, rule, created_ms in db.execute(
                f"SELECT id,status,model,reasoning_effort,{schedule},{created} FROM automations WHERE id IN (?,?,?)",
                sorted(CODES)
            ):
                created_at[code] = created_ms
                configured[code] = {"status": status, "model": model, "effort": effort}
                if rule:
                    configured[code]["rrule"] = rule
            for code, thread, stamp, status in db.execute(
                "SELECT automation_id,thread_id,created_at,status FROM automation_runs "
                "WHERE created_at>=? AND created_at<? AND automation_id IN (?,?,?) ORDER BY created_at",
                (lo, hi, *sorted(CODES))
            ):
                when = datetime.fromtimestamp(stamp / 1000, ZONE)
                runs.setdefault((when.date(), code), []).append((thread, when, status))
    except (sqlite3.Error, OSError, ValueError, TypeError, OverflowError):
        data["warnings"].append("SCHEDULER_UNAVAILABLE")
        runs, configured = {}, {}
    data["config_now"] = configured
    offline = []
    if configured:
        try:
            power_file = gate_base.parent / "power-intervals.json" if gate_base else None
            if power_intervals is None and power_file and power_file.is_file():
                power_intervals = _local_receipt(power_file)["intervals"]
            if power_intervals is None and local and (check_power or inspect_all):
                power_intervals = windows_power_intervals(at)
            if power_intervals is not None:
                offline = _offline_periods(at, power_intervals, runs)
        except (subprocess.SubprocessError, OSError, ValueError, TypeError, KeyError, AttributeError):
            data["warnings"].append("POWER_EVIDENCE_INVALID")
    day = start
    while day <= end:
        for code in sorted(CODES):
            due = plan(day, code)
            rows = runs.get((day, code), [])
            active = ticket and ticket["fund_code"] == code and ticket["day"] == str(day)
            row = {"day": str(day), "fund_code": code, "planned_at": due.isoformat(), "dispatch_count": len(rows)}
            calendar = calendar_status(code, day)
            excluded = calendar in PENDING or calendar == "NON_TRADING_DAY"
            if calendar:
                row["calendar_status"] = calendar
            if calendar in PENDING:
                data["warnings"].append(f"{day}/{code}/{calendar}")
            block = None
            if excluded and not active:
                block = _calendar_block(block_base, home, code, due, calendar, rows, at)
            if block:
                row["calendar_block"] = block
            if rows:
                row["first_dispatch_at"] = rows[0][1].isoformat()
                row["status"] = "DISPATCHED"
                if len(rows) > 1:
                    data["warnings"].append(f"{day}/{code}/MULTIPLE_DISPATCHES")
            elif "SCHEDULER_UNAVAILABLE" in data["warnings"] or code not in configured:
                row["status"] = "UNKNOWN"
            elif active:
                row["status"] = "ARMED_WITHOUT_DISPATCH"
            elif excluded:
                row["status"] = calendar if calendar in PENDING else "SKIPPED_NON_TRADING_DAY"
                try:
                    if _has_business(block_base, code, due):
                        row["status"] = "ARMED_WITHOUT_DISPATCH"
                except (OSError, TypeError, ValueError, KeyError):
                    row["status"] = "UNKNOWN"
            elif code in paused_at and due >= paused_at[code]:
                row["status"] = "PAUSED"
            elif _paused_then(pause_root, home, code, created_at.get(code), due, at, data["warnings"]):
                row["status"] = "PAUSED"
                row["pause_evidence"] = "RECORDED_AT_CHECK"
            elif at < due:
                row["status"] = "NOT_DUE"
            elif at < due + GRACE:
                row["status"] = "PENDING"
            else:
                row["status"] = "LATE_NO_DISPATCH" if day == today else "POSSIBLE_MISSED"
                for stop, boot, first, last in offline:
                    if stop <= due < boot:
                        row["status"] = "OFFLINE_AT_SCHEDULE"
                        row["power_evidence"] = {"shutdown_at": stop.isoformat(), "boot_at": boot.isoformat(),
                                                 "shutdown_record_id": first, "boot_record_id": last}
                        break
            if row["status"] in {"LATE_NO_DISPATCH", "POSSIBLE_MISSED", "OFFLINE_AT_SCHEDULE",
                                 "ARMED_WITHOUT_DISPATCH", "UNKNOWN"}:
                data["warnings"].append(f"{day}/{code}/{row['status']}")
            if rows:
                row["scheduler_states"] = [status for _, _, status in rows]
                if any(s in {"FAILED", "ERROR", "CANCELLED", "CANCELED"} for s in row["scheduler_states"]):
                    data["warnings"].append(f"{day}/{code}/DISPATCH_FAILED")
                # 其他基金不重复读取大日志。过了宽限期仍无该日开启的运行回执才提示。
                armed = active and any(thread == ticket["thread_id"] for thread, _, _ in rows)
                if block == "VERIFIED":
                    row["status"] = calendar if calendar in PENDING else "SKIPPED_NON_TRADING_DAY"
                elif gate_base and not armed and day >= FUND_SCHEDULE_START and at >= due + GRACE:
                    if not _arm_confirmed(gate_base, code, due, rows, at):
                        row["status"] = "ARM_UNCONFIRMED"
                        data["warnings"].append(f"{day}/{code}/ARM_UNCONFIRMED")
            if excluded and (rows or active) and block != "VERIFIED":
                data["warnings"].append(f"{day}/{code}/CALENDAR_BLOCK_UNCONFIRMED")
            if inspect_all and rows and block != "VERIFIED":
                row["executions"] = [_trace_result(home, thread, at, due) for thread, _, _ in rows[:3]]
                flags = {flag for item in row["executions"] for flag in _trace_warnings(item)}
                if len(rows) > 3:
                    flags.add("TRACE_LIMIT")
                data["warnings"].extend(f"{day}/{code}/{flag}" for flag in sorted(flags))
            if active:
                thread = ticket["thread_id"]
                own = next((r for r in rows if r[0] == thread), None)
                cur = data["current"] = {**row, "thread_matched": own is not None,
                    "dispatched_at": own[1].isoformat() if own else None, "scheduler_status": own[2] if own else None,
                    **_trace_result(home, thread, at, due)}
                if not own:
                    data["warnings"].append("DISPATCH_THREAD_UNCONFIRMED")
                data["warnings"].extend(_trace_warnings(cur))
                config = configured.get(code, {})
                if (config.get("model"), config.get("effort")) != TARGET or config.get("status") != "ACTIVE":
                    data["warnings"].append("CONFIG_UNCONFIRMED_OR_CHANGED")
            data["schedule"].append(row)
        day += timedelta(days=1)
    return data
