"""用已验副本验证同一基金的分析资料包、留档和重复引用。"""

import argparse
import json
import re
import sqlite3
from contextlib import closing
from pathlib import Path
from time import perf_counter

from app.services import daily_shared_inputs as shared
from app.services.direction_1d_protocol import digest
from app.services.fund_exposure_common import now, read, save
from app.services.fund_materials_store import versioned_save
from app.services.prediction_trial_v2 import storage_check

from scripts.verify_daily_storage_copy import LOCAL, CopyReader


def inventory(root):
    sizes = [path.stat().st_size for path in root.rglob("*") if path.is_file()]
    return len(sizes), sum(sizes)


def compare(copy, output, fund):
    started = now().isoformat()
    index_uri = (copy / "index.sqlite3").as_uri() + "?mode=ro&immutable=1"
    inputs = []
    prior = shared.STORE_ROOT
    shared.STORE_ROOT = output / "objects"
    test = output / "packages"
    try:
        with closing(sqlite3.connect(index_uri, uri=True)) as index, (copy / "objects.pack").open("rb") as stream:
            reader = CopyReader(stream, index)
            targets = index.execute(
                "SELECT path,size,sha,object_id FROM files "
                "WHERE path LIKE ? AND path NOT LIKE '%/versions/%' ORDER BY size DESC LIMIT 2",
                (f"worker-evidence/{fund}/%materials%.json",),
            ).fetchall()
            if len(targets) != 2:
                raise ValueError("SHARED_MATERIALS_COPY_INPUTS_MISSING")
            for name, size, sha, number in targets:
                original = json.loads(reader.file(name, (size, sha, number)))
                path = test / Path(name).name
                expected = {"source_file": path.name, "value": original["payload"]}
                version = digest(expected) + ".json"
                old = (Path(name).parent / "versions" / version).as_posix()
                if not index.execute("SELECT 1 FROM files WHERE path=?", (old,)).fetchone():
                    raise ValueError("SHARED_MATERIALS_COPY_ARCHIVE_MISSING")
                history = reader.file(old)
                if json.loads(history)["hash"] != digest(expected):
                    raise ValueError("SHARED_MATERIALS_COPY_ARCHIVE_CHANGED")
                began = perf_counter()
                versioned_save(path, original["payload"], share_materials=True)
                saved_seconds = round(perf_counter() - began, 3)
                began = perf_counter()
                current = read(path)
                if digest(current) != original["hash"]:
                    raise ValueError("SHARED_MATERIALS_COPY_CURRENT_CHANGED")
                current_seconds = round(perf_counter() - began, 3)
                archived = test / "versions" / version
                if digest(read(archived)) != digest(expected):
                    raise ValueError("SHARED_MATERIALS_COPY_HISTORY_CHANGED")
                if read(path, resolve_shared=False)["manifest"] != read(archived, resolve_shared=False)["manifest"]:
                    raise ValueError("SHARED_MATERIALS_COPY_MANIFEST_NOT_SHARED")
                inputs.append({
                    "name": path.name, "old_bytes": size + len(history), "hash": original["hash"],
                    "current_read_seconds": current_seconds, "save_seconds": saved_seconds,
                    "current_reference_bytes": path.stat().st_size, "archive_reference_bytes": archived.stat().st_size,
                })
                storage_check(started)
                print(f"已读回 {len(inputs)} 份资料包及对应留档。", flush=True)

        object_count, object_bytes = inventory(shared.STORE_ROOT)
        files, new_bytes = inventory(output)
        save(output / "reused-by-other-function.json", current, share_materials=True)
        if inventory(shared.STORE_ROOT) != (object_count, object_bytes):
            raise ValueError("SHARED_MATERIALS_COPY_REPEATED_OBJECTS")
        storage_check(started)
        before = sum(item["old_bytes"] for item in inputs)
        return {
            "fund": fund, "verified_current": len(inputs), "verified_archives": len(inputs),
            "original_bytes": before, "stored_bytes": new_bytes, "saved_bytes": before - new_bytes,
            "stored_files": files, "object_files": object_count, "object_bytes": object_bytes,
            "repeated_object_bytes": 0, "inputs": inputs,
        }
    finally:
        shared.STORE_ROOT = prior


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--copy", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--fund", required=True)
    args = parser.parse_args()
    copy, output = args.copy.resolve(), args.output.resolve()
    if copy.parent != LOCAL or not copy.name.startswith("storage-copy-") or not (copy / "verification.json").is_file():
        parser.error("请使用本工作区已验的批次副本")
    if output.parent != LOCAL or not output.name.startswith("material-packages-copy-"):
        parser.error("输出须为工作区的独立资料包验证目录")
    if not re.fullmatch(r"[0-9]{6}", args.fund):
        parser.error("基金代码须为六位数字")
    output.mkdir(exist_ok=False)
    result = compare(copy, output, args.fund)
    content = json.dumps(result, ensure_ascii=False, indent=2)
    (output / "result.json").write_text(content, encoding="utf-8")
    print(content)


if __name__ == "__main__":
    main()
