"""按原票据只读计量本轮主会话和可核实的子会话。无账户写入，不读取其他轮的日志。"""

import os
import sqlite3
from contextlib import closing
from datetime import datetime
from pathlib import Path

from app.services.direction_1d_protocol import digest
from app.services.fund_daily_resource_tokens import ID, LIMIT, _tree, segments
from app.services.fund_daily_run_audit import CODES, ZONE, _reader, _session_path
from app.services.fund_daily_usage import KEYS, NATIVE_START, READ_LIMIT, scan_trace, totals

RESERVE_POLICY = "RECENT_MAIN_3_V2"
WAIT_POLICY = "RECENT_MAIN_3_V3"
RESERVE_POLICIES = ("RECENT_MAIN_3_V1", RESERVE_POLICY, WAIT_POLICY)


def _ticket(ticket, at):
    code, root = ticket["fund_code"], ticket["thread_id"]
    armed = datetime.fromisoformat(ticket["armed_at"])
    if (code not in CODES or not ID.fullmatch(root) or not armed.tzinfo or not at.tzinfo
            or not isinstance(ticket.get("independent_rerun", False), bool)
            or armed > at or ticket["day"] != str(armed.astimezone(ZONE).date())
            or ticket["day"] != str(at.astimezone(ZONE).date())):
        raise ValueError
    if ticket.get("enabled") is False:
        for key in ("accepted_at", "paused_at", "skipped_at"):
            if ticket.get(key):
                end = datetime.fromisoformat(ticket[key])
                if not end.tzinfo or end < armed:
                    raise ValueError
                at = min(at, end)
    return code, root, armed.astimezone(ZONE), at.astimezone(ZONE)


def _sources(home, code, root, armed, rerun):
    """只从票据里的主会话出发。漏掉外部父节点或其他任务的派发会造成跨基金重复记账。"""
    stores = [p for p in home.glob("state_*.sqlite") if p.stem[6:].isdigit()]
    if not stores:
        raise ValueError
    issues = []
    with closing(_reader(max(stores, key=lambda p: int(p.stem[6:])))) as db:
        db.execute("BEGIN")
        tree = _tree(db, {root}, issues)
        if issues or tree[root] or any(len(ids) != 1 for tid, ids in tree.items() if tid != root):
            raise ValueError
        params = ",".join("?" for _ in tree)
        edges = db.execute(
            f"SELECT DISTINCT parent_thread_id,child_thread_id FROM thread_spawn_edges "
            f"WHERE child_thread_id IN ({params}) LIMIT ?", (*tree, LIMIT + 1),
        )
        if set(edges) != {(parent, t) for t, parents in tree.items() for parent in parents}:
            raise ValueError
        paths = dict(db.execute(f"SELECT id,rollout_path FROM threads WHERE id IN ({params})", tuple(tree)))
    with closing(_reader(home / "sqlite/codex.db")) as db:
        rows = db.execute(
            f"SELECT DISTINCT automation_id,thread_id,created_at FROM automation_runs "
            f"WHERE thread_id IN ({params}) LIMIT 2", tuple(tree),
        ).fetchall()
    if (len(rows) != 1 or rows[0][:2] != (code, root) or type(rows[0][2]) is not int
            or not 0 <= rows[0][2] <= int(armed.timestamp() * 1000)):
        raise ValueError
    dispatch = datetime.fromtimestamp(rows[0][2] / 1000, ZONE)
    if dispatch > armed or dispatch.date() != armed.date():
        raise ValueError
    # 原定时任务包括首次 DailyArm 前的启动消耗。原会话独立重跑只计新边界之后。
    return armed if rerun else dispatch, paths, {t: next(iter(ids), None) for t, ids in tree.items()}


def _previous(previous, binding, at):
    if not previous:
        return {}
    try:
        cur = previous.get("cursor", previous)
        body = {k: cur[k] for k in ("binding", "at", "traces")}
        if (body["binding"] == binding and datetime.fromisoformat(body["at"]) <= at
                and digest(body) == cur["digest"]):
            return body["traces"]
    except (AttributeError, KeyError, TypeError, ValueError, OverflowError):
        pass
    # 不合轮次、损坏或晚于回放时点的游标不能供本次累加，按读取上限重新计算。
    return {}


def _compact(cur):
    """只携带继续核验必需的水位与合计。不让游标随运行分钟数、模型名称增长。"""
    cur["model"] = "unknown"
    for part in (cur, cur["split"]):
        part.pop("minutes", None)
        if part["models"]:
            counts = totals([part])
            part["models"] = {"unknown": {k: counts[k] for k in (*KEYS, "events")}}
    return cur


def _result(traces, parents, issues, cost, cursor=None):
    # 父会话已明确声明汇总时，子会话不能再加一次。边界前的分段一律丢弃。
    views = {tid: {k: v for k, v in cur.items() if k != "split"} for tid, cur in traces.items()}
    rows = [row for row in segments(views, parents) if row["role"] == "current"]
    counts = totals(rows)
    status = "PARTIAL" if issues else "OBSERVED"
    if not counts["events"]:
        status = "UNKNOWN"
        counts = dict.fromkeys(counts)
        issues.append("NO_MEASURED_USAGE")
    return dict(counts, status=status, bytes_read=cost, children=max(0, len(parents) - 1),
                issues=sorted(set(issues)), cursor=cursor)


def measure(ticket, at, *, home=None, previous=None, budget=READ_LIMIT):
    """返回本轮累计值。previous 接受上次结果或其 cursor。缺记录时计数为 None，绝不推算。"""
    try:
        code, root, armed, at = _ticket(ticket, at)
        home = Path(home or os.environ.get("CODEX_HOME") or Path.home() / ".codex").resolve()
        budget = min(READ_LIMIT, max(0, budget))
    except (AttributeError, KeyError, TypeError, ValueError, OverflowError):
        return _result({}, {}, ["INVALID_TICKET"], 0)
    try:
        start, paths, parents = _sources(home, code, root, armed, ticket.get("independent_rerun"))
    except (sqlite3.Error, PermissionError, FileNotFoundError, ValueError, TypeError, OverflowError) as exc:
        # 索引暂时缺失可上报未知。底层存储异常须交给调用方的停写处理，不能当作普通缺日志。
        if isinstance(exc, sqlite3.Error) and getattr(exc, "sqlite_errorcode", 0) & 255 in {
                sqlite3.SQLITE_IOERR, sqlite3.SQLITE_FULL, sqlite3.SQLITE_CORRUPT}:
            raise OSError("TOKEN_INDEX_STORAGE_FAILURE") from exc
        return _result({}, {}, ["UNVERIFIED_DISPATCH_OR_THREAD"], 0)
    native = (code == "008888" and ticket["day"] >= NATIVE_START and ticket.get("token_reserve") == WAIT_POLICY
              and not ticket.get("independent_rerun"))
    binding = digest([str(home), code, root, armed, start, ticket.get("run_dir"),
                      bool(ticket.get("independent_rerun")), *([WAIT_POLICY] if native else [])])
    old = _previous(previous, binding, at)
    split = dict(since=start.isoformat(), before=True, role="before", root=root, code=code)
    reserve = (code == "008888" and ticket.get("token_reserve") in RESERVE_POLICIES
               and not ticket.get("independent_rerun"))
    traces, issues, used = {}, [], 0
    if old.keys() - parents.keys():
        issues.append("CHILD_MISSING")
    for tid in parents:
        if used >= budget:
            issues.append("READ_LIMIT")
            break
        try:
            path = _session_path(home, paths[tid], tid)
            if path is None:
                raise ValueError
            cur, cost = scan_trace(path, tid, armed.date(), old.get(tid), budget - used, split=split, until=at,
                                   recent=reserve and tid == root, native=native)
        except (PermissionError, FileNotFoundError, ValueError, TypeError, KeyError, OverflowError) as exc:
            used += getattr(exc, "bytes_read", 0)
            issues.append("TRACE_UNVERIFIED")
            if tid == root:
                break
            continue
        used += cost
        issues.extend(cur["issues"])
        if cur["pending"] or cur.get("skip_remainder"):
            issues.append("INCOMPLETE_READ")
        if not cur["identified"]:
            issues.append("TRACE_UNIDENTIFIED")
        if not cur["models"]:
            issues.append("NO_CURRENT_COUNTER")
        # 计数回退后无法确认接下来的增长是否重放了原有事件，不能让它导致误判超额。
        cur["role"] = "unverified" if "RESET_OR_MISSING" in cur["issues"] else "current"
        traces[tid] = _compact(cur)
    body = dict(binding=binding, at=at.isoformat(), traces=traces)
    result = _result(traces, parents, issues, used, dict(body, digest=digest(body)))
    if reserve and result["status"] == "OBSERVED":
        result["recent_main_tokens"] = traces[root].get("recent_main_tokens", [])
        if native:
            result["last_was_wait"] = traces[root].get("last_was_wait") is True
    return result
