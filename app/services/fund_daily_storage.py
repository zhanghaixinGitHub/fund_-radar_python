"""有限范围的文件元数据抽样。逻辑长度、分配空间、整盘空闲三种数值不相加。"""

import ctypes
import os
import shutil
import stat
from collections import Counter
from datetime import timedelta
from functools import cache
from pathlib import Path

from app.services.fund_daily_quality import CODES

MAX_ENTRIES = 3500
MIB = 1024 * 1024


class _StandardInfo(ctypes.Structure):
    _fields_ = [("allocation", ctypes.c_longlong), ("eof", ctypes.c_longlong),
                ("links", ctypes.c_uint32), ("delete", ctypes.c_ubyte), ("directory", ctypes.c_ubyte)]


@cache
def _file_api():
    # 只请求元数据，共享读写和删除。不能用四舍五入的逻辑大小猜测 NTFS 分配字节。
    from ctypes import wintypes as w

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    create = kernel.CreateFileW
    create.argtypes = [w.LPCWSTR, w.DWORD, w.DWORD, w.LPVOID, w.DWORD, w.DWORD, w.HANDLE]
    create.restype = w.HANDLE
    get_info = kernel.GetFileInformationByHandleEx
    get_info.argtypes = [w.HANDLE, ctypes.c_int, w.LPVOID, w.DWORD]
    kernel.CloseHandle.argtypes = [w.HANDLE]
    return create, get_info, kernel.CloseHandle, w.HANDLE(-1).value


def _allocation(path, info):
    if os.name != "nt":
        return info.st_blocks * 512
    if getattr(info, "st_file_attributes", 0) & (stat.FILE_ATTRIBUTE_SPARSE_FILE | stat.FILE_ATTRIBUTE_COMPRESSED):
        # 稀疏虚拟盘与压缩文件只记实际占用。低 32 位全为 1 也可能是合法结果。
        size = ctypes.WinDLL("kernel32", use_last_error=True).GetCompressedFileSizeW
        size.argtypes = [ctypes.c_wchar_p, ctypes.POINTER(ctypes.c_uint32)]
        size.restype = ctypes.c_uint32
        high = ctypes.c_uint32()
        ctypes.set_last_error(0)
        low = size(str(path), ctypes.byref(high))
        if low == 0xFFFFFFFF and ctypes.get_last_error():
            raise ctypes.WinError(ctypes.get_last_error())
        return (high.value << 32) + low
    create, get_info, close, invalid = _file_api()
    handle = create(str(path), 0, 7, None, 3, 0x00200000, None)
    if handle == invalid:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        result = _StandardInfo()
        if not get_info(handle, 1, ctypes.byref(result), ctypes.sizeof(result)):
            raise ctypes.WinError(ctypes.get_last_error())
        return result.allocation
    finally:
        close(handle)


def _category(scope, entry):
    if scope == "runtime":
        return "java" if entry.suffix.lower() == ".jar" else "runtime_logs"
    if entry.name == "input.json":
        return "inputs"
    if "originals" in entry.parts or entry.suffix.lower() in {".pdf", ".xlsx", ".docx"}:
        return "originals"
    if entry.suffix.lower() in {".log", ".stderr", ".stdout"}:
        return "logs"
    if entry.name in ("result.json", "output.json") or "analysis" in entry.parts:
        return "results"
    return "other_run_files"


def inventory(roots, *, limit=MAX_ENTRIES, allocated=_allocation, seen=None):
    """按物理文件标识去重。只遍历指定批次和运行目录，遇链接或超限标记采样不全。"""
    seen, issues, buckets = set() if seen is None else seen, set(), {}
    visited = 0
    for scope, root in roots.items():
        root = Path(os.path.abspath(root))
        if os.name == "nt" and not str(root).startswith("\\\\?\\"):
            root = Path("\\\\?\\" + str(root))
        if root.is_symlink() or root.is_junction():
            issues.add("LINK_SKIPPED")
            continue
        if not root.exists():
            continue
        queue = [root]
        while queue:
            folder = queue.pop()
            with os.scandir(folder) as entries:
                for e in entries:
                    visited += 1
                    if visited > limit:
                        issues.add("ENTRY_LIMIT")
                        break
                    info = os.stat(e.path, follow_symlinks=False)
                    if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400:
                        issues.add("LINK_SKIPPED")
                        continue
                    path = Path(e.path)
                    if stat.S_ISDIR(info.st_mode):
                        queue.append(path)
                        continue
                    if not stat.S_ISREG(info.st_mode):
                        continue
                    key = info.st_dev, info.st_ino
                    if not info.st_ino:
                        issues.add("FILE_ID_UNKNOWN")
                        continue
                    if key in seen:
                        continue
                    seen.add(key)
                    bucket = buckets.setdefault(scope, {}).setdefault(_category(scope, path), Counter())
                    bucket.update(files=1, logical=info.st_size)
                    try:
                        bucket["allocated"] += allocated(path, info)
                    except (FileNotFoundError, PermissionError):
                        issues.add("ALLOCATION_UNKNOWN")
            if visited > limit:
                break
        if visited > limit:
            break
    return {"buckets": buckets, "issues": sorted(issues), "scope": sorted(roots),
            "allocated": None if issues else sum(c["allocated"] for row in buckets.values() for c in row.values())}


def snapshot(project, at, *, prior=None, sessions=None, reruns=None):
    from app.services.fund_daily_resource_files import expand
    from app.services.fund_daily_resource_files import roots as extra_roots

    local = project / ".local-runs"
    roots = {code: local / f"daily-prediction-{at:%Y%m%d}-fund-{code}" for code in sorted(CODES)}
    roots["runtime"] = local / "workspace-runtime"
    roots.update(reruns or {})
    seen = set()
    try:
        data = inventory(roots, seen=seen)
    except (FileNotFoundError, PermissionError) as error:
        data = {"issues": [type(error).__name__], "buckets": {}, "scope": sorted(roots), "allocated": None}
    # 扩展区超限不应抹去单独点清的业务批次和启动包。两种范围绝不互相代替。
    data["core_allocated"] = data["allocated"]
    policy = "selected-v5"
    cached = prior if prior and prior.get("scope", [])[:1] == [policy] else {}
    extra = expand(project, at, cached, seen, sessions or {})
    data["buckets"].update(extra.pop("buckets"))
    data["issues"].extend(extra.pop("issues"))
    data.update(extra)
    data["scope"] = [policy, *sorted(roots), *sorted(extra_roots(project))]
    data["allocated"] = None if data["issues"] else sum(
        c["allocated"] for row in data["buckets"].values() for c in row.values()
    )
    # 只对确实为空的次日批次建立零起点。按当日筛选的对象不可跨日直接作差。
    tomorrow = at.date() + timedelta(days=1)
    checked_empty = True
    for code in sorted(CODES):
        path = local / f"daily-prediction-{tomorrow:%Y%m%d}-fund-{code}"
        try:
            path.lstat()
        except FileNotFoundError:
            continue
        checked_empty = False
        break
    if checked_empty and data["core_allocated"] is not None and not reruns:
        data["next_scope"] = {
            "scope_day": str(tomorrow), "scope": data["scope"],
            "allocated": sum(row["allocated"] for row in data["buckets"].get("runtime", {}).values()),
            "runtime_only": True,
        }
    free = shutil.disk_usage(project).free
    return {**data, "free": free, "drive": project.drive, "at": at.isoformat(), "scope_day": str(at.date())}


def _sizes(point):
    return {name: sum(b["allocated"] for b in group.values()) for name, group in point.get("buckets", {}).items()}


def difference(first, end):
    result = {"from": None, "to": end.get("at"), "drive_net": None, "sample_net": None,
              "sessions_net": None, "accounted_net": None, "unassigned": None, "by_scope": {}, "issues": []}
    if (not first or first.get("drive") != end.get("drive") or not first.get("at") or not end.get("at")
            or first["at"] >= end["at"] or any(type(p.get("free")) is not int for p in (first, end))):
        result["issues"].append("ENDPOINT_MISSING_OR_CHANGED")
        return result
    result.update({"from": first["at"], "drive_net": first["free"] - end["free"]})
    overnight = first["scope_day"] != end["scope_day"]
    if overnight:
        first = first.get("next_scope") or {}
    core_only = overnight and first.get("runtime_only")
    size = end.get("core_allocated", end.get("allocated")) if core_only else end.get("allocated")
    if (first.get("scope_day") != end["scope_day"] or first.get("scope") != end["scope"]
            or first.get("allocated") is None or size is None):
        result["issues"].append("SCOPE_INCOMPARABLE")
        return result
    if core_only:
        # 昨晚已核过今日批次目录为空，只与相同的启动包、日志和今日三批次比较。
        size = sum(v for k, v in _sizes(end).items() if k in CODES or k == "runtime")
    else:
        size = end["allocated"]
        a, b = _sizes(first), _sizes(end)
        result["by_scope"] = {k: b.get(k, 0) - a.get(k, 0) for k in sorted(a.keys() | b.keys())}
    result["sample_net"] = size - first["allocated"]
    if not overnight and ("sessions" in first or "sessions" in end):
        if (first.get("session_scope") == end.get("session_scope") and first.get("sessions") is not None
                and end.get("sessions") is not None and first.get("session_scope")):
            result["sessions_net"] = end["sessions"]["allocated"] - first["sessions"]["allocated"]
        elif first.get("session_scope") or end.get("session_scope"):
            result["issues"].append("SESSION_SCOPE_INCOMPARABLE")
    result["accounted_net"] = result["sample_net"] + (result["sessions_net"] or 0)
    result["unassigned"] = result["drive_net"] - result["accounted_net"]
    return result


def sample_window(prior, disk):
    """原首点始终保留。首点有缺测时，另从首个完整同口径样本算区间，不反推早段。"""
    point = {k: v for k, v in disk.items() if k != "index"}
    first = prior.get("first") or point
    start = prior.get("comparable_first", first)
    if start.get("allocated") is None or start["scope"] != disk["scope"]:
        start = point if disk["allocated"] is not None else first
    delta = difference(start, disk)
    extra = {}
    if start is not first:
        extra["comparable_first"] = start
        extra["before_comparable"] = difference(first, start)
    return first, delta, extra
