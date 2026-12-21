"""R02 定点核验。只读已固定摘要的四份旧输入，使用独立仓库实测同版复用。"""

import json
from hashlib import sha256
from time import perf_counter

from app.commands.fund_daily_f02_manifest import FOLDER, ORIGINAL
from app.commands.fund_daily_prediction import run_lock
from app.services import daily_shared_inputs as shared
from app.services.daily_shared_freeze import write_inputs
from app.services.direction_1d_protocol import canonical, digest
from app.services.fund_daily_storage import _allocation, inventory
from app.services.fund_exposure_common import PROJECT, now, read, save
from app.services.prediction_trial_v2 import storage_check

LOCAL = PROJECT / ".local-runs"
PRIOR = LOCAL / "r2-8b37441c/replay.json"
SAMPLE = LOCAL / "r02-008888-20261216"
REPORT = LOCAL / "daily-recovery/reports/2026-12-17/r02-storage.json"


def _check(condition, reason):
    if not condition:
        raise ValueError("R02_" + reason)


def original_inputs():
    _check(PRIOR.resolve() == PRIOR and PRIOR.stat().st_size < 32768, "PRIOR")
    record = json.loads(PRIOR.read_bytes())["original"]
    packets, originals = {}, {}
    for period, expected in ORIGINAL.items():
        path = FOLDER / "funds/008888" / period / "input.json"
        meta = path.lstat()
        _check(path.resolve() == path and 0 < meta.st_size < 7_200_000, "HISTORY_PATH")
        raw = path.read_bytes()
        checksum = sha256(raw).hexdigest()
        _check(checksum == expected == record[period]["sha256"] and len(raw) == record[period]["bytes"],
               "HISTORY_FILE_HASH")
        envelope = json.loads(raw)
        packet = packets[period] = envelope["payload"]
        _check(digest(packet) == envelope["hash"] and digest(packet["input"]) == packet["input_hash"],
               "HISTORY_BUSINESS_HASH")
        originals[period] = dict(bytes=len(raw), allocated=_allocation(path, meta),
                                 file_sha256=checksum, packet_hash=envelope["hash"])
    base = packets["T1"]["input"]
    _check(base["fund_code"] == "008888" and all(
        digest(p["input"]["data"]) == digest(base) for k, p in packets.items() if k != "T1"), "BASE_VERSION")
    return packets, originals


def _snapshot(directory):
    point = inventory({"objects": directory / "objects", "references": directory / "references"})
    _check(not point["issues"], "INVENTORY")
    counts = {}
    for key in ("objects", "references"):
        groups = point["buckets"].get(key, {})
        counts[key] = sum(row["files"] for row in groups.values())
    counts["logical_bytes"] = sum(row["logical"] for g in point["buckets"].values() for row in g.values())
    return dict(counts, allocated_bytes=point["allocated"])


def measure(directory, packets, originals):
    _check(directory.resolve() == directory and not directory.exists(), "NEW_ISOLATED_DIRECTORY_REQUIRED")
    directory.mkdir(parents=True, exist_ok=False)
    folder = directory / "references"
    first, again = {}, {}
    with shared.isolated_directory(directory / "objects"):
        with shared.shared_reads():
            write_inputs(folder, packets, use_shared=True, row=first)
        point = _snapshot(directory)
        initial = first["input_metrics"]
        _check(point["references"] == initial["references_created"] == 4
               and point["objects"] == initial["objects_created"] == initial["unique_objects"]
               and point["allocated_bytes"] == initial["allocated_bytes"]
               and point["logical_bytes"] == initial["published_bytes"] and not initial["issues"], "RECONCILIATION")
        # 新的读取范围，不能共用写入阶段的缓存。重新序列化旧封套，逐份比较原始字节摘要。
        start = perf_counter()
        restored = {}
        with shared.shared_reads():
            for period in packets:
                path = folder / period / "input.json"
                packet = read(path)
                checksum = digest(packet)
                envelope = canonical({"hash": checksum, "payload": packet}).encode("utf-8")
                restored[period] = sha256(envelope).hexdigest()
                _check(restored[period] == originals[period]["file_sha256"]
                       and checksum == originals[period]["packet_hash"], "RESTORE")
        read_ms = round((perf_counter() - start) * 1000, 3)
        with shared.shared_reads():
            write_inputs(folder, packets, use_shared=True, row=again)
        repeated = again["input_metrics"]
        _check(first["shared_manifest"] == again["shared_manifest"] and first["packet_hashes"] == again["packet_hashes"]
               and not repeated["published_bytes"] and not repeated["temporary_writes"] and not repeated["issues"]
               and repeated["reference_hits"] == 4 and _snapshot(directory) == point, "REPEAT")
    old_bytes = sum(v["bytes"] for v in originals.values())
    old_allocated = sum(v["allocated"] for v in originals.values())
    _check(initial["full_baseline_bytes"] == old_bytes, "BASELINE_SIZE")
    return dict(scope="008888/2026-12-16/recheck-sources-1208", originals=originals, original_bytes=old_bytes,
                original_allocated=old_allocated, measured=point, one_base=first["shared_manifest"],
                first=initial, independent_restore_ms=read_ms, restored_file_sha256=restored, repeat=repeated,
                avoided_logical_bytes=old_bytes - point["logical_bytes"],
                avoided_allocated_bytes=old_allocated - point["allocated_bytes"], production_writes=0,
                released_bytes=0, historical_files_replaced=0)


def main():
    at = now()
    since = at.replace(hour=0, minute=0, second=0, microsecond=0).isoformat()
    storage_check(since)
    with run_lock(LOCAL / "r02-isolated-check.lock"):
        _check(SAMPLE.parent.resolve() == LOCAL and REPORT.parent.resolve() == REPORT.parent, "PATH")
        if REPORT.exists():
            result = read(REPORT)
            _check(result["restored_file_sha256"] == ORIGINAL and _snapshot(SAMPLE) == result["measured"],
                   "PREVIOUS_RESULT")
            with shared.isolated_directory(SAMPLE / "objects"), shared.shared_reads():
                for period, checksum in ORIGINAL.items():
                    packet = read(SAMPLE / "references" / period / "input.json")
                    _check(digest(dict(hash=digest(packet), payload=packet)) == checksum, "PREVIOUS_RESTORE")
        else:
            packets, originals = original_inputs()
            result = measure(SAMPLE, packets, originals)
            storage_check(since)
            result.update(started_at=at.isoformat(), finished_at=now().isoformat())
            save(REPORT, result, share_materials=False)
            _check(read(REPORT) == result, "READBACK")
    print(json.dumps(dict(verified=True, measured=result["measured"], repeat=result["repeat"]["published_bytes"],
                          avoided_allocated_bytes=result["avoided_allocated_bytes"])))


if __name__ == "__main__":
    main()
