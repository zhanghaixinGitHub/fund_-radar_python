"""对追加式共享区按日期查变。只缓存文件身份和计数，不读原件，不遍历历史批次。"""

import os
import stat
from pathlib import Path

from app.services.fund_daily_storage import _allocation

# 每个散列目录保留固定 00 样本，再核对今天新增的各前缀对象。总量只代表选区。
SHARDS = {"originals": "原件下载回执", "shared": "共享输入及资料包",
          "derived": "共享派生对象", "migrated": "迁移原件"}
LABELS = {**SHARDS, "raw": "业务原件", "versions": "资料清单版本",
          "parse": "文档解析缓存", "cache": "项目检查缓存", "temporary": "开发及测试暂存",
          "tests": "测试暂存", "logs": "资料运行日志", "frontend": "前端构建缓存",
          "runtime": "启动包及运行日志", "sessions": "已绑定的会话文件"}
MAX_NAMES = 16000
MAX_FILES = 4000


def roots(project):
    local = project / ".local-runs"
    exposure = local / "fund-exposure-002112"
    return {"shared": local / "daily-shared-inputs", "derived": local / "shared-extraction",
            "raw": exposure / "raw", "originals": exposure / "original-downloads",
            "migrated": project.parent / "04-SourceFile/originals",
            "versions": local / "daily-recovery/versions",
            "temporary": local / "dev-cache/tmp", "tests": project / ".test-tmp",
            "parse": local / "document-parse-cache", "cache": local / "dev-cache/ruff",
            "frontend": project.parent / "01-vue/node_modules/.vite",
            "logs": local / "materials-runtime"}


def _linked(info):
    return stat.S_ISLNK(info.st_mode) or bool(getattr(info, "st_file_attributes", 0) & 0x400)


def _extended(path):
    path = Path(os.path.abspath(path))
    return Path("\\\\?\\" + str(path)) if os.name == "nt" and not str(path).startswith("\\\\?\\") else path


def _born(info):
    return getattr(info, "st_birthtime_ns", info.st_ctime_ns)


class Scan:
    def __init__(self, at, prior, seen):
        self.start = int(at.replace(hour=0, minute=0, second=0, microsecond=0).timestamp()) * 10**9
        self.day = str(at.date())
        self.seen = seen
        self.prior = prior.get("index", {}) if prior.get("scope_day") == self.day else {}
        self.index = {}
        self.issues = set()
        self.names = self.files = self.reused = self.links = 0

    def entries(self, folder):
        with os.scandir(folder) as iterator:
            for entry in iterator:
                if self.names >= MAX_NAMES:
                    raise ValueError("ENTRY_LIMIT")
                self.names += 1
                info = entry.stat(follow_symlinks=False)
                if _linked(info):
                    raise ValueError("LINK_SKIPPED")
                yield Path(entry.path), info

    def file(self, path):
        if self.files >= MAX_FILES:
            raise ValueError("FILE_LIMIT")
        self.files += 1
        # Windows 下 DirEntry.stat 不一定有文件编号，必须再次取实体身份。
        info = path.lstat()
        if _linked(info) or not stat.S_ISREG(info.st_mode) or not info.st_ino:
            raise ValueError("FILE_ID_UNKNOWN")
        return [info.st_dev, info.st_ino, info.st_size, _allocation(path, info)]

    def append_only(self, scope, folder, prefix):
        # 仅用于同版不可变对象。当天有目录项变动时重查该分片，缓存不跨日。
        info = folder.lstat()
        if _linked(info) or not stat.S_ISDIR(info.st_mode):
            raise ValueError("UNSAFE_SHARD")
        key = scope + "/" + prefix
        stamp = [info.st_dev, info.st_ino, info.st_mtime_ns]
        cached = self.prior.get(key)
        if info.st_ino and cached and cached[0] == stamp:
            self.reused += 1
            self.index[key] = cached
            return cached[1]
        rows = []
        for path, meta in self.entries(folder):
            if not stat.S_ISREG(meta.st_mode):
                raise ValueError("UNEXPECTED_OBJECT")
            if prefix == "00" or (not prefix and path.name.startswith("00")) or _born(meta) >= self.start:
                rows.append(self.file(path))
        if folder.lstat().st_mtime_ns != stamp[2]:
            raise ValueError("CHANGED_WHILE_SAMPLING")
        self.index[key] = [stamp, rows]
        return rows

    def walk(self, scope, root):
        if scope in SHARDS:
            for folder, meta in self.entries(root):
                if (not stat.S_ISDIR(meta.st_mode) or len(folder.name) != 2
                        or any(c not in "0123456789abcdef" for c in folder.name)):
                    raise ValueError("UNEXPECTED_SHARD")
                if folder.name == "00" or max(meta.st_mtime_ns, _born(meta)) >= self.start:
                    yield from self.append_only(scope, folder, folder.name)
        elif scope in ("raw", "versions"):
            yield from self.append_only(scope, root, "")
        else:
            queue = [root]
            while queue:
                folder = queue.pop()
                for path, meta in self.entries(folder):
                    if scope in ("temporary", "tests") and folder == root and _born(meta) < self.start:
                        continue
                    if stat.S_ISDIR(meta.st_mode):
                        queue.append(path)
                    elif stat.S_ISREG(meta.st_mode):
                        yield self.file(path)

    def count(self, rows):
        result = {"files": 0, "logical": 0, "allocated": 0}
        for device, ino, size, physical in rows:
            key = device, ino
            if key in self.seen:
                self.links += 1
                continue
            self.seen.add(key)
            result["files"] += 1
            result["logical"] += size
            result["allocated"] += physical
        return result


def expand(project, at, prior, seen, sessions):
    scan = Scan(at, prior, seen)
    buckets, unavailable = {}, []
    for scope, root in roots(project).items():
        try:
            if root.parent.resolve() != root.parent.absolute() or root.drive.casefold() != project.drive.casefold():
                raise ValueError("LINK_SKIPPED")
            path = _extended(root)
            try:
                meta = path.lstat()
            except FileNotFoundError:
                unavailable.append(scope)
                continue
            if _linked(meta) or not stat.S_ISDIR(meta.st_mode):
                raise ValueError("LINK_SKIPPED")
            buckets[scope] = {scope: scan.count(scan.walk(scope, path))}
        except (ValueError, FileNotFoundError, PermissionError) as error:
            reason = str(error) if isinstance(error, ValueError) else type(error).__name__
            scan.issues.add(f"{scope}/{reason}")
    # 会话文件的范围随关联而变。变更后只给当前存量，不把新增关联的历史存量当作增长。
    try:
        if any(p.drive.casefold() != project.drive.casefold() for p in sessions.values()):
            raise ValueError("OTHER_DRIVE")
        sessions_size = scan.count(scan.file(_extended(p)) for p in sessions.values())
    except (ValueError, FileNotFoundError, PermissionError) as error:
        sessions_size = None
        scan.issues.add("sessions/" + (str(error) if isinstance(error, ValueError) else type(error).__name__))
    return {"buckets": buckets, "absent": sorted(unavailable), "issues": sorted(scan.issues),
            "index": scan.index, "entries_checked": scan.names, "files_checked": scan.files,
            "reused_partitions": scan.reused, "duplicate_links": scan.links,
            "sessions": sessions_size, "session_scope": sorted(sessions)}
