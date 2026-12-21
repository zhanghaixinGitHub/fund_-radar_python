"""R04 只使用独立的摘要、伪造计划和短小样本，不连接生产数据库。"""

import json
import zlib
from hashlib import sha256
from unittest.mock import Mock

import pytest
from app.commands import fund_daily_storage_audit as audit
from app.services import fund_daily_storage_links as links


def compressed(value):
    raw = json.dumps(value).encode()
    return sha256(raw).hexdigest(), zlib.compress(raw)


def test_joint_strata_do_not_expose_data():
    rows = [dict(saved_hash="sensitive", month="2026-11", era=era, category=kind, payload_bytes=size)
            for era, kind, size in (("before_1126", "INPUT", 4096), ("from_1126", "INPUT", 4096),
                                    ("from_1126", "LABEL", 4096), ("from_1126", "INPUT", 4095))]
    data = audit.summarize("direction_1d_snapshot", rows)
    column = data["columns"]["payload"]
    assert len(column["strata"]) == 4
    assert sum(row["stored_bytes"] for row in column["strata"]) == column["stored_bytes"]
    assert "sensitive" not in json.dumps(data)


def test_default_plan_leaves_only_fixed_pages_and_bounded_metadata():
    for table in audit.TABLES:
        query = audit.query(table, 2)
        assert "ctid >=" in query and "ctid <" in query and "LIMIT 12" in query
        assert "archive->" not in query and "2026-11-26" in query if audit.TABLES[table].period else "unknown" in query
    assert "pg_column_size(archive) <= 262144" in links.RELEASE_SQL
    assert "0 to 11" in links.RELEASE_SQL
    assert "octet_length" in links.EVIDENCE_SQL


@pytest.mark.parametrize("change", [
    {"Node Type": "Seq Scan"}, {"Index Name": "other"}, {"Index Cond": ""}, {"Relation Name": "other"},
    {"Plans": [{"Node Type": "Seq Scan"}]}, {"Index Cond": "(unrelated = 1)"},
])
def test_reject_unsafe_point_lookup(change):
    child = {"Node Type": "Index Scan", "Index Name": links.EVIDENCE + "_pkey",
             "Index Cond": "(content_hash = key)", "Relation Name": links.EVIDENCE}
    result = Mock()
    result.return_value.scalar_one.return_value = [{"Plan": {"Node Type": "Limit", "Plans": [{**child, **change}]}}]
    with pytest.raises(ValueError, match="UNBOUNDED_REFERENCE_LOOKUP"):
        links._lookup(result, links.EVIDENCE_SQL, links.EVIDENCE, "x", index="content_hash", maximum=32)
    result.assert_called_once()
    assert result.call_args.args[0].startswith("EXPLAIN (FORMAT JSON)")


def test_tid_requires_point_lookup():
    result = Mock()
    tid = {"Node Type": "Tid Scan", "Relation Name": links.RELEASE, "TID Cond": "(ctid = '(0,3)'::tid)"}
    result.return_value.scalar_one.return_value = [{"Plan": {"Node Type": "Limit", "Plans": [tid]}}]
    links._lookup(result, links.RELEASE_SQL, links.RELEASE, "(0,3)")
    assert result.call_count == 2
    tid["TID Cond"] = "ctid >= '(0,3)'::tid"
    with pytest.raises(ValueError, match="UNBOUNDED"):
        links._lookup(result, links.RELEASE_SQL, links.RELEASE, "(0,3)")


@pytest.mark.parametrize("case,expected", [
    ("missing", "missing"), ("bad_digest", "digest_mismatch"), ("oversize", "compressed_over_limit"),
    ("corrupt", "invalid_compression"), ("trailing", "invalid_compression"), ("wrong_shape", "invalid_object"),
    ("expansion", "expanded_over_limit"), ("healthy", "verified"),
])
def test_nested_reference_checked_without_exporting_object(case, expected, monkeypatch):
    leaf, encoded = compressed({"kind": "value", "value": "secret"})
    if case == "wrong_shape":
        leaf, encoded = compressed({"kind": "wrong", "value": "secret"})
    if case == "expansion":
        leaf, encoded = compressed({"kind": "value", "value": "x" * 8192})
    parent, packed = compressed({"kind": "fields", "fields": {"x": leaf}, "storage_scope": "a" * 64})
    table = {parent: {"value": packed}, leaf: {"value": encoded}}
    if case == "missing":
        del table[leaf]
    elif case == "oversize":
        table[leaf]["value"] = None
    elif case == "trailing":
        table[leaf]["value"] += b"others"
    elif case == "corrupt":
        table[leaf]["value"] = b"bad"
    elif case == "bad_digest":
        table[leaf]["value"] = zlib.compress(b"abc")
    monkeypatch.setattr(links, "_lookup", lambda ex, sql, name, key, **kw: table.get(key))
    result, budget = links._evidence_checks(Mock(), [parent, parent], 2048, 1024)
    assert result[expected] == (2 if case == "healthy" else 1)
    assert result["lookups"] == 2 and result["child_references_observed"] == 1
    assert all(value not in json.dumps(result) for value in ("secret", parent, leaf))
    assert budget >= 0


def test_skips_values_without_budget():
    conn = Mock()
    data, remaining = links._evidence_checks(conn, ["b" * 64], 100, 1024)
    assert remaining == 100 and data["lookups"] == 0 and data["not_checked"] == 1
    assert conn.call_count == 1  # 只检查证据表是否存在。


def test_unavailable_table_not_treated_as_zero_missing():
    conn = Mock()
    conn.return_value.scalar_one.return_value = None
    data, remaining = links._evidence_checks(conn, ["b" * 64], 2048, 1024)
    assert data == {"missing_table": True, "not_checked": 1} and remaining == 2048


def test_release_modes_and_repeated_roots_are_summarized(monkeypatch):
    key = "d" * 64
    samples = [{"archive_bytes": size, "locator": i} for i, size in enumerate([1, 2, 3, 999999])]
    stub = Mock(side_effect=[{"metadata": dict(packets=2, legacy=1, shared=1, roots=[key])},
                             {"metadata": dict(packets=1, legacy=0, shared=1, roots=[key])}])
    monkeypatch.setattr(links, "_lookup", stub)
    sample, roots = links._releases(None, samples)
    assert len(roots) == 2 and sample["distinct_sampled_roots"] == sample["repeated_root_references"] == 1
    assert sample["mixed_archives"] == sample["reference_archives"] == 1
    assert sample["over_limit"] == sample["eligible_not_checked"] == 1
    assert key not in json.dumps(sample) and stub.call_count == 2
