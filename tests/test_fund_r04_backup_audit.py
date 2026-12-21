"""R04 使用假归档和模拟 pg_restore 输出，只查清单覆盖，不执行数据库操作。"""

import json
import subprocess
from types import SimpleNamespace

import pytest
from app.services import fund_r04_backup_audit as backup


def folder(root, name="20260922-final"):
    path = root / f"prediction-backup-{name}"
    path.mkdir()
    return path


def listing(tables):
    lines = ["; Selected TOC Entries:"]
    for name in tables:
        lines.extend(f"9; 0 123 {kind} public {name} ignored_private_owner" for kind in ("TABLE", "TABLE DATA"))
    return "\n".join(lines).encode()


def test_old_checks_and_readable_catalog_cannot_prove_restorability(tmp_path, monkeypatch):
    directory = folder(tmp_path)
    data = b"PGDMP" + b"x" * 123
    (directory / "fund_ai.dump").write_bytes(data)
    (directory / "verification.json").write_text(json.dumps({
        "checkedAt": "2026-09-22T12:00:00+00:00", "mode": "REAL_LOCAL_BACKUP_ISOLATED_RESTORE",
        "databases": {"fund_ai": {"dumpBytes": len(data), "sha256": "a" * 64, "restoredRecords": 44,
                                  "originalHashesMatch": True}}}), encoding="utf8")

    def run(args, *, input, capture_output, timeout):
        assert args == [*backup.RESTORE, "--list", "--format=custom"]
        assert input == data[:64] and capture_output and 0 < timeout <= 5
        return SimpleNamespace(returncode=0, stdout=listing(backup.TARGETS))

    monkeypatch.setattr(backup.subprocess, "run", run)
    report = backup.audit(tmp_path)
    item = report["sets"][0]
    assert item["all_target_entries"] and item["six_table_entries"] == 6
    assert item["databases"]["fund_ai"]["historical_check_and_length_match"]
    assert report["result"] == "TOC_ONLY" and report["recoverability"] == "NOT_PROVEN"
    assert not report["full_dump_hash_rechecked"] and not report["restored_now"]
    assert "ignored_private_owner" not in json.dumps(report)


@pytest.mark.parametrize("fault", ["timeout", "exit", "truncated", "missing_tool"])
def test_failure_does_not_conclude_tables_absent(tmp_path, monkeypatch, fault):
    (folder(tmp_path) / "fund_ai.dump").write_bytes(b"PGDMP" * 4)

    def fail(*a, **kw):
        if fault == "timeout":
            raise subprocess.TimeoutExpired("private", 5)
        if fault == "missing_tool":
            raise FileNotFoundError
        return SimpleNamespace(returncode=int(fault == "exit"), stdout=b"private")

    monkeypatch.setattr(backup.subprocess, "run", fail)
    result = backup.audit(tmp_path)
    assert "private" not in json.dumps(result)
    assert result["sets"][0]["six_table_entries"] is None
    assert result["result"] == "NO_COMPLETE_COVERAGE_CONFIRMED"


def test_catalog_requires_real_data_and_correct_schema(tmp_path, monkeypatch):
    (folder(tmp_path) / "fund_ai.dump").write_bytes(b"PGDMP" * 4)
    raw = listing({"direction_1d_snapshot"}) + b"""
8; 0 123 TABLE public prediction_release_evidence admin
9; 0 123 TABLE DATA other prediction_release_evidence admin
10; 0 123 COMMENT public TABLE prediction_release_evidence admin
11; 0 123 TABLE DATA public prediction_release_evidence_other admin
"""
    monkeypatch.setattr(backup.subprocess, "run", lambda *a, **kw: SimpleNamespace(returncode=0, stdout=raw))
    row = backup.audit(tmp_path)["sets"][0]
    assert row["databases"]["fund_ai"]["listed_targets"] == ["direction_1d_snapshot"]
    assert not row["publication_entries_complete"]


def test_scope_omits_secrets_and_broken_receipts(tmp_path):
    directory = folder(tmp_path, "foreign-private-set")
    (directory / "fund_ai.dump").write_bytes(b"")
    (directory / "fund_core.dump").write_bytes(b"private" * 10)
    (directory / "verification.json").write_bytes(b"private" * 10000)
    item = backup.audit(tmp_path)["sets"][0]
    assert item["legacy_receipt"] == "OVERSIZED"
    assert item["databases"]["fund_core"]["toc"] == "INVALID_HEADER"
    assert item["databases"]["fund_ai"]["toc"] == "EMPTY"
    assert "private" not in json.dumps(item)


def test_cross_set_data_not_combined_and_folder_count_limited(tmp_path, monkeypatch):
    for n in range(backup.MAX_SETS + 1):
        (folder(tmp_path, f"20260922-{n}") / "fund_ai.dump").write_bytes(b"PGDMP" * 4)
    reports = iter([listing(backup.SIX_TABLES), listing(backup.PUBLICATION + backup.RESEARCH)] * 2)
    monkeypatch.setattr(backup.subprocess, "run", lambda *a, **kw: SimpleNamespace(returncode=0, stdout=next(reports)))
    result = backup.audit(tmp_path)
    assert result["other_matching_folders"] == 1
    assert len(result["sets"]) == backup.MAX_SETS and result["result"] == "NO_COMPLETE_COVERAGE_CONFIRMED"


def test_archive_change_invalidates_listing(tmp_path, monkeypatch):
    path = folder(tmp_path) / "fund_ai.dump"
    path.write_bytes(b"PGDMP" * 4)

    def change(*a, **kw):
        path.write_bytes(b"PGDMP" * 5)
        return SimpleNamespace(returncode=0, stdout=listing(backup.TARGETS))

    monkeypatch.setattr(backup.subprocess, "run", change)
    data = backup.audit(tmp_path)["sets"][0]["databases"]["fund_ai"]
    assert data["toc"] == "CHANGED_DURING_READ" and not data.get("listed_targets")
