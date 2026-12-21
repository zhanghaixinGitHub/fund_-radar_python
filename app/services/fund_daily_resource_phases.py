"""把分钟计数与同轮业务回执对时。只描述发生区间，不猜测每次模型调用的用途。"""

from bisect import bisect_right
from collections import Counter
from datetime import datetime, timedelta
from pathlib import Path

from app.services.fund_daily_budget import runtime_deadline
from app.services.fund_daily_commander import identity
from app.services.fund_daily_usage import CODES, ZONE, totals
from app.services.fund_exposure_common import read

_ACTIONS = {"DISPATCH": "派发后", "CHECKPOINT": "检查点后", "ACCEPT": "接收后", "FINISH": "收尾后"}
_LABELS = {"observe": "仅观察", "enforce": "执行"}
_MAX_RECORD = 1024 * 1024


def _small(path):
    if not path.is_file():
        return {}
    if path.is_symlink() or path.stat().st_size > _MAX_RECORD:
        raise ValueError("UNSUPPORTED_MARKER")
    return read(path)


def _time(stamp):
    at = datetime.fromisoformat(stamp)
    if at.tzinfo is None:
        raise ValueError("MISSING_MARKER_ZONE")
    return at.astimezone(ZONE)


def _markers(gate, code, day, roots):
    base = gate / "funds" / code
    ticket = _small(base / "armed.json")
    root = ticket.get("thread_id")
    binding = ticket.get("identity") or {}
    if (root not in roots or ticket.get("fund_code") != code or ticket.get("day") != day
            or binding.get("day") != day or binding.get("scope") != [code] or not binding.get("job_id")
            or ticket.get("independent_rerun")):
        return {}
    directory = Path(ticket["run_dir"]).resolve()
    if (directory.parent != gate.parent.resolve()
            or directory.name != f"daily-prediction-{day.replace('-', '')}-fund-{code}"):
        return {}
    opened = _time(ticket["armed_at"])
    ends = [runtime_deadline(ticket)]
    for value in (binding["window"].get("deadline_at"), ticket.get("accepted_at"),
                  ticket.get("skipped_at"), ticket.get("paused_at")):
        if value:
            ends.append(_time(value))
    end = min(ends)
    if opened >= end or str(opened.date()) != day:
        return {}
    marks = [(opened, "开启后")]
    state = _small(directory / "run.json")
    if state and identity(state) == binding and state.get("created_at"):
        marks.append((_time(state["created_at"]), "建批后"))
    control = _small(directory / "commander.json")
    if control.get("identity") == binding:
        for event in control.get("events", []):
            action = event.get("action")
            if action in _ACTIONS and event.get("fund_code") == code:
                marks.append((_time(event["at"]), _ACTIONS[action]))
    marks = sorted((stamp, label) for stamp, label in marks if opened <= stamp < end)
    marks.append((end, "到时或结束后"))
    stop = _small(base / "last-stop-check.json")
    segment = {}
    if stop.get("thread_id") == root and stop.get("checked_at") and _time(stop["checked_at"]) >= opened:
        step = stop.get("continuation") or stop.get("previous_segment") or {}
        counts = step.get("counts") or {}
        if step.get("mode") in _LABELS and all(
            type(counts.get(k)) is int and counts[k] >= 0 for k in ("NO_PROGRESS", "WAIT", "CONTINUE")
        ):
            segment = {"mode": _LABELS[step["mode"]], **{k: counts[k] for k in ("NO_PROGRESS", "WAIT", "CONTINUE")}}
    return {root: (marks, segment)}


def _buckets(thread, marks):
    counts = Counter()
    boundaries = [stamp for stamp, _ in marks]
    labels = ["开启前", *(label for _, label in marks)]
    for minute, (amount, _events, first, last) in thread.get("minutes", {}).items():
        start = datetime.fromisoformat(thread["day"] + "T" + minute).replace(tzinfo=ZONE)
        left = bisect_right(boundaries, start + timedelta(milliseconds=first))
        right = bisect_right(boundaries, start + timedelta(milliseconds=last))
        counts[labels[left] if left == right else "跨环节待分"] += amount
    return counts


def phase_usage(gate, usage):
    result = {}
    for code in sorted(CODES):
        threads = [t for t in usage["threads"].values() if t["code"] == code and t["role"] in ("scheduled", "child")]
        if not threads:
            continue
        try:
            markers = _markers(gate, code, usage["day"], {t["root"] for t in threads})
        except (ValueError, KeyError, TypeError, AttributeError, OverflowError):
            markers = {}
        counts = Counter()
        segment = {}
        for t in threads:
            if t["root"] in markers:
                marks, segment = markers[t["root"]]
                counts.update(_buckets(t, marks))
        unknown = totals(threads)["total_tokens"] - sum(counts.values())
        if unknown < 0:
            raise ValueError("PHASE_COUNTER_MISMATCH")
        if unknown:
            counts["未能归属"] = unknown
        result[code] = {"tokens": dict(counts), "continuation": segment}
    return result
