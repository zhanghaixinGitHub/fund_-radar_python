"""完成前一日尾段核对，按小型日报生成月内观察，不修改历史统计和业务批次。"""

from datetime import date, timedelta
from pathlib import Path

from app.services.direction_1d_protocol import digest
from app.services.fund_daily_execution import TERMINAL, report_path
from app.services.fund_daily_run_audit import audit_runs
from app.services.fund_daily_storage import difference
from app.services.fund_daily_usage import CODES, READ_LIMIT, usage
from app.services.fund_exposure_common import read


def _daily(gate, day):
    path = gate / "reports" / str(day) / "resource-usage.json"
    if not path.is_file():
        return {}
    if path.stat().st_size > 4 * 1024 * 1024:
        raise ValueError("RESOURCE_DAILY_REPORT_TOO_LARGE")
    data = read(path)
    if data["usage"]["day"] != str(day) or data["latest"]["scope_day"] != str(day):
        raise ValueError("RESOURCE_DATE_MISMATCH")
    return data


def manual_roots(threads):
    return {tid: c["code"] for tid, c in threads.items() if c["role"] == "manual"}


def execution(gate, home, at, usage):
    """只关联同日同会话的结束回执。调度状态和业务验收分别记录。"""
    audit = audit_runs(at, home=home, start_day=at.date(), end_day=at.date(), pause_root=gate)
    result = {}
    for row in audit["schedule"]:
        code = row["fund_code"]
        result[code] = {"dispatch": row["status"], "count": row["dispatch_count"],
                        "configured": audit["config_now"].get(code, {}).get("status"),
                        "stop": "UNCONFIRMED"}
        base = gate / "funds" / code
        try:
            path = base / "armed.json"
            if not path.is_file():
                continue
            t = read(path)
            if t.get("day") != usage["day"] or t.get("fund_code") != code:
                continue
            manual = bool(t.get("independent_rerun"))
            role = "manual" if manual else "scheduled"
            run = usage["runs"].get(f"{role}/{t['thread_id']}")
            path = report_path(base, t)
            if (not run or run["code"] != code or not path.is_file()
                    or path.is_symlink() or path.stat().st_size > 1024 * 1024):
                continue
            record = read(path)
            key = digest([code, t["day"], t["thread_id"], t["run_dir"], t["armed_at"]])
            if (record.get("key") == key and record.get("fund_code") == code
                    and record.get("day") == t["day"] and record.get("phase") == "STOP"
                    and bool(record.get("independent_rerun")) == manual and record.get("stop_status") in TERMINAL):
                run.update(stop=record["stop_status"], batch=key)
                if not manual and row["dispatch_count"] == 1:
                    result[code]["stop"] = record["stop_status"]
        except (ValueError, KeyError, TypeError, FileNotFoundError, PermissionError):
            result[code]["stop"] = "RECEIPT_INVALID"
    return result


def rerun_info(gate, day):
    manual, starts, roots, issues = {}, {}, {}, []
    for code in sorted(CODES):
        path = gate / "funds" / code / "armed.json"
        if not path.is_file():
            continue
        ticket = read(path)
        if (ticket.get("day") != str(day) or ticket.get("fund_code") != code
                or not ticket.get("independent_rerun") or not ticket.get("thread_id")):
            continue
        tid = ticket["thread_id"]
        manual[tid] = code
        if ticket.get("armed_at"):
            starts[tid] = ticket["armed_at"]
        directory = Path(ticket.get("run_dir") or "")
        if (directory.is_absolute() and directory.parent.resolve() == gate.parent.resolve()
                and not directory.is_symlink() and not directory.is_junction()):
            marker = directory / "independent-rerun-budget.json"
            if marker.is_file() and not marker.is_symlink() and marker.stat().st_size < 65536:
                receipt = read(marker)
                if (receipt.get("mode") == "AUTHORIZED_INDEPENDENT_RERUN"
                        and all(receipt.get(k) == ticket.get(k) for k in ("fund_code", "run_dir", "thread_id"))):
                    roots[f"rerun-{code}-{digest(str(directory))[:12]}"] = directory
                    continue
        issues.append(f"{code}/RERUN_DIRECTORY_UNVERIFIED")
    return manual, starts, roots, issues


def close_previous(gate, home, day, current):
    """次日首个采样补记昨晚最后一次采样后的用量，只记增量，不将其混入今天。"""
    closed = current.get("previous_day")
    if closed and not closed.get("pending"):
        return closed, {}, 0
    before = day - timedelta(days=1)
    report = _daily(gate, before)
    if not report:
        return {}, {}, 0
    prior = report["usage"]
    threads = (closed or {}).get("pending") or prior["threads"]
    # 不自动跟读其他会话。上一日的校准最多占本次一半预算。
    verified = usage(home, before, threads, manual=manual_roots(threads), budget=READ_LIMIT // 2)
    result = {"day": str(before), "sample_at": report["checked_at"],
              "latest": {k: v for k, v in report["latest"].items() if k != "index"},
              "issues": list(verified["issues"]), "late_tokens": None, "scheduled": None}
    required = {t for t, meta in prior["threads"].items() if meta["role"] != "other"}
    if required - verified["threads"].keys():
        result["issues"].append("PRIOR_THREAD_MISSING")
    if any(t.get("pending") for t in verified["threads"].values()):
        result["pending"] = verified["threads"]
    elif not result["issues"] and verified["scheduled"]["events"]:
        delta = verified["scheduled"]["total_tokens"] - prior["scheduled"]["total_tokens"]
        if delta < 0:
            result["issues"].append("PRIOR_COUNT_REGRESSED")
        else:
            result.update(late_tokens=delta, scheduled=verified["scheduled"], by_role=verified["by_role"],
                          by_model=verified["by_model"], funds=verified["funds"])
    return result, verified["threads"], verified["bytes_read"]


def _paused(row):
    return row.get("dispatch") == "PAUSED" and row.get("count") == 0 and row.get("stop") == "UNCONFIRMED"


def _usage_confirmed(record, closed):
    """仅核定时用量。停票是已知终态，不是业务通过。磁盘和数据库缺测仍由原日报单列。"""
    runs = record.get("execution", {})
    daily = record["usage"]
    if (set(runs) != CODES or daily.get("status") != "OBSERVED" or daily.get("issues")
            or closed.get("issues") or closed.get("pending")):
        return False
    dispatched = False
    for code, row in runs.items():
        # 只豁免计划时刻已证实暂停且没有派发的任务，不能用当前配置倒推历史。
        if _paused(row):
            continue
        if row.get("dispatch") != "DISPATCHED" or row.get("count") != 1 or row.get("stop") not in TERMINAL:
            return False
        # 其他基金或子会话有用量，不能替代本次派发的主会话和次日逐只补记。
        if not any(r.get("role") == "scheduled" and r.get("code") == code and r.get("stop") == row["stop"]
                   and r.get("batch") and r.get("main", {}).get("events") for r in daily.get("runs", {}).values()):
            return False
        if not closed.get("funds", {}).get(code, {}).get("main", {}).get("events"):
            return False
        dispatched = True
    return dispatched


def month_to_date(gate, current):
    """最多读取一个月的统计，不读会话和原件。用已有的相邻水位，不把空白日计作零。"""
    end = date.fromisoformat(current["usage"]["day"])
    first = end.replace(day=1)
    rows = {}
    missing = []
    for i in range(end.day):
        day = first + timedelta(days=i)
        record = current if day == end else _daily(gate, day)
        if not record:
            missing.append(str(day))
            continue
        rows[day] = record
    observed = 0
    unconfirmed = []
    exceeded = []
    count = 0
    roles, models, paused = {}, {}, []
    for day, record in rows.items():
        after = rows.get(day + timedelta(days=1), {}).get("previous_day") or {}
        corrected = after.get("scheduled") if (after.get("day") == str(day)
                                                and after.get("sample_at") == record["checked_at"]) else None
        measured = corrected or record["usage"]["scheduled"]
        details = after if corrected else record["usage"]
        for name, target in (("by_role", roles), ("by_model", models)):
            for key, value in details.get(name, {}).items():
                if value["events"]:
                    target[key] = target.get(key, 0) + value["total_tokens"]
        runs = record.get("execution", {})
        if set(runs) == CODES and all(_paused(v) for v in runs.values()):
            paused.append(str(day))
        if not corrected or not measured["events"] or not _usage_confirmed(record, after):
            unconfirmed.append(str(day))
        if measured["events"]:
            count += 1
            observed += measured["total_tokens"]
            if measured["total_tokens"] > 1_000_000:
                exceeded.append(str(day))
    earliest = next(iter(rows.values()))["first"]
    interval = difference(earliest, current["latest"])
    return {"by_role": roles, "by_model": models, "paused_days": paused,
            "days_recorded": len(rows), "days_with_usage": count, "days_without_report": missing,
            "unconfirmed_days": unconfirmed, "over_reference": exceeded, "scheduled_observed": observed,
            "from": interval["from"], "to": interval["to"], "drive_net": interval["drive_net"]}
