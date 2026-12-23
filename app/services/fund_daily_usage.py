"""按北京时间统计本地 Codex 用量。读取调度关系和增量计数，不落会话内容。"""

import hashlib
import json
import re
import sqlite3
from collections import Counter
from copy import deepcopy
from datetime import datetime, timedelta

from app.services.fund_daily_resource_tokens import ID, LIMIT, run_groups, segments, sources
from app.services.fund_daily_run_audit import CODES, ZONE, _session_path

READ_LIMIT = 32 * 1024 * 1024
MAX_LINE = 256 * 1024
KEYS = ("input_tokens", "cached_input_tokens", "output_tokens", "total_tokens")
NATIVE_START = "2026-12-24"


def _vector(raw):
    if not isinstance(raw, dict):
        return None
    values = [raw.get(k) for k in KEYS]
    if not all(type(v) is int and v >= 0 for v in values):
        return None
    if values[0] < values[1] or values[0] + values[2] != values[3]:
        return None
    return values


def _warn(cursor, reason):
    if reason not in cursor["issues"]:
        cursor["issues"].append(reason)


def _included(target, info):
    # 原生用量先到时，随后 token_count 仍可能补充已含子会话的声明。
    included = info.get("included_thread_ids")
    if info.get("includes_child_usage") is True:
        target["included_children"] = "all"
    elif isinstance(included, list) and target.get("included_children") != "all":
        matched = (t for t in included[:LIMIT] if isinstance(t, str) and ID.fullmatch(t))
        target["included_children"] = sorted(set(target.get("included_children", [])).union(matched))[:LIMIT]


def _consume(row, cur, day, *, until=None, recent=False, native=False):
    obj = json.loads(row)
    body = obj["payload"]
    if obj["type"] == "session_meta":
        if body.get("id") != cur["thread"]:
            raise PermissionError("RESOURCE_THREAD_MISMATCH")
        cur["identified"] = True
    elif obj["type"] == "turn_context":
        model = body.get("model")
        cur["model"] = model if isinstance(model, str) and re.fullmatch(r"[\w.-]{1,80}", model) else "unknown"
    elif native and recent and obj["type"] == "response_item" and body.get("type") == "function_call":
        # 只保留动作是否为工具等待，不保留命令、参数或返回内容。
        cur["pending_wait"] = body.get("name") == "wait"
    elif ((obj["type"] == "event_msg" and body.get("type") == "token_count" and body.get("info") is not None)
          or (native and obj["type"] == "token_usage_record")):
        if not cur["identified"]:
            raise PermissionError("RESOURCE_THREAD_UNIDENTIFIED")
        stamp = datetime.fromisoformat(obj["timestamp"])
        if stamp.tzinfo is None:
            raise ValueError("RESOURCE_TIMEZONE_REQUIRED")
        local = stamp.astimezone(ZONE)
        if until is not None and local > until:
            # 按检查时刻回放时，下一条计数的偏移和累计基线都留给下次读取。
            return "CUTOFF"
        if local.date() > day:
            # 前一日补记只到北京时间午夜，下一天从本条记录起接续。
            return "ROLLOVER"
        direct = obj["type"] == "token_usage_record"
        if direct:
            if body.get("thread_id") != cur["thread"] or body.get("session_id", cur["thread"]) != cur["thread"]:
                raise PermissionError("RESOURCE_THREAD_MISMATCH")
            # 每次请求、当轮、整个线程是三个口径。只用线程累计量作水位，不把三者相加。
            info = body
            total = _vector(body.get("thread_token_usage"))
            last = _vector(body.get("usage"))
            if not last:
                total = None
        else:
            info = body["info"]
            total = _vector(info.get("total_token_usage"))
            last = _vector(info.get("last_token_usage"))
        if native and total:
            # 同一笔可能先记原生用量，也可能先记延迟事件。只认已核的相同累计明细及相同增量。
            # 最多留八个数字水位，跨多笔迟到仍可核对。更早的未知回退照原规则停止。
            for prior, delta, before, origin in cur.get("watermarks", ()):
                if total == prior and (direct != origin or total == cur.get("last")):
                    if last is not None and last != delta:
                        _warn(cur, "COUNTER_CONFLICT")
                    else:
                        _included(cur["split"] if before else cur, info)
                    return
        if cur.get("last_at") and local < datetime.fromisoformat(cur["last_at"]):
            # 迟到旧事件的累计值不能倒灌当前水位，否则后续相同用量会再次记入。
            _warn(cur, "OUT_OF_ORDER")
            return
        if not total:
            cur["unverified"] = True
            _warn(cur, "INVALID_COUNTER")
            return
        if cur.pop("unverified", False):
            cur["last"] = total
            _warn(cur, "MISSING_BASELINE")
            return
        old = cur.get("last")
        if total == old:
            return
        cur["last"] = total
        if local.date() != day:
            return
        if old is None:
            if total != last:
                _warn(cur, "MISSING_BASELINE")
                return
            delta = total
        else:
            delta = [v - p for v, p in zip(total, old, strict=True)]
            if not _vector(dict(zip(KEYS, delta, strict=True))):
                _warn(cur, "RESET_OR_MISSING")
                return
        if not delta[-1]:
            return
        if direct and last != delta:
            _warn(cur, "COUNTER_CONFLICT")
            return
        cur["last_at"] = local.isoformat()
        target = cur
        split = cur.get("split")
        if split and (not split["since"] or (local < datetime.fromisoformat(split["since"])) == split["before"]):
            target = split
        # 仅为启用提前预留的新票保存本段最近三个有效增量。重复上报、早于派发或晚于截点的不计。
        if recent and target is cur:
            cur["recent_main_tokens"] = [*cur.get("recent_main_tokens", [])[-2:], delta[-1]]
            if native:
                cur["last_was_wait"] = cur.pop("pending_wait", False) and delta[2] <= 128
        if native:
            cur["watermarks"] = [*cur.get("watermarks", [])[-7:], [total, delta, target is not cur, direct]]
        _included(target, info)
        counts = target["models"].setdefault(cur["model"], {})
        for k, v in zip(KEYS, delta, strict=True):
            counts[k] = counts.get(k, 0) + v
        counts["events"] = counts.get("events", 0) + 1
        # 仅记录每分钟的总量与首末事件时刻。无正文、命令、文件名称或网址。
        minute = local.strftime("%H:%M")
        ms = local.second * 1000 + local.microsecond // 1000
        bucket = target.setdefault("minutes", {}).setdefault(minute, [0, 0, ms, ms])
        bucket[0] += delta[-1]
        bucket[1] += 1
        bucket[2] = min(bucket[2], ms)
        bucket[3] = max(bucket[3], ms)


def _anchor(stream, pos):
    stream.seek(max(0, pos - 128))
    return hashlib.sha256(stream.read(min(128, pos))).hexdigest()


def scan_trace(path, thread, day, previous, budget, *, split=None, until=None, recent=False, native=False):
    """只结算完整行。按偏移和末段摘要续读，截断或替换后从头重算，绝不叠加旧结果。"""
    cur = deepcopy(previous) if previous else {}
    if cur and (cur["thread"] != thread or cur["day"] not in {str(day), str(day - timedelta(days=1))}):
        raise ValueError("RESOURCE_CURSOR_IDENTITY")
    if cur and cur["day"] == str(day) and split and split.get("since"):
        # 票据可能在首次采样以后才写入。若边界已落入已计量区间，须重分，不能机械改名。
        old_split = cur.get("split") or {}
        if any(old_split.get(k) != split[k] for k in ("since", "before", "root", "code")):
            if split["before"] or not cur.get("last_at") or cur["last_at"] >= split["since"]:
                cur = {}
    if cur and cur["day"] != str(day):
        # 前一日游标已校验后才可继承。只带偏移、身份和累计水位，决不继承当日统计。
        cur = {k: cur[k] for k in ("thread", "offset", "anchor", "head", "model", "last", "identified",
                                    "unverified", "skip_remainder") if k in cur}
        cur.update(day=str(day), models={}, minutes={}, issues=[])
    cur.pop("rollover", None)
    cur.pop("cutoff", None)
    with path.open("rb") as stream:
        size = stream.seek(0, 2)
        pos = cur.get("offset", 0)
        if (not cur or pos > size or cur.get("anchor") != _anchor(stream, pos)
                or ("head" in cur and cur["head"] != _anchor(stream, min(128, pos)))):
            cur = {"thread": thread, "day": str(day), "identified": False, "model": "unknown",
                   "models": {}, "minutes": {}, "issues": ["TRACE_REPLACED"] if cur else [], "offset": 0}
        if split:
            cur.setdefault("split", {"models": {}, "minutes": {}}).update(split)
            if not split.get("since"):
                _warn(cur, "AMBIGUOUS_MANUAL_BOUNDARY")
        stream.seek(cur["offset"])
        origin = stream.tell()
        end = min(size, origin + budget)
        while stream.tell() < end:
            line = stream.readline(min(MAX_LINE, end - stream.tell()))
            if cur.get("skip_remainder"):
                cur["offset"] = stream.tell()
                if line.endswith(b"\n"):
                    cur.pop("skip_remainder")
                continue
            watch = any(x in line[:220] for x in (b'"session_meta"', b'"token_count"', b'"turn_context"'))
            if native and (b'"token_usage_record"' in line[:220] or recent and b'"function_call"' in line[:220]):
                watch = True
            if not line.endswith(b"\n"):
                while line and not line.endswith(b"\n") and stream.tell() < end:
                    line = stream.readline(min(MAX_LINE, end - stream.tell()))
                if not line.endswith(b"\n"):
                    # 只有确定超过行上限时才能跳过。普通半行保留原偏移，待下次补齐。
                    if stream.tell() - cur["offset"] < MAX_LINE:
                        break
                    cur["skip_remainder"] = True
                if watch:
                    _warn(cur, "OVERSIZED_EVENT")
                    cur["unverified"] = True
            elif watch:
                try:
                    result = _consume(line, cur, day, until=until, recent=recent, native=native)
                    if result == "CUTOFF":
                        cur["cutoff"] = True
                        break
                    if result == "ROLLOVER":
                        cur["rollover"] = True
                        break
                except PermissionError as exc:
                    exc.bytes_read = stream.tell() - origin
                    raise
                except (ValueError, KeyError, TypeError, AttributeError, OverflowError):
                    _warn(cur, "INVALID_EVENT")
                    cur["unverified"] = True
            cur["offset"] = stream.tell()
        consumed = stream.tell() - origin
        cur["anchor"] = _anchor(stream, cur["offset"])
        cur["head"] = _anchor(stream, min(128, cur["offset"]))
        cur["pending"] = 0 if cur.get("rollover") or cur.get("cutoff") else size - cur["offset"]
        measured = cur["models"] or cur.get("split", {}).get("models")
        if measured and "NO_MEASURED_USAGE" in cur["issues"]:
            cur["issues"].remove("NO_MEASURED_USAGE")
        if not cur["pending"] and not measured:
            _warn(cur, "NO_MEASURED_USAGE")
        return cur, consumed


def totals(rows):
    counts = Counter(dict.fromkeys((*KEYS, "events"), 0))
    for row in rows:
        for model in row["models"].values():
            counts.update(model)
    counts["uncached_input"] = counts["input_tokens"] - counts["cached_input_tokens"]
    return dict(counts)


def usage(home, day, previous, *, manual=None, include_other=False, budget=READ_LIMIT, carry=None,
          manual_since=None, trace_paths=None):
    """trace_paths 仅给本次磁盘核算传递已确认身份的文件，不写入日报。"""
    traces, parents, issues = {}, {}, []
    budget = initial = min(READ_LIMIT, max(0, budget))
    try:
        found = sources(home, day, manual or {}, manual_since or {}, previous, carry or {}, include_other, issues)
        for tid, root, code, role, raw, split, parent in found:
            try:
                path = _session_path(home, raw, tid) if raw else None
                if not path:
                    issues.append(f"{code}/TRACE_PATH_INVALID")
                    continue
                cursor = previous.get(tid) or (carry or {}).get(tid)
                native = (code == "008888" and str(day) >= NATIVE_START and role in {"scheduled", "child"}
                          and split is None)
                cur, cost = scan_trace(path, tid, day, cursor, budget, split=split, native=native)
            except (FileNotFoundError, PermissionError) as exc:
                budget -= getattr(exc, "bytes_read", 0)
                issues.append(f"{code}/TRACE_INACCESSIBLE")
                continue
            budget -= cost
            cur.update(root=root, code=code, role=role)
            traces[tid] = cur
            parents[tid] = parent
            if trace_paths is not None and cur["identified"]:
                trace_paths[tid] = path
            issues.extend(f"{code}/{v}" for v in cur["issues"])
            if cur["pending"]:
                issues.append(f"{code}/INCOMPLETE_READ")
    except (sqlite3.Error, ValueError, TypeError, KeyError) as exc:
        issues.append(f"INDEX_UNAVAILABLE/{type(exc).__name__}")
    items = list(segments(traces, parents))
    groups = {role: totals(c for c in items if c["role"] == role)
              for role in ("scheduled", "child", "manual", "manual_child", "other", "included_child", "unknown")}
    scheduled = [c for c in items if c["role"] in ("scheduled", "child")]
    funds = {}
    for code in sorted(CODES):
        rows = [t for t in scheduled if t["code"] == code]
        mains = [t for t in rows if t["role"] == "scheduled"]
        funds[code] = {"main_threads": len(mains), "main": totals(mains),
                       "children": len(rows) - len(mains), **totals(rows)}
    by_model = {}
    for row in scheduled:
        for name, counts in row["models"].items():
            by_model.setdefault(name, []).append({"models": {name: counts}})
    return {"day": str(day), "issues": sorted(set(issues)), "include_other": include_other, "by_role": groups,
            "scheduled": totals(scheduled), "by_model": {k: totals(v) for k, v in by_model.items()},
            "runs": run_groups(items, totals), "funds": funds, "threads": traces, "bytes_read": initial - budget}
