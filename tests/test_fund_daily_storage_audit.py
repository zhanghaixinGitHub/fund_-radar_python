"""只用内存模拟数据库执行计划。测试不得依赖当前 PostgreSQL 是否可用。"""

import json
from unittest.mock import Mock

import pytest
from app.commands import fund_daily_storage_audit as storage


def test_no_small_table_fallback_or_whole_table():
    for count in (0, 1, 2, 3, 4, 10, 10000000):
        selected = storage.pages(count)
        assert len(selected) <= min(4, max(0, count - 1))
        assert selected == sorted(set(selected))
        assert all(0 <= page < count for page in selected)
    assert storage.pages(13) == [0, 4, 8, 12]


def test_bounded_projection():
    assert len(storage.TABLES) == 6
    for name, spec in storage.TABLES.items():
        sql = storage.query(name, 7)
        assert "ctid >= '(7,0)'::tid AND ctid < '(8,0)'::tid LIMIT 12" in sql
        assert "SELECT *" not in sql and "::text" not in sql
        assert all(f"pg_column_size({col})" in sql for col, _ in spec.columns)
        assert ("THEN sha256(" in sql) == spec.binary
        if spec.binary:
            assert "octet_length(" in sql and "<= 65536" in sql
    with pytest.raises(KeyError):
        storage.query("unexpected_relation", 5)


def test_digests_are_separate_and_never_exported():
    rows = [
        {"month": None, "saved_hash": "sensitive", "checked_hash": value, "extracted_text_bytes": size}
        for value, size in [(b"private", 3), (b"private", 4096), (None, 1048576)]
    ]
    report = storage.summarize("material_page_representation", rows)
    assert report["months"] == {"unknown": 3}
    assert report["saved_digest_candidates"]["matching_rows"] == 3
    assert report["binary_sha256"] == {"compared": 2, "matching_groups": 1, "matching_rows": 2}
    assert "sensitive" not in json.dumps(report)
    column = report["columns"]["extracted_text"]
    assert column["under_4KiB"] == column["4KiB_to_under_1MiB"] == column["at_least_1MiB"] == 1


def test_separate_result_and_input():
    data = [
        {"month": "2026-11", "saved_hash": "input", "identity_payload_bytes": 100, "result_bytes": None},
        {"month": "2026-12", "saved_hash": "input", "identity_payload_bytes": 100, "result_bytes": 8000},
    ]
    report = storage.summarize("direction_1d_input_revision", data)
    assert report["months"] == {"2026-11": 1, "2026-12": 1}
    assert report["columns"]["result"]["non_null"] == 1
    assert report["saved_digest_of"] == "input_identity" and "binary_sha256" not in report


def test_stop_before_sampling_unsafe_plan():
    conn = Mock()
    plan = {"Node Type": "Limit", "Plans": [{"Node Type": "Seq Scan"}]}
    conn.execute.return_value.scalar_one.side_effect = ["on", "8192", [{"Plan": plan}]]
    conn.execute.return_value.mappings.return_value.one.return_value = {"heap_bytes": 81920}
    with pytest.raises(ValueError, match="UNBOUNDED_PLAN"):
        storage.audit(conn)
    statements = [str(call.args[0]) for call in conn.execute.call_args_list]
    assert "READ ONLY" in statements[0]
    assert statements[-1].startswith("EXPLAIN") and "ANALYZE" not in statements[-1]
    assert "SET LOCAL statement_timeout = 750" in statements


def test_read_only_required():
    conn = Mock()
    conn.execute.return_value.scalar_one.return_value = "off"
    with pytest.raises(ValueError, match="NOT_READ_ONLY"):
        storage.audit(conn)


def test_early_timeout(monkeypatch):
    conn = Mock()
    monkeypatch.setattr(storage, "monotonic", iter([0, storage.MAX_SECONDS]).__next__)
    with pytest.raises(TimeoutError):
        storage.audit(conn)
    conn.execute.assert_not_called()


def test_failure_does_not_leak_credentials(monkeypatch, capsys):
    monkeypatch.setattr(storage, "get_nav_preview_engine", Mock(side_effect=RuntimeError("sensitive")))
    assert storage.main() == 1
    captured = capsys.readouterr()
    assert captured.out == "" and "sensitive" not in captured.err
    assert json.loads(captured.err)["status"] == "incomplete"
