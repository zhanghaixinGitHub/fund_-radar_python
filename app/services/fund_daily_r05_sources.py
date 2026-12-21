"""R05 只从同轮清单、来源回执和已核授权里选下一项，不发请求或放行数据。"""

import re
from datetime import datetime

from app.services.direction_1d_protocol import digest

# 沿用 F03 来源判定的原因码。临时故障最多追加一次，不把授权问题转成限流。
_TEMPORARY = {"NETWORK_ERROR", "RATE_LIMITED", "TRUNCATED", "TEMPORARY_FAILURE", "TIMEOUT"}
_TRIGGERS = {
    "TEMPORARY_FAILURE": "SOURCE_RETRY",
    "NOT_PUBLISHED": "PUBLICATION",
    "SUSPENDED": "PUBLICATION",
    "ACCESS_REQUIRED": "PERMISSION",
    "DENIED": "PERMISSION",
    "NO_PERMISSION": "PERMISSION",
    "EXPIRED": "PERMISSION",
    "MISMATCH": "RECONCILE",
    "CONFLICT": "RECONCILE",
    "REVISION_PENDING": "RECONCILE",
    "AMBIGUOUS": "RECONCILE",
    "VERSION_CHANGED": "RECONCILE",
    "UNIMPLEMENTED": "IMPLEMENTATION",
    "PROGRAM_ERROR": "IMPLEMENTATION",
    "WRONG_BASIS": "RECONCILE",
    "WRONG_SHARE": "RECONCILE",
    "LATE": "PUBLICATION",
}
_WAIT_REASONS = {
    "PERMISSION": "来源受限，等待授权变化或已核实的独立备用来源。",
    "PUBLICATION": "等待可核实的披露或下一有效窗口，不提前取未公布资料。",
    "IMPLEMENTATION": "处理入口缺失或执行出错，保留原待办，待修复后复核。",
    "RECONCILE": "来源口径或版本冲突，保留隔离状态，待权威依据核清后复核。",
    "SOURCE_RETRY": "临时故障仅按来源允许的时刻重试，未到时、已用完次数或超出原窗口则不派发。",
}


def identifier(value):
    return value if isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9_.:-]{1,96}", value) else None


def timestamp(value):
    try:
        instant = datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return None
    return instant if instant.tzinfo else None


def source_checks(row):
    return [check for check in (row.get("observations") or {}).get("source_checks", [])
            if isinstance(check, dict) and identifier(check.get("source"))]


def _backups(task, source, checks, at):
    # 只认本轮正式清单内有许可凭据的路线，拒绝把 worker 填写的 next_source 当授权。
    routes = task.get("source_routes") or []
    primary = next((r for r in routes if r.get("source") == source), None)
    if (not source or not primary or not identifier(primary.get("origin"))
            or len(routes) != len({r.get("source") for r in routes})):
        return
    tried = {check["source"] for check in checks} | {source}
    origins = {r.get("origin") for r in routes if r.get("source") in tried}
    for route in routes:
        name, origin = identifier(route.get("source")), identifier(route.get("origin"))
        start, end = timestamp(route.get("verified_at")), timestamp(route.get("valid_until"))
        if (name and origin and name not in tried and origin not in origins
                and route.get("allowed") is True and start and end and start <= at < end
                and re.fullmatch("[0-9a-f]{64}", route.get("permission_sha256") or "")):
            origins.add(origin)
            yield route


def source_steps(item, row, task, at, cutoff, floors):
    """按字段返回有限的就绪项和等待条件。失败文字、时间变化和重试计数不生成新路径。"""
    field, day = identifier(item["field"]), item.get("required_date")
    status = item.get("receipt_status")
    checks = source_checks(row)
    latest = checks[-1] if checks else {}
    source = latest.get("source") or identifier(row.get("attempted_source")) or identifier(item.get("source_id"))
    reasons = [status, row.get("status"), (row.get("observations") or {}).get("reason"),
               latest.get("reason"), item.get("reason")]
    # 限流、超时等不能覆盖同一回执中已知的授权、口径、实现或公开时间限制。
    triggers = {_TRIGGERS.get(r) for r in reasons if isinstance(r, str)}
    code = next((r for r in reasons[2:] if isinstance(r, str) and r in _TEMPORARY), None)
    trigger = next((t for t in ("RECONCILE", "IMPLEMENTATION", "PUBLICATION", "PERMISSION") if t in triggers), None)
    if not trigger and (code or "SOURCE_RETRY" in triggers):
        trigger = "SOURCE_RETRY"
    common = {"field": field, "required_date": day, "source_id": source}
    if not field:
        return [], None
    if not trigger:
        if status == "NOT_ATTEMPTED" and item.get("outcome") == "CONTINUE" and item.get("next_source"):
            return [{**common, "next_step": "TRY_SOURCE",
                     "reason": f"只补原清单尚未尝试的 {field}，按登记来源核实并交回证据。"}], None
        return [], None
    wait = {**common, "next_step": "WAIT_SOURCE", "trigger": trigger, "reason": _WAIT_REASONS[trigger]}
    if trigger in {"RECONCILE", "IMPLEMENTATION"}:
        return [], wait
    ready = []
    if trigger in {"PERMISSION", "SOURCE_RETRY"}:
        for route in _backups(task, source, checks, at):
            ready.append({**common, "next_step": "USE_BACKUP", "source_id": route["source"],
                          "origin_id": route["origin"],
                          "permission_sha256": route["permission_sha256"], "valid_until": route["valid_until"],
                          "reason": f"原来源受阻。只核 {field} 的独立备用源 {route['source']}，先复核授权和截点。"})
    if trigger == "SOURCE_RETRY":
        wait["attempt_key"] = digest([field, day, source])
        wait["failure_code"] = code or "TEMPORARY_FAILURE"
        if sum(c.get("source") == source and c.get("reason") in _TEMPORARY for c in checks) >= 2:
            return ready, {**wait, "retry_exhausted": True}
    # 只要来源与清单同时给出时间，就服从较晚者。不替来源猜测等待时长。
    stamps = [record["retry_at"] for record in (item, row, task, latest) if record.get("retry_at")]
    route_id = digest([field, day, source, trigger])
    if route_id in floors:
        stamps.append(floors[route_id])
    times = [timestamp(value) for value in stamps]
    if trigger == "SOURCE_RETRY" and times and all(times):
        retry = max(times)
        floors[route_id] = retry.isoformat()
        if at < retry < cutoff:
            wait["retry_at"] = retry.isoformat()
        elif retry <= at and source:
            ready.append({**wait, "next_step": "RETRY_SOURCE",
                          "reason": f"来源允许的重试时间已到。只复查 {field} 的 {source} 一次，保留原证据与截止时间。"})
    return ready, wait
