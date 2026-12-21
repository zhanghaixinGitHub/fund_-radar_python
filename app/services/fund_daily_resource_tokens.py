"""只按调度、重跑票据和父子关系找用量来源，不保存标题、正文和路径。"""

import re
from collections import defaultdict, deque
from contextlib import closing
from datetime import datetime, time, timedelta

from app.services.fund_daily_run_audit import CODES, ZONE, _reader

LIMIT = 256
ID = re.compile(r"[a-zA-Z0-9-]{8,80}")


def _valid(tid):
    return isinstance(tid, str) and bool(ID.fullmatch(tid))


def _roots(home, lo, hi, manual, since, previous, carry, issues):
    # 同线程多份完全相同的派发只算一次。不同派发共用线程、无法划界时单列。
    with closing(_reader(home / "sqlite/codex.db")) as db:
        rows = db.execute(
            "SELECT DISTINCT automation_id,thread_id,created_at FROM automation_runs "
            "WHERE created_at>=? AND created_at<? AND automation_id IN (?,?,?) ORDER BY created_at DESC LIMIT ?",
            ((lo - 86400) * 1000, hi * 1000, *sorted(CODES), LIMIT + 1),
        ).fetchall()
    if len(rows) > LIMIT:
        issues.append("DISPATCH_LIMIT")
    required, scheduled = set(), {}
    for code, tid, stamp in rows[:LIMIT]:
        if not _valid(tid):
            issues.append("DISPATCH_ID_MISSING")
            continue
        if stamp >= lo * 1000:
            required.add(tid)
        if tid in scheduled:
            issues.append("AMBIGUOUS_DISPATCH")
            code = None
        scheduled[tid] = code

    reruns = {}
    # 跨日只继承可核对的绑定。不因票据被下一轮覆盖，把重跑尾段当成其他操作。
    for cursors in (carry, previous):
        for tid, cur in cursors.items():
            if not _valid(tid) or cur.get("thread") != tid:
                continue
            code = cur.get("code")
            split = cur.get("split") or {}
            if cur.get("role") == "scheduled" and cur.get("root") == tid and code in CODES:
                # 历史派发记录可能先于重跑被归档。保留已对账的原调度，不覆盖新的冲突证据。
                if tid in scheduled and scheduled[tid] != code:
                    issues.append("AMBIGUOUS_DISPATCH")
                    scheduled[tid] = None
                else:
                    scheduled[tid] = code
            if cur.get("role") == "manual" and cur.get("root") == tid and code in CODES:
                reruns[tid] = code, split.get("since")
            elif split.get("role") == "manual" and split.get("root") == tid and split.get("code") in CODES:
                reruns[tid] = split["code"], split.get("since")
    for tid, code in manual.items():
        if not _valid(tid) or code not in CODES:
            issues.append("INVALID_MANUAL_BINDING")
            continue
        required.add(tid)
        start = since.get(tid) or reruns.get(tid, (None, None))[1]
        if start is not None:
            try:
                at = datetime.fromisoformat(start)
                if not at.tzinfo:
                    raise ValueError
                start = at.astimezone(ZONE).isoformat()
            except (TypeError, ValueError, OverflowError):
                issues.append("INVALID_MANUAL_TIME")
                code, start = None, None
        reruns[tid] = code, start
    return scheduled, reruns, required


def _tree(db, roots, issues):
    """先完成有界的父子查重，再确定归属。多父冲突不取决于数据库返回顺序。"""
    if len(roots) > LIMIT:
        issues.append("THREAD_LIMIT")
    queue = deque(sorted(roots)[:LIMIT])
    parents = {tid: set() for tid in queue}
    while queue:
        tid = queue.popleft()
        rows = db.execute(
            "SELECT DISTINCT child_thread_id FROM thread_spawn_edges WHERE parent_thread_id=? "
            "ORDER BY child_thread_id LIMIT ?",
            (tid, LIMIT + 1),
        )
        for (child,) in rows:
            if not _valid(child):
                issues.append("INVALID_CHILD_ID")
                continue
            if child not in parents:
                if len(parents) >= LIMIT:
                    issues.append("THREAD_LIMIT")
                    continue
                parents[child] = set()
                queue.append(child)
            parents[child].add(tid)
    return parents


def _bindings(parents, scheduled, reruns, issues):
    resolved = {}

    def attribution(tid, chain):
        if tid in resolved:
            return resolved[tid]
        parent_ids = parents[tid]
        if tid in chain or len(parent_ids) > 1 or (tid in scheduled and parent_ids):
            issues.append("AMBIGUOUS_CHILD")
            resolved[tid] = tid, None, "unknown", None
            return resolved[tid]
        split = None
        if parent_ids:
            parent = next(iter(parent_ids))
            root, code, role, inherited = attribution(parent, chain | {tid})
            role = _child_role(role)
            if inherited:
                split = dict(inherited, role=_child_role(inherited["role"]))
        elif tid in scheduled:
            code = scheduled[tid]
            root, role = tid, "scheduled" if code else "unknown"
        else:
            code, start = reruns[tid]
            root, role = tid, "manual" if code else "unknown"
            if start:
                # 独立票据可能开在已有普通对话中，开启前的操作不能归给重跑。
                split = dict(since=start, before=True, role="unknown", root=tid, code=None)
        if tid in reruns and (tid in scheduled or parent_ids):
            rerun_code, start = reruns[tid]
            if split or not start or not rerun_code:
                issues.append("AMBIGUOUS_MANUAL_BOUNDARY")
                split = dict(since=None, before=False, role="unknown", root=tid, code=None)
            else:
                split = dict(since=start, before=False, role="manual", root=tid, code=rerun_code)
        resolved[tid] = root, code, role, split
        return resolved[tid]

    for tid in parents:
        attribution(tid, set())
    return resolved


def _child_role(role):
    if role == "unknown":
        return "unknown"
    return "manual_child" if role.startswith("manual") else "child"


def sources(home, day, manual, manual_since, previous, carry, include_other, issues):
    start = datetime.combine(day, time.min, ZONE)
    lo, hi = int(start.timestamp()), int((start + timedelta(days=1)).timestamp())
    scheduled, reruns, required = _roots(home, lo, hi, manual, manual_since, previous, carry, issues)
    stores = [p for p in home.glob("state_*.sqlite") if p.stem[6:].isdigit()]
    if not stores:
        raise ValueError("STATE_MISSING")
    with closing(_reader(max(stores, key=lambda p: int(p.stem[6:])))) as db:
        parents = _tree(db, scheduled.keys() | reruns.keys(), issues)
        for tid, (root, code, role, split) in _bindings(parents, scheduled, reruns, issues).items():
            row = db.execute("SELECT rollout_path,created_at,updated_at FROM threads WHERE id=?", (tid,)).fetchone()
            if row and (tid in required or row[1] < hi and row[2] >= lo):
                parent = next(iter(parents[tid])) if len(parents[tid]) == 1 else None
                yield tid, root, code, role, row[0], split, parent
            elif not row and tid in required:
                issues.append(f"{code}/TRACE_NOT_FOUND")
            elif not row and tid != root:
                issues.append(f"{code}/CHILD_UNKNOWN")
        if include_other:
            other = db.execute(
                "SELECT id,rollout_path FROM threads WHERE updated_at>=? AND created_at<? ORDER BY id LIMIT ?",
                (lo, hi, LIMIT + 1),
            ).fetchall()
            if len(other) > LIMIT:
                issues.append("OTHER_LIMIT")
            for tid, path in other[:LIMIT]:
                if tid not in parents and _valid(tid):
                    yield tid, tid, None, "other", path, None, None


def _included(tid, parents, traces, *, split):
    """只认父级本次计数明确声明的汇总关系。没有依据时不按数值相同推断。"""
    seen = set()
    while (parent := parents.get(tid)) and parent not in seen:
        seen.add(parent)
        source = traces.get(parent, {})
        if split:
            source = source.get("split") or {}
        claim = source.get("included_children", [])
        if claim == "all" or tid in claim:
            return True
        tid = parent
    return False


def segments(traces, parents):
    """输出按用途拆开的统计视图。外层仍为原调度段，供分环节和跨日统计使用。"""
    for tid, cur in traces.items():
        if _included(tid, parents, traces, split=False):
            cur["role"] = "included_child"
        yield cur
        if cur.get("split"):
            if _included(tid, parents, traces, split=True):
                cur["split"]["role"] = "included_child"
            yield cur["split"]


def run_groups(items, totals):
    grouped = defaultdict(list)
    for cur in items:
        if cur["role"] in {"scheduled", "child", "manual", "manual_child"}:
            kind = "manual" if cur["role"].startswith("manual") else "scheduled"
            grouped[kind, cur["root"]].append(cur)
    return {
        f"{kind}/{root}": dict(root=root, code=rows[0]["code"], role=kind,
                              main=totals(c for c in rows if c["role"] == kind), combined=totals(rows))
        for (kind, root), rows in grouped.items()
    }
