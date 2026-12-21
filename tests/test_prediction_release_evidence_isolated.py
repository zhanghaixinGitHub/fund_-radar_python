"""T08 使用内存模拟事务，只执行项目真实拆包、还原与发布逻辑，不连接数据库。"""

import json
import zlib
from contextlib import contextmanager
from copy import deepcopy
from datetime import datetime
from unittest.mock import Mock

import pytest
from app.services import prediction_review_v2_publication as publication
from app.services import prediction_review_v2_requests as requests
from app.services.direction_1d_protocol import canonical, digest
from app.services.prediction_release_evidence import PARTITION_BYTES, REF, ReleaseEvidence

AT = datetime.fromisoformat("2026-12-16T00:30:00+08:00")


def prepared(day=1):
    # 单独保留非规范编码，核验还原后空格、键顺序和数字原文。
    packets = {
        "new": {"canonical_json": canonical({"day": day, "data": {"text": "资料" * 1500}})},
        "prior": {"canonical_json": '{ "z": -0.0, "a": 1 }'},
    }
    archive = {
        "owner_audit": {"owner_hash": "fixture"},
        "manifest": {"captured_at": AT.isoformat()},
        "source_packets": packets,
        "cases": [],
    }
    return {"archive": archive, "contentHash": digest(archive), "policyHash": "test", "summary": {}, "views": {"X": {}}}


class MemoryStore:
    def __init__(self):
        self.objects = {}
        self.releases = {}
        self.shared = True
        self.fault = None
        self.complete = Mock()

    @contextmanager
    def begin(self):
        # 发布和对象只有在同一上下文正常退出后才可见。允许注入发布失败或读回缺件。
        objects, releases = self.objects.copy(), self.releases.copy()

        def execute(statement, params=None):
            sql = " ".join(str(statement).split())
            result = Mock()
            if sql.startswith("INSERT INTO prediction_release_evidence"):
                assert "ON CONFLICT(content_hash) DO NOTHING" in sql
                result.all.return_value = [(k,) for k in params["ids"] if k not in objects]
                for identity, payload in zip(params["ids"], params["payloads"], strict=True):
                    objects.setdefault(identity, payload)
            elif sql.startswith("SELECT content_hash FROM prediction_release_evidence"):
                result.all.return_value = [(k,) for k in params["ids"] if k in objects]
            elif sql.startswith("SELECT content_hash, compressed_payload FROM prediction_release_evidence"):
                result.all.return_value = [(k, objects[k]) for k in params["ids"] if k in objects]
                if self.fault == "missing":
                    result.all.return_value = []
            elif sql.startswith("SELECT * FROM prediction_review_v2_release WHERE content_hash"):
                result.mappings.return_value.first.return_value = releases.get(params["hash"])
            elif sql.startswith("INSERT INTO prediction_review_v2_release"):
                if self.fault == "interrupted":
                    assert objects
                    raise RuntimeError("interrupted")
                row = {
                    "archive": json.loads(params["archive"]),
                    "views": json.loads(params["views"]),
                    "release_id": params["id"],
                    "adopted_at": AT,
                    "policy_hash": params["policy"],
                    "version": params["version"],
                }
                releases[params["hash"]] = row
                result.mappings.return_value.first.return_value = row
            else:
                assert sql.startswith("SELECT pg_advisory_xact_lock")
            return result

        def scalar(statement):
            assert "to_regclass('prediction_release_evidence')" in str(statement)
            return "prediction_release_evidence" if self.shared else None

        yield Mock(execute=execute, scalar=scalar)
        self.objects, self.releases = objects, releases


@pytest.fixture
def store(monkeypatch):
    db = MemoryStore()
    monkeypatch.setattr(publication, "_verify_sources", Mock())
    monkeypatch.delenv("FUND_RELEASE_SHARED_WRITES", raising=False)
    monkeypatch.setattr(publication, "get_engine", lambda: db)
    monkeypatch.setattr(publication, "storage_check", lambda _: None)
    monkeypatch.setattr(publication, "current_holdings", lambda: {"owner_hash": "fixture", "scope": ["X"]})
    monkeypatch.setattr(requests, "complete_from_release", db.complete)
    return db


def test_legacy_reference_and_mixed_readback(store):
    archive = prepared()["archive"]
    with store.begin() as conn:
        saved = ReleaseEvidence(conn).write_archive(archive)
    assert all(REF in packet for packet in saved["source_packets"].values())
    mixed = deepcopy(saved)
    mixed["source_packets"]["prior"] = archive["source_packets"]["prior"]
    with store.begin() as conn:
        for version in (archive, saved, mixed):
            assert ReleaseEvidence(conn).read_archive(version) == archive
        assert ReleaseEvidence(conn).read_archive({"legacy": True}) == {"legacy": True}


def test_same_release_reuses_all_and_changed_release_only_adds_parent(store):
    first = publication._publish(prepared(), adopt=True)
    original = store.objects.copy()
    again = publication._publish(prepared(), adopt=True)
    assert again["reused"] and again["releaseId"] == first["releaseId"]
    assert original and original == store.objects and len(store.releases) == 1
    publication._publish(prepared(2), adopt=True)
    assert len(store.releases) == 2 and len(store.objects) == len(original) + 1
    assert original.items() <= store.objects.items()


def test_legacy_fallback_and_reenable_do_not_rewrite_history(store):
    store.shared = False
    legacy = prepared()
    publication._publish(legacy, adopt=True)
    assert not store.objects
    store.shared = True
    assert publication._publish(legacy, adopt=True)["reused"]
    assert not store.objects
    publication._publish(prepared(2), adopt=True)
    objects = store.objects.copy()
    assert objects
    store.shared = False
    publication._publish(prepared(3), adopt=True)
    assert store.objects == objects
    store.shared = True
    with store.begin() as conn:
        for day in (1, 2, 3):
            expected = prepared(day)
            stored = store.releases[expected["contentHash"]]["archive"]
            assert (REF in stored["source_packets"]["new"]) == (day == 2)
            assert ReleaseEvidence(conn).read_archive(stored) == expected["archive"]


@pytest.mark.parametrize("fault", ["missing", "interrupted"])
def test_failed_publish_rolls_back_new_evidence_and_recovers(store, fault):
    publication._publish(prepared(), adopt=True)
    before = deepcopy((store.objects, store.releases))
    store.complete.reset_mock()
    store.fault = fault
    error = "PREDICTION_RELEASE_EVIDENCE_MISSING" if fault == "missing" else "interrupted"
    with pytest.raises(ValueError if fault == "missing" else RuntimeError, match=error):
        publication._publish(prepared(2), adopt=True)
    assert (store.objects, store.releases) == before
    store.complete.assert_not_called()
    store.fault = None
    assert not publication._publish(prepared(2), adopt=True)["reused"]
    store.complete.assert_called_once()


def test_damaged_nested_object_blocks_reuse(store):
    item = prepared()
    publication._publish(item, adopt=True)
    archive = store.releases[item["contentHash"]]["archive"]
    roots = {packet[REF] for packet in archive["source_packets"].values()}
    nested = next(key for key in store.objects if key not in roots)
    store.objects[nested] = b"damaged"
    store.complete.reset_mock()
    with pytest.raises(ValueError, match="PREDICTION_RELEASE_EVIDENCE_CHANGED"):
        publication._publish(item, adopt=True)
    assert len(store.releases) == 1
    store.complete.assert_not_called()


def test_partitioned_documents_recover_order_and_duplicates(store):
    # 略高于实际分块阈值，顺序和重复项都不能在按摘要拆分时丢失。
    documents = [{"source": i, "text": "资料" * 500} for i in (2, 1, 2)] * 15
    assert len(canonical(documents).encode()) >= PARTITION_BYTES
    original = {"source_packets": {"trial": {"canonical_json": canonical({"documents": documents})}}}
    with store.begin() as conn:
        saved = ReleaseEvidence(conn).write_archive(original)
    nodes = [json.loads(zlib.decompress(blob)) for blob in store.objects.values()]
    split = next(node for node in nodes if node.get("kind") == "list")
    assert len(split["order"]) == len(documents) and len(set(split["order"].values())) == 2
    with store.begin() as conn:
        assert ReleaseEvidence(conn).read_archive(saved) == original


def test_wrong_packet_digest_blocks_even_intact_objects(store):
    with store.begin() as conn:
        saved = ReleaseEvidence(conn).write_archive(prepared()["archive"])
    saved["source_packets"]["new"]["sha256"] = "0" * 64
    with store.begin() as conn, pytest.raises(ValueError, match="PREDICTION_RELEASE_PACKET_CHANGED"):
        ReleaseEvidence(conn).read_archive(saved)


@pytest.mark.parametrize("key", ["version", "policy_hash", "access_scope", "recovery_policy", "owner_audit"])
def test_new_scope_does_not_reuse_even_unchanged_inner_objects(store, key):
    original = prepared()["archive"]
    other = {**original, key: {"owner_hash": "another"} if key == "owner_audit" else "new"}
    with store.begin() as conn:
        first = ReleaseEvidence(conn)
        saved = first.write_archive(original)
        second = ReleaseEvidence(conn)
        changed = second.write_archive(other)
        assert first.inserted.isdisjoint(second.inserted)
        assert len(first.inserted) == len(second.inserted) >= 3
        assert second.read_archive(changed) == other
        with pytest.raises(ValueError, match="SCOPE_INVALID"):
            ReleaseEvidence(conn).read_archive({**other, "source_packets": saved["source_packets"]})


def test_scoped_child_cannot_be_replaced_by_equal_bytes_from_different_owner(store):
    saved = prepared()["archive"]
    with store.begin() as conn:
        normal = ReleaseEvidence(conn).write_archive(saved)
        foreign = ReleaseEvidence(conn).write_archive({**saved, "owner_audit": {"owner_hash": "other"}})
    root = normal["source_packets"]["new"]
    other = foreign["source_packets"]["new"]
    node = json.loads(zlib.decompress(store.objects[root[REF]]))
    node["fields"] = json.loads(zlib.decompress(store.objects[other[REF]]))["fields"]
    root[REF] = digest(node)
    store.objects[root[REF]] = zlib.compress(canonical(node).encode())
    with store.begin() as conn, pytest.raises(ValueError, match="SCOPE_INVALID"):
        ReleaseEvidence(conn).read_archive(normal)


@pytest.mark.parametrize("tail", [b"extra", zlib.compress(b"second")])
def test_trailing_streams_rejected_during_reuse(store, tail):
    publication._publish(prepared(), adopt=True)
    store.objects[next(iter(store.objects))] += tail
    with pytest.raises(ValueError, match="EVIDENCE_CHANGED"):
        publication._publish(prepared(), adopt=True)


def test_bounded_staging_and_dedup_before_compression(store, monkeypatch):
    from app.services import prediction_release_evidence as module

    monkeypatch.setattr(module, "PENDING_BYTES", 1)
    first = publication._publish(prepared(), adopt=True)
    assert first["storage"]["inserted"] == len(store.objects)
    compress = Mock(wraps=zlib.compress)
    monkeypatch.setattr(zlib, "compress", compress)
    new = publication._publish(prepared(2), adopt=True)
    assert new["storage"]["inserted"] == compress.call_count == 1
    assert new["storage"]["reused"] == first["storage"]["objects"] - 1
    assert publication._publish(prepared(2), adopt=True)["storage"]["new_payload_bytes"] == 0


def test_policy_mismatch_cannot_reuse_release(store):
    item = prepared()
    publication._publish(item, adopt=True)
    store.complete.reset_mock()
    with pytest.raises(ValueError, match="STORED_VERSION_MISMATCH"):
        publication._publish({**item, "policyHash": "different"}, adopt=True)
    store.complete.assert_not_called()


def test_missing_receipts_cannot_publish_new_archive():
    with pytest.raises(ValueError, match="SOURCE_RECEIPTS_REQUIRED"):
        publication._verify_sources(prepared()["archive"])


def test_strict_trial_rechecks_manifest_packet_and_period_file(tmp_path, monkeypatch):
    from hashlib import sha256

    monkeypatch.setattr(publication, "SOURCE_ROOT", tmp_path)
    period = tmp_path / "period.json"
    period.write_text("{}", encoding="utf-8")
    packet = {"periods": {"T1": {"source_path": str(period), "source_hash": digest({})}}}
    inputs = tmp_path / "inputs"
    inputs.mkdir()
    held = inputs / "X.json"
    held.write_text(canonical(packet), encoding="utf-8")
    manifest = {"selection": [{"fund_code": "X", "packet_hash": digest(packet)}]}
    path = tmp_path / "manifest.json"
    path.write_text(canonical(manifest), encoding="utf-8")
    receipt = {"path": str(path), "file_sha256": sha256(path.read_bytes()).hexdigest(),
               "payload_hash": digest(manifest)}
    archive = {"manifest": manifest, "publication_type": "STRICT_V2_TRIAL", "source_receipts": [receipt]}
    publication._verify_sources(archive)
    with pytest.raises(ValueError, match="MANIFEST_CHANGED"):
        publication._verify_sources({**archive, "manifest": {}})
    period.write_text('{"wrong":true}', encoding="utf-8")
    with pytest.raises(ValueError, match="PERIOD_SOURCE_CHANGED"):
        publication._verify_sources(archive)
    held.write_text("{}", encoding="utf-8")
    with pytest.raises(ValueError, match="TRIAL_INPUT_CHANGED"):
        publication._verify_sources(archive)


@pytest.mark.parametrize("issue", ["replaced", "missing", "outside"])
def test_research_rechecks_raw_receipt_before_commit(tmp_path, monkeypatch, issue):
    from hashlib import sha256

    monkeypatch.setattr(publication, "SOURCE_ROOT", tmp_path)
    path = tmp_path / "source.json"
    path.write_bytes(b"{}")
    receipt = {"path": str(path), "file_sha256": sha256(b"{}").hexdigest(), "payload_hash": digest({})}
    original = tmp_path / "raw.bin"
    original.write_bytes(b"original")
    raw = {"path": str(original), "scheme": "RAW", "hash": sha256(b"original").hexdigest()}
    archive = {"source_receipts": [receipt], "ledger": {"verification": {"raw_receipt_checks": [raw]}}}
    publication._verify_sources(archive)
    if issue == "missing":
        raw["path"] = str(tmp_path / "missing.bin")
        with pytest.raises(FileNotFoundError):
            publication._verify_sources(archive)
    elif issue == "outside":
        raw["path"] = str(tmp_path.parent / "outside.bin")
        with pytest.raises(ValueError, match="RECEIPT_PATH_INVALID"):
            publication._verify_sources(archive)
    else:
        original.write_bytes(b"replaced")
        with pytest.raises(ValueError, match="RAW_RECEIPT_CHANGED"):
            publication._verify_sources(archive)
