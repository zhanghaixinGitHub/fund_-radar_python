"""补件原件的共用存储验收；只读核对并保留现场文件。"""

import json
import re
from collections import Counter, defaultdict
from hashlib import file_digest
from pathlib import Path

from app.services import fund_exposure_common as exposure
from app.services.material_file_access import physical_path
from app.services.original_downloads import read_original_receipt

RECEIPTS = "supplement-original-receipts"
LIMIT = 100_000_000
SOURCE_ROOTS = ("worker-evidence", "shared-evidence", "originals")
# 业务 JSON 是清单和分析结果；外部固定 JSON 原文走共用入口或明确置于 originals。
DOCUMENT_SUFFIXES = {".pdf", ".doc", ".docx", ".xls", ".xlsx", ".zip", ".rar", ".html", ".htm",
                     ".xml", ".jpg", ".jpeg", ".png", ".webp"}
SKIP_DIRECTORIES = {"derived", "observations", "tmp", "versions", "__pycache__"}


def record_supplement_original(directory, receipt):
    # 使用共用回执编号保存本轮引用，不在本轮目录重写原文。
    request = receipt["request_hash"]
    suffix = Path(receipt["file"]).suffix[1:]
    _, checked = read_original_receipt(request, suffix, LIMIT)
    value = {key: checked[key] for key in ("request_hash", "sha256", "file", "byte_count")}
    path = directory / RECEIPTS / (request + ".json")
    try:
        exposure.save(path, value)
    except FileExistsError:
        if exposure.read(path) != value:
            raise ValueError("DAILY_ORIGINAL_RECEIPT_CHANGED") from None


def _local_evidence(directory):
    for folder in SOURCE_ROOTS:
        root = physical_path(directory / folder)
        for parent, subdirs, names in root.walk(on_error=_walk_error):
            subdirs[:] = [name for name in subdirs if name not in SKIP_DIRECTORIES]
            for name in names:
                physical = parent / name
                path = directory / folder / physical.relative_to(root)
                suffix = path.suffix.lower()
                if suffix in DOCUMENT_SUFFIXES or (folder == "originals" and suffix == ".json"):
                    yield path
                elif suffix == ".raw":
                    # 动态查询仍可保留 .raw；文档改后缀也要参加原件验收。
                    with physical.open("rb") as stream:
                        start = stream.read(128).lstrip().lower()
                    if start.startswith((b"%pdf-", b"pk\x03\x04", b"\xd0\xcf\x11\xe0", b"rar!",
                                         b"<!doctype html", b"<html", b"<?xml", b"\x89png\r\n", b"\xff\xd8\xff")):
                        yield path


def _walk_error(error):
    if not isinstance(error, FileNotFoundError):
        raise error


def _legacy_evidence(directory):
    for path in sorted(physical_path(directory).glob("supplement-source-archive-receipts-*.json")):
        # 旧批次回执保留原格式。只取明确列作原件的路径，实际身份以读回的文件为准。
        value = json.loads(path.read_bytes())
        if "payload" in value:
            value = exposure.read(directory / path.name)
        for row in value["files"]:
            candidate = Path(row["batch_original"])
            if not candidate.is_absolute() or not candidate.is_relative_to(directory):
                raise ValueError("DAILY_ORIGINAL_OUTSIDE_BATCH")
            yield candidate


def _index():
    entries = defaultdict(list)
    base = physical_path(exposure.ROOT / "original-downloads")
    for path in base.glob("*/*.json"):
        value = exposure.read(exposure.ROOT / "original-downloads" / path.relative_to(base))
        if value["request_hash"] != path.stem or not re.fullmatch(r"[0-9a-f]{64}", path.stem):
            raise ValueError("ORIGINAL_DOWNLOAD_REQUEST_CHANGED")
        entries[value["sha256"]].append(value)
    return entries


def audit_supplement_originals(directory):
    """独立检查实际文件、共用登记和同一个磁盘文件身份。"""
    directory = Path(directory).resolve()
    issues, checked = [], 0
    declared = directory / RECEIPTS
    for path in sorted(physical_path(declared).glob("*.json")):
        checked += 1
        try:
            value = exposure.read(declared / path.name)
            suffix = Path(value["file"]).suffix[1:]
            _, shared = read_original_receipt(path.stem, suffix, LIMIT)
            if not all(shared.get(key) == value[key] for key in ("request_hash", "sha256", "file", "byte_count")):
                raise ValueError("DAILY_ORIGINAL_RECEIPT_CHANGED")
        except (FileNotFoundError, KeyError, TypeError, ValueError) as error:
            issues.append({"issue": "SHARED_RECEIPT_INVALID", "path": f"{RECEIPTS}/{path.name}",
                           "detail": type(error).__name__})

    paths = set(_local_evidence(directory)) | set(_legacy_evidence(directory))
    entries = _index() if paths else {}
    same = 0
    for path in sorted(paths):
        checked += 1
        relative = path.relative_to(directory).as_posix()
        actual = physical_path(path)
        if not path.resolve().is_relative_to(directory):
            issues.append({"issue": "ORIGINAL_OUTSIDE_BATCH", "path": relative})
            continue
        try:
            size = actual.stat().st_size
            with actual.open("rb") as stream:
                sha = file_digest(stream, "sha256").hexdigest()
        except FileNotFoundError:
            issues.append({"issue": "ORIGINAL_FILE_MISSING", "path": relative})
            continue
        registrations = entries.get(sha, [])
        if not registrations:
            issues.append({"issue": "MISSING_SHARED_REGISTRATION", "path": relative})
            continue
        # 同摘要可能有多个来源回执。按共用文件名去重，再逐个确认实际实体。
        targets = {}
        for record in registrations:
            targets.setdefault(record["file"], record)
        identities = set()
        for filename, record in sorted(targets.items()):
            try:
                suffix = Path(filename).suffix[1:]
                read_original_receipt(record["request_hash"], suffix, LIMIT)
                info = physical_path(exposure.ROOT / filename).stat()
            except (FileNotFoundError, ValueError) as error:
                issues.append({"issue": "SHARED_RECEIPT_INVALID", "path": relative, "shared_file": filename,
                               "detail": type(error).__name__})
                continue
            identities.add((info.st_dev, info.st_ino))
        info = actual.stat()
        if identities and identities != {(info.st_dev, info.st_ino)}:
            issues.append({"issue": "INDEPENDENT_ORIGINAL_COPY", "path": relative, "byte_count": size})
        elif identities:
            same += 1
    return {"status": "INCOMPLETE" if issues else "PASSED", "checked": checked, "same_file": same,
            "counts": dict(Counter(row["issue"] for row in issues)), "issues": issues}
