"""按一次冻结的实际发布动作计量。临时硬链接、复用命中和新增实体分开记。"""

from collections import Counter
from contextlib import contextmanager
from contextvars import ContextVar
from hashlib import sha256
from time import perf_counter_ns

from app.services.direction_1d_protocol import canonical
from app.services.fund_daily_storage import _allocation

_current = ContextVar("daily_shared_measurement", default=None)


class Measurement:
    def __init__(self):
        self.counts = Counter()
        self.objects = set()
        self.temporary = {}
        self.timing = Counter()
        self.issues = set()

    @contextmanager
    def track(self, operation="write"):
        start = perf_counter_ns()
        token = _current.set(self)
        try:
            yield
        finally:
            _current.reset(token)
            self.timing[operation] += perf_counter_ns() - start

    def summary(self):
        values = {k: self.counts[k] for k in (
            "objects_created", "object_hits", "references_created", "reference_hits", "full_created", "full_hits",
            "object_bytes", "reference_bytes", "full_bytes", "full_baseline_bytes", "allocated_bytes",
            "temporary_peak_bytes", "temporary_peak_allocated", "temporary_writes", "temporary_write_bytes",
        )}
        values["unique_objects"] = len(self.objects)
        values["published_bytes"] = sum(values[k] for k in ("object_bytes", "reference_bytes", "full_bytes"))
        values["avoided_logical_bytes"] = values["full_baseline_bytes"] - values["published_bytes"]
        if self.temporary:
            self.issues.add("TEMPORARY_UNFINISHED")
        if "ALLOCATION_UNAVAILABLE" in self.issues:
            values["allocated_bytes"] = None
        if "TEMPORARY_ALLOCATION_UNAVAILABLE" in self.issues:
            values["temporary_peak_allocated"] = None
        return dict(values, issues=sorted(self.issues),
                    **{k + "_ms": round(v / 1_000_000, 3) for k, v in self.timing.items()})


def _physical(path, current, error):
    try:
        return _allocation(path, path.stat())
    except (FileNotFoundError, PermissionError):
        current.issues.add(error)
        return 0


def staged(path, size):
    if (m := _current.get()) is None:
        return
    m.temporary[path] = (size, _physical(path, m, "TEMPORARY_ALLOCATION_UNAVAILABLE"))
    m.counts.update(temporary_writes=1, temporary_write_bytes=size)
    for i, key in enumerate(("temporary_peak_bytes", "temporary_peak_allocated")):
        m.counts[key] = max(m.counts[key], sum(row[i] for row in m.temporary.values()))


def unstaged(path):
    if (m := _current.get()) is not None:
        m.temporary.pop(path, None)


def object_done(path, identity, size, *, created):
    if (m := _current.get()) is None:
        return
    m.objects.add(identity)
    if created:
        m.counts.update(objects_created=1, object_bytes=size,
                        allocated_bytes=_physical(path, m, "ALLOCATION_UNAVAILABLE"))
    else:
        m.counts["object_hits"] += 1


def packet_done(path, packet, *, created, full=False):
    if (m := _current.get()) is None:
        return
    if not created:
        # 原整包写法同样会跳过已发布周期，重读绝不能重复申报节省量。
        m.counts["full_hits" if full else "reference_hits"] += 1
        return
    # 原整包封套的字节数按同一规范序列化，既不另写整包，也不拿业务摘要冒充文件摘要。
    raw = canonical(packet).encode("utf-8")
    overhead = len(canonical({"hash": sha256(raw).hexdigest(), "payload": None}).encode("utf-8")) - 4
    m.counts["full_baseline_bytes"] += len(raw) + overhead
    from app.services.material_file_access import physical_path

    final = physical_path(path)
    m.counts["allocated_bytes"] += _physical(final, m, "ALLOCATION_UNAVAILABLE")
    m.counts["full_created" if full else "references_created"] += 1
    m.counts["full_bytes" if full else "reference_bytes"] += final.stat().st_size
