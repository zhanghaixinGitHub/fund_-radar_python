"""在独立目录验证每日批次的共享资料与历史差量。只打开原轮文件读取。"""

import argparse
import hashlib
import json
import os
import sqlite3
from collections import Counter, OrderedDict
from contextlib import closing
from datetime import datetime
from functools import lru_cache
from pathlib import Path

from app.services.direction_1d_protocol import ZONE, canonical, digest
from app.services.fund_daily_commander import HORIZONS, business_result
from app.services.prediction_trial_v2 import storage_check

LOCAL = Path(__file__).resolve().parents[1] / ".local-runs"
CHECKPOINT_INTERVAL = 24
STATE_HISTORY = {
    "advice-status.json", "business-status.json", "commander-next.json", "commander.json", "materials-status.json",
    "monthly-compilation-status.json", "ratings-status.json", "run.json", "source-rechecks.json",
    "supplement-execution.json", "supplement-tasks.json",
}


def packed(value):
    return canonical(value).encode("utf-8")


def checksum(raw):
    return hashlib.sha256(raw).digest()


def inventory(root):
    files = {}

    def stop(error):
        raise error

    for directory, subdirs, names in os.walk(root, onerror=stop):
        folder = Path(directory)
        for name in subdirs + names:
            path = folder / name
            if path.is_symlink() or path.is_junction():
                raise ValueError(f"验证范围内有链接路径：{path.relative_to(root)}")
        for name in names:
            path = folder / name
            stat = path.stat()
            files[path.relative_to(root).as_posix()] = (stat.st_size, stat.st_mtime_ns)
    return files


class Writer:
    def __init__(self, stream, index):
        self.stream, self.index = stream, index
        self.objects = {}
        self.exact_files = {}
        self.prepared_data = {}
        self.versions = {}
        self.stats = Counter()

    def put(self, kind, raw):
        key = (kind, checksum(raw))
        if key in self.objects:
            return self.objects[key]
        number = len(self.objects) + 1
        self.objects[key] = number
        self.index.execute("INSERT INTO objects VALUES (?, ?, ?, ?, ?)",
                           (number, kind, self.stream.tell(), len(raw), key[1]))
        self.stream.write(raw)
        return number

    def tree(self, value, depth=0):
        if isinstance(value, dict) and {"documents", "facts", "nav", "companies"} <= value.keys():
            # 各周期的外层字段不同；共同资料按内容计算同一个身份，内部结构也从同一层开始。
            key = checksum(packed(value))
            if key not in self.prepared_data:
                self.prepared_data[key] = self.mapping(value, 3)
            else:
                self.stats["prepared_data_reuses"] += 1
            return self.prepared_data[key]
        # 大正文、列表条目和下一级字段独立保存，给不同预测周期和补件版本共用。
        if isinstance(value, dict) and (depth < 5 or len(value) > 32 or any(
            isinstance(item, (dict, list, str)) and len(item) > (1024 if isinstance(item, str) else 8)
            for item in value.values()
        )):
            return self.mapping(value, depth)
        if isinstance(value, list) and (depth < 5 or len(value) > 8):
            return self.put("list", packed([self.tree(item, depth + 1) for item in value]))
        return self.put("raw", packed(value))

    def mapping(self, value, depth):
        entries = [[key, self.tree(item, depth + 1)] for key, item in sorted(value.items())]
        return self.put("map", packed(entries))

    def delta(self, old, new, path=()):
        if not isinstance(new, (dict, list, float)) and type(old) is type(new) and old == new:
            return
        if isinstance(old, dict) and isinstance(new, dict):
            for key in sorted(old.keys() - new.keys()):
                yield ["delete", [*path, key]]
            for key, value in sorted(new.items()):
                child = (*path, key)
                if key in old:
                    yield from self.delta(old[key], value, child)
                else:
                    yield ["set", child, self.tree(value)]
        elif isinstance(old, list) and isinstance(new, list):
            for index, (before, after) in enumerate(zip(old, new, strict=False)):
                yield from self.delta(before, after, (*path, index))
            if len(new) < len(old):
                yield ["trim", path, len(new)]
            if len(new) > len(old):
                yield ["append", path, [self.tree(item) for item in new[len(old):]]]
        elif packed(old) != packed(new):
            yield ["set", path, self.tree(new)]

    def add(self, path, raw):
        file_hash = checksum(raw)
        if file_hash in self.exact_files:
            obj = self.exact_files[file_hash]
            self.stats["exact_duplicate_files"] += 1
        elif path.endswith(".json") and raw.startswith(b'{"hash":') and raw.endswith(b"}"):
            value = json.loads(raw)
            if set(value) != {"hash", "payload"} or packed(value) != raw:
                obj = self.put("raw", raw)
            elif "/versions/" in f"/{path}" and isinstance(value["payload"], dict) and (
                value["payload"].get("source_file") in STATE_HISTORY
                or path.startswith(("supplement-funds/versions/", "worker-receipts/versions/"))
                and "source_file" in value["payload"]
            ):
                group = (path.rsplit("/", 1)[0], value["payload"]["source_file"])
                previous = self.versions.get(group)
                if previous and previous[2] < CHECKPOINT_INTERVAL:
                    base, old, depth = previous
                    obj = self.put("delta", packed([base, list(self.delta(old, value))]))
                    self.versions[group] = (obj, value, depth + 1)
                    self.stats["delta_files"] += 1
                else:
                    obj = self.tree(value)
                    self.versions[group] = (obj, value, 0)
                    self.stats["delta_checkpoints"] += 1
            else:
                obj = self.tree(value) if len(raw) >= 4096 else self.put("raw", raw)
            self.exact_files[file_hash] = obj
        else:
            obj = self.put("raw", raw)
            self.exact_files[file_hash] = obj
        self.index.execute("INSERT INTO files VALUES (?, ?, ?, ?)", (path, len(raw), file_hash, obj))


class CopyReader:
    def __init__(self, stream, index):
        self.stream, self.index = stream, index
        self.objects = {row[0]: row[1:] for row in index.execute("SELECT * FROM objects")}
        self.history, self.history_bytes = OrderedDict(), 0
        self.small_chunk = lru_cache(maxsize=8192)(self.chunk)

    def chunk(self, number):
        kind, offset, length, expected = self.objects[number]
        self.stream.seek(offset)
        raw = self.stream.read(length)
        if len(raw) != length or checksum(raw) != expected:
            raise OSError(f"副本内容校验失败：{number}")
        return kind, raw

    def render(self, number):
        if number in self.history:
            self.history.move_to_end(number)
            return self.history[number]
        kind, raw = self.small_chunk(number) if self.objects[number][2] <= 16384 else self.chunk(number)
        if kind == "raw":
            return raw
        value = json.loads(raw)
        if kind == "list":
            return b"[" + b",".join(self.render(item) for item in value) + b"]"
        if kind == "map":
            return b"{" + b",".join(packed(key) + b":" + self.render(item) for key, item in value) + b"}"
        if kind == "delta":
            materialized = packed(self.restore_delta(*value))
            self.history[number] = materialized
            self.history_bytes += len(materialized)
            while self.history_bytes > 64_000_000:
                _, discarded = self.history.popitem(last=False)
                self.history_bytes -= len(discarded)
            return materialized
        raise ValueError(f"未知的副本数据类型：{kind}")

    def restore_delta(self, base, changes):
        value = json.loads(self.render(base))
        for op, path, *arguments in changes:
            container = value
            for key in (path[:-1] if op in {"set", "delete"} else path):
                container = container[key]
            if op == "set":
                replacement = json.loads(self.render(arguments[0]))
                if not path:
                    value = replacement
                else:
                    container[path[-1]] = replacement
            elif op == "delete":
                del container[path[-1]]
            elif op == "trim":
                del container[arguments[0]:]
            elif op == "append":
                container.extend(json.loads(self.render(item)) for item in arguments[0])
            else:
                raise ValueError(f"未知的状态变更类型：{op}")
        return value

    def file(self, path, row=None):
        if row is None:
            row = self.index.execute("SELECT size, sha, object_id FROM files WHERE path=?", (path,)).fetchone()
        if row is None:
            raise FileNotFoundError(path)
        length, expected, number = row
        raw = self.render(number)
        if len(raw) != length or checksum(raw) != expected:
            raise OSError(f"原文件与副本读回内容不同：{path}")
        return raw

    def map_field(self, number, name):
        kind, raw = self.chunk(number)
        if kind != "map":
            raise ValueError(f"对象缺少独立的 {name} 引用")
        return dict(json.loads(raw))[name]


def verify_shared_period_inputs(reader):
    groups = {}
    for path, number in reader.index.execute(
        "SELECT path, object_id FROM files WHERE path LIKE 'analysis/%/sources/funds/%/input.json'"
    ):
        parent, period, _ = path.rsplit("/", 2)
        payload = reader.map_field(number, "payload")
        data = reader.map_field(payload, "input")
        if period != "T1":
            data = reader.map_field(data, "data")
        groups.setdefault(parent, {})[period] = data
    complete = 0
    for group in groups.values():
        if set(group) == HORIZONS:
            if len(set(group.values())) != 1:
                raise ValueError("同一资料版本的四个周期未共用保存对象")
            complete += 1
    return complete


def inspect_results(read_file):
    def read(path):
        envelope = json.loads(read_file(path))
        value = envelope["payload"]
        if digest(value) != envelope["hash"]:
            raise ValueError(f"原业务回执校验失败：{path}")
        return value

    state = read("run.json")
    evidence = {name: digest(read(name)) for name in (
        "ratings-status.json", "advice-status.json", "commander-next.json", "prediction-outcomes.json",
    )}
    ratings, advice, horizons = {}, {}, {}
    delivery = Counter()
    counts = Counter()
    for code in state["scope"]:
        report = read(f"fund-business/{code}/business-status.json")
        outcome = business_result(report, state, code)
        if not outcome["receipt_bound"] or {row["horizon"] for row in report["periods"]} != HORIZONS:
            raise ValueError(f"原业务回执与批次不符：{code}")
        for key in ("rating_delivered", "predictions_delivered", "advice_delivered"):
            if outcome[key]:
                delivery[key] += 1
        ratings[code] = report["ratings"]["readback"]
        advice[code] = report["advice"]["items"]
        horizons[code] = report["periods"]
        counts["rated"] += bool(ratings[code])
        counts["advice_read_back"] += any(item.get("read_back") for item in advice[code])
        for row in horizons[code]:
            counts["periods"] += 1
            counts["periods_reviewed"] += bool(row.get("review_complete"))
            if row["horizon"] not in outcome["missing_horizons"]:
                counts[f"direction_{row['horizon']}"] += 1
    return {"holdings": len(state["scope"]), "counts": dict(counts), "delivered": dict(delivery),
            "results_sha256": digest([ratings, advice, horizons, evidence])}


def open_index(path):
    return sqlite3.connect(path.as_uri() + "?mode=ro&immutable=1", uri=True)


def build(source, copy):
    before = datetime.now(ZONE)
    storage_check(before.replace(hour=0, minute=0, second=0, microsecond=0).isoformat())
    files = inventory(source)
    expected = inspect_results(lambda name: (source / name).read_bytes())
    copy.mkdir()
    with (copy / "objects.pack").open("xb") as stream, closing(sqlite3.connect(copy / "index.sqlite3")) as index, index:
        index.executescript("""
            CREATE TABLE objects (id INTEGER PRIMARY KEY, kind TEXT, offset INTEGER, size INTEGER, sha BLOB);
            CREATE TABLE files (path TEXT PRIMARY KEY, size INTEGER, sha BLOB, object_id INTEGER) WITHOUT ROWID;
        """)
        writer = Writer(stream, index)
        last_check = 0
        read_bytes = 0
        # 同名清单按原写入时间排列；基线与后续变动都保留原文件的摘要。
        chronological = sorted(files.items(), key=lambda item: (item[1][1], item[0]))
        for number, (path, (length, modified)) in enumerate(chronological, 1):
            whole = source / path
            raw = whole.read_bytes()
            actual = whole.stat()
            if len(raw) != length or actual.st_mtime_ns != modified or actual.st_size != length:
                raise OSError(f"验证时原文件发生变化：{path}")
            writer.add(path, raw)
            read_bytes += length
            if read_bytes - last_check >= 512_000_000:
                storage_check(before.isoformat())
                last_check = read_bytes
                print(f"已打包 {number}/{len(files)} 个文件，读过 {read_bytes / 1e9:.2f} GB。", flush=True)
        stream.flush()
        os.fsync(stream.fileno())
        stats = {"objects": len(writer.objects), **writer.stats}
    if inventory(source) != files:
        raise OSError("验证时原目录发生变化")
    storage_check(before.isoformat())
    report = {"source": str(source), "file_count": len(files), "original_bytes": read_bytes,
              "expected_results": expected, "storage": stats}
    (copy / "build.json").write_bytes(packed(report))
    return report


def verify(copy):
    report = json.loads((copy / "build.json").read_bytes())
    with (copy / "objects.pack").open("rb") as stream, closing(open_index(copy / "index.sqlite3")) as index:
        if index.execute("PRAGMA integrity_check").fetchone() != ("ok",):
            raise OSError("副本索引校验失败")
        reader = CopyReader(stream, index)
        observed = inspect_results(reader.file)
        if observed != report["expected_results"]:
            raise ValueError("副本业务结果与原回执不一致")
        period_groups = verify_shared_period_inputs(reader)
        count, checked_bytes = 0, 0
        for name, length, expected, number in index.execute("SELECT * FROM files ORDER BY object_id, path"):
            reader.file(name, (length, expected, number))
            count += 1
            checked_bytes += length
            if count % 1000 == 0:
                print(f"独立读回 {count}/{report['file_count']} 个文件。", flush=True)
        if count != report["file_count"] or checked_bytes != report["original_bytes"]:
            raise ValueError("副本的文件数量或总长度与原批次不一致")
    byte_sizes = {name: (copy / name).stat().st_size for name in ("objects.pack", "index.sqlite3", "build.json")}
    stored = sum(byte_sizes.values())
    return {**report, "verified_files": count, "verified_results": observed, "copy_sizes": byte_sizes,
            "shared_four_period_input_groups": period_groups,
            "copy_bytes": stored, "saved_bytes": checked_bytes - stored,
            "saved_percent": round(100 * (1 - stored / checked_bytes), 2)}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("build", "verify", "read"))
    parser.add_argument("--copy-dir", type=Path, required=True)
    parser.add_argument("--source", type=Path)
    parser.add_argument("--path")
    args = parser.parse_args()
    copy = args.copy_dir.resolve()
    if copy.parent != LOCAL.resolve() or not copy.name.startswith("storage-copy-"):
        parser.error("验证副本必须在本项目 .local-runs/storage-copy-* 下")
    if args.action == "build":
        if args.source is None:
            parser.error("创建副本需要指定原运行目录")
        source = args.source.resolve()
        if source.parent != LOCAL.resolve() or not source.name.startswith("daily-prediction-"):
            parser.error("只接受本项目 .local-runs/daily-prediction-* 下的原运行")
        result = build(source, copy)
    elif args.action == "verify":
        result = verify(copy)
        storage_check(datetime.now(ZONE).replace(hour=0, minute=0, second=0, microsecond=0).isoformat())
        output = copy / "verification.json"
        evidence = json.dumps(result, ensure_ascii=False, indent=2).encode("utf-8")
        if not output.exists():
            with output.open("xb") as file:
                file.write(evidence)
        elif json.loads(output.read_bytes()) != result:
            raise ValueError("重复核对的结果发生变化")
    else:
        if not args.path:
            parser.error("读回需要给出原批次内的相对路径")
        import sys

        with (copy / "objects.pack").open("rb") as stream, closing(open_index(copy / "index.sqlite3")) as index:
            sys.stdout.buffer.write(CopyReader(stream, index).file(args.path))
        return
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
