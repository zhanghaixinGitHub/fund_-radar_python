"""R04 只读检查本地备份清单和 PostgreSQL 归档目录。只列目录，绝不连接或恢复数据库。"""

import json
import re
import subprocess
from datetime import UTC, datetime
from pathlib import Path

SIX_TABLES = (
    "material_extracted_content", "material_page_representation", "prediction_review_v2_release",
    "prediction_feature_snapshot", "direction_1d_snapshot", "direction_1d_input_revision",
)
PUBLICATION = ("prediction_review_v2_release", "prediction_release_evidence", "prediction_review_v2_request")
RESEARCH = ("research_evidence_node", "research_evidence_edge", "research_evidence_relation", "research_evidence_use")
TARGETS = set(SIX_TABLES + PUBLICATION + RESEARCH)
DUMP_LIMITS = {"fund_ai": 2 * 1024 * 1024, "fund_core": 384 * 1024}
MAX_SETS = 4
MANIFEST_LIMIT = 64 * 1024
RESTORE = ("docker.exe", "exec", "-i", "fund-radar-postgres-1", "pg_restore")
ROOT = Path(__file__).resolve().parents[2] / ".local-runs"


def _safe(path):
    return not path.is_symlink() and not path.is_junction()


def _manifest(path):
    if not _safe(path) or not path.is_file():
        return {}, "MISSING_OR_LINK"
    try:
        with path.open("rb") as stream:
            raw = stream.read(MANIFEST_LIMIT + 1)
        if len(raw) > MANIFEST_LIMIT:
            return {}, "OVERSIZED"
        record = json.loads(raw)
        checked = datetime.fromisoformat(record["checkedAt"])
        if (record["mode"] != "REAL_LOCAL_BACKUP_ISOLATED_RESTORE" or checked.tzinfo is None
                or not isinstance(record["databases"], dict)):
            return {}, "INVALID"
        return record["databases"], checked.isoformat()
    except (ValueError, TypeError, KeyError, RecursionError):
        return {}, "INVALID"


def _list(prefix):
    # 固定 --list 且不传 -d，传入的是已有归档的有界前缀，绝不执行归档内 SQL。
    try:
        result = subprocess.run([*RESTORE, "--list", "--format=custom"], input=prefix,
                                capture_output=True, timeout=5)
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return {"toc": "TOOL_UNAVAILABLE_OR_TIMEOUT"}
    if result.returncode or b"; Selected TOC Entries:" not in result.stdout:
        return {"toc": "INCOMPLETE_OR_UNREADABLE"}
    # 仅计 public 下确有建表和表数据两个目录项的对象。注释、索引和同名视图不能代替。
    listed, data = set(), set()
    for line in result.stdout.splitlines():
        found = re.match(rb"^\d+;\s+\d+\s+\d+\s+TABLE( DATA)?\s+public\s+([a-z0-9_]+)\s+", line)
        if found:
            (data if found[1] else listed).add(found[2].decode("ascii"))
    if not listed:
        return {"toc": "NO_PUBLIC_TABLES"}
    present = listed & data & TARGETS
    return {"toc": "READ", "listed_targets": sorted(present), "unconfirmed_targets": sorted(TARGETS - present)}


def _dump(folder, database, records):
    path = folder / f"{database}.dump"
    if not _safe(path) or not path.is_file():
        return {"toc": "MISSING_OR_LINK", "read_bytes": 0}
    stat = path.stat()
    size = stat.st_size
    old = records.get(database)
    metadata_ok = bool(isinstance(old, dict) and old.get("dumpBytes") == size > 0
                       and re.fullmatch("[0-9a-f]{64}", str(old.get("sha256")))
                       and type(old.get("restoredRecords")) is int and old["restoredRecords"] >= 0
                       and old.get("originalHashesMatch") is True)
    info = {"size": size, "read_bytes": 0, "historical_check_and_length_match": metadata_ok}
    if not size:
        return {**info, "toc": "EMPTY"}
    with path.open("rb") as stream:
        prefix = stream.read(min(size // 2, DUMP_LIMITS[database]))
    info["read_bytes"] = len(prefix)
    if not prefix.startswith(b"PGDMP"):
        return {**info, "toc": "INVALID_HEADER"}
    toc = _list(prefix)
    after = path.stat()
    if (after.st_size, after.st_mtime_ns, after.st_ino) != (size, stat.st_mtime_ns, stat.st_ino):
        return {**info, "toc": "CHANGED_DURING_READ"}
    return {**info, **toc}


def audit(root=ROOT):
    """只查本工程标准备份目录。不同批次或不同数据库的目录项不能拼成一份可恢复证据。"""
    folders = sorted((p for p in root.glob("prediction-backup-*") if _safe(p) and p.is_dir()), reverse=True)
    rows = []
    for folder in folders[:MAX_SETS]:
        records, receipt = _manifest(folder / "verification.json")
        databases = {name: _dump(folder, name, records) for name in DUMP_LIMITS}
        ai = databases["fund_ai"]
        covered = set(ai.get("listed_targets", ()))
        rows.append({
            "set": folder.name if re.fullmatch(r"prediction-backup-\d{8}-[a-zA-Z0-9_-]{1,24}", folder.name)
            else "OTHER_LOCAL_SET",
            "legacy_receipt": receipt, "databases": databases,
            "six_table_entries": len(covered.intersection(SIX_TABLES)) if ai["toc"] == "READ" else None,
            "publication_entries_complete": set(PUBLICATION) <= covered,
            "research_entries_complete": set(RESEARCH) <= covered,
            "all_target_entries": TARGETS <= covered,
        })
    return {
        "at": datetime.now(UTC).isoformat(timespec="seconds"), "scope": ".local-runs/prediction-backup-*",
        "sets": rows, "other_matching_folders": max(0, len(folders) - MAX_SETS),
        "limits": {"folders": MAX_SETS, "receipt_bytes": MANIFEST_LIMIT, "dump_prefix_bytes": DUMP_LIMITS},
        "six_tables": list(SIX_TABLES), "publication": list(PUBLICATION), "research": list(RESEARCH),
        "legacy_hash_checks": {"fund_ai": "fund_prediction_record", "fund_core": "portfolio_decision_report"},
        "archive_bytes_read": sum(db["read_bytes"] for row in rows for db in row["databases"].values()),
        "full_dump_hash_rechecked": False, "restored_now": False, "recoverability": "NOT_PROVEN",
        "result": "TOC_ONLY" if any(row["all_target_entries"] for row in rows) else "NO_COMPLETE_COVERAGE_CONFIRMED",
    }


if __name__ == "__main__":
    print(json.dumps(audit(), ensure_ascii=False, indent=2))
