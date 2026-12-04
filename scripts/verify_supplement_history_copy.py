"""用已验副本重放两份补件清单，逐版本读回，原副本只读。"""

import argparse
import json
import re
import sqlite3
from collections import Counter
from contextlib import closing
from functools import lru_cache
from pathlib import Path
from time import perf_counter

from app.services.direction_1d_protocol import digest
from app.services.fund_daily_supplement_history import ROW_FIELDS, save_listing
from app.services.fund_exposure_common import now, read
from app.services.prediction_trial_v2 import storage_check

from scripts.verify_daily_storage_copy import LOCAL, CopyReader


def compare(copy, output):
    started = now().isoformat()
    before, counts, writes, reads = Counter(), Counter(), Counter(), Counter()
    previous = {}
    start = perf_counter()
    index_uri = (copy / "index.sqlite3").as_uri() + "?mode=ro&immutable=1"
    with closing(sqlite3.connect(index_uri, uri=True)) as index, (copy / "objects.pack").open("rb") as stream:
        reader = CopyReader(stream, index)

        @lru_cache(maxsize=4096)
        def original_name(number):
            kind, offset, _, _ = reader.objects[number]
            if kind == "delta":
                stream.seek(offset)
                header = re.match(rb"\[(\d+),", stream.read(32))
                if header is None:
                    raise ValueError("SUPPLEMENT_COPY_ARCHIVE_HEADER_INVALID")
                return original_name(int(header[1]))
            if kind == "map":
                body = reader.map_field(number, "payload")
                return json.loads(reader.render(reader.map_field(body, "source_file")))
            return json.loads(reader.render(number)).get("payload", {}).get("source_file")

        archives = index.execute(
            "SELECT path,size,sha,object_id FROM files WHERE path LIKE 'versions/%' ORDER BY object_id,path"
        )
        for path, size, sha, number in archives:
            name = original_name(number)
            if name not in ROW_FIELDS:
                continue
            original = json.loads(reader.file(path, (size, sha, number)))["payload"]
            expected = Path(path).stem
            if digest(original) != expected:
                raise ValueError("SUPPLEMENT_COPY_ARCHIVE_IDENTITY_CHANGED")
            save_at = perf_counter()
            save_listing(output / name, original["value"])
            writes[name] += perf_counter() - save_at
            read_at = perf_counter()
            if digest(read(output / path)) != expected:
                raise ValueError("SUPPLEMENT_COPY_ARCHIVE_READBACK_FAILED")
            reads[name] += perf_counter() - read_at
            previous[name] = expected
            counts[name] += 1
            before[name] += size
            if sum(counts.values()) % 40 == 0:
                storage_check(started)
                print(f"已读回 {sum(counts.values())} 份历史补件清单。", flush=True)

        current = {}
        for name in ROW_FIELDS:
            if counts[name] == 0:
                raise ValueError("SUPPLEMENT_COPY_HISTORY_MISSING")
            raw = reader.file(name)
            before[name] += len(raw)
            original = json.loads(raw)
            save_listing(output / name, original["payload"])
            actual = read(output / name)
            if digest(actual) != original["hash"]:
                raise ValueError("SUPPLEMENT_COPY_CURRENT_READBACK_FAILED")
            current[name] = {
                "rows": len(actual[ROW_FIELDS[name]]),
                "hash": original["hash"],
                "latest_version_matches": previous[name] == digest({"source_file": name, "value": actual}),
            }

    storage_check(started)
    after = Counter({name: (output / name).stat().st_size for name in ROW_FIELDS})
    checkpoint_count, delta_count = Counter(), Counter()
    for path in (output / "versions").glob("*.json"):
        saved = read(path, resolve_history=False)
        name = saved["source_file"]
        after[name] += path.stat().st_size
        (delta_count if saved["depth"] else checkpoint_count)[name] += 1
    return {
        "verified_versions": sum(counts.values()),
        "original_bytes": sum(before.values()),
        "stored_bytes": sum(after.values()),
        "saved_bytes": sum(before.values()) - sum(after.values()),
        "elapsed_seconds": round(perf_counter() - start, 2),
        "listings": {
            name: {"old_versions": counts[name], "checkpoints": checkpoint_count[name],
                   "deltas": delta_count[name], "before_bytes": before[name], "after_bytes": after[name],
                   "historical_read_seconds": round(reads[name], 2), "replay_save_seconds": round(writes[name], 2),
                   "current": current[name]} for name in ROW_FIELDS
        },
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--copy", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    copy, output = args.copy.resolve(), args.output.resolve()
    if copy.parent != LOCAL or not copy.name.startswith("storage-copy-") or not (copy / "verification.json").is_file():
        parser.error("请使用本工作区已验的批次副本")
    if output.parent != LOCAL or not output.name.startswith("supplement-history-copy-"):
        parser.error("输出须为工作区的独立补件验证目录")
    output.mkdir(exist_ok=False)
    result = compare(copy, output)
    content = json.dumps(result, ensure_ascii=False, indent=2)
    (output / "result.json").write_text(content, encoding="utf-8")
    print(content)


if __name__ == "__main__":
    main()
