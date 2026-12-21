"""T08。仅运行 python -m tests.r04_rehearsal，数据与备份只存在隔离实例和进程内。"""

import importlib.util
import json
import os
import zlib
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from pathlib import Path
from threading import Barrier
from unittest.mock import Mock, patch
from uuid import uuid4

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from app.services import prediction_review_v2_publication as publication
from app.services import prediction_review_v2_requests as requests
from app.services.direction_1d_protocol import canonical, digest
from app.services.prediction_release_evidence import REF, ReleaseEvidence
from sqlalchemy import event, text
from tests.r04_postgres import isolated_postgres

PROJECT = Path(__file__).resolve().parents[1]
CODE = "002112"
AT = "2026-12-17T00:30:00+08:00"
POLICY = digest("test-policy")
OWNER = digest("test-owner")


def install(engine):
    with engine.begin() as connection:
        for name in (
            "20260922_24_prediction_platform",
            "20261112_44_prediction_review_v2_release",
            "20261126_47_prediction_release_evidence",
        ):
            spec = importlib.util.spec_from_file_location(name, PROJECT / "alembic/versions" / (name + ".py"))
            migration = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(migration)
            migration.op = Operations(MigrationContext.configure(connection))
            migration.upgrade()


def sample_other_tables(engine, directory):
    from app.models.direction_1d import direction_1d_input_revision, direction_1d_snapshot
    from app.models.material_content import MaterialContent, MaterialLocation, MaterialPageRepresentation
    from app.repositories import direction_1d, prediction_store
    from app.services import direction_1d_revisions, material_content

    for table in (
        MaterialContent.__table__,
        MaterialLocation.__table__,
        MaterialPageRepresentation.__table__,
        direction_1d_snapshot,
        direction_1d_input_revision,
    ):
        table.create(engine)
    path = directory / "original.json"
    path.write_bytes(b'{"value":13.2}')
    repo = material_content.MaterialRepository(engine)
    now = datetime.fromisoformat(AT)
    deadline = datetime.now(UTC) + timedelta(days=1)
    payload = {"fundCode": CODE, "knowledgeCutoff": AT, "values": [1, 2]}
    gate = Barrier(2, timeout=10)

    def write(_):
        gate.wait()
        item = repo.ingest(path)
        assert repo.page(item.source_hash, "R04_TEXT_V1", 0, "原始文本") == "原始文本"
        with engine.begin() as conn:
            feature = prediction_store.snapshot(conn, CODE, now, payload)
        return item.source_hash, str(feature)

    with ThreadPoolExecutor(max_workers=2) as pool:
        a, b = pool.map(write, range(2))
    assert a == b
    with engine.begin() as conn:
        data = {"fund_code": CODE, "target_nav_date": "2026-12-18", "protocol": "sample"}
        # 这是单线程合成数据，不从应用环境获取锁连接。
        revision = direction_1d_revisions.select_revision(conn, data, deadline)
        assert direction_1d_revisions.select_revision(conn, data, deadline) == revision
        sid, _ = direction_1d.save_snapshot(conn, "INPUT", "r04", data, now, deadline)
    return path, a, sid


def verify_other_tables(engine, samples):
    from app.services.material_content import MaterialRepository

    path, (original, feature), sid = samples
    repo = MaterialRepository(engine)
    assert repo.get(path=path, fresh=True).source_hash == original == sha256(path.read_bytes()).hexdigest()
    assert repo.page(original, "R04_TEXT_V1", 0) == "原始文本"
    with engine.connect() as conn:
        counts = {
            name: conn.scalar(text(f"SELECT count(*) FROM {name}"))
            for name in (
                "material_extracted_content",
                "material_page_representation",
                "prediction_feature_snapshot",
                "direction_1d_input_revision",
                "direction_1d_snapshot",
            )
        }
        assert set(counts.values()) == {1}
        values = []
        for table, expected in (("prediction_feature_snapshot", feature), ("direction_1d_snapshot", sid)):
            row = conn.execute(text(f"SELECT snapshot_id,content_hash,payload FROM {table}")).one()
            assert str(row.snapshot_id) == expected and digest(row.payload) == row.content_hash
            values.append(row.content_hash)
        identity, frozen = conn.execute(
            text("SELECT input_identity,identity_payload FROM direction_1d_input_revision")
        ).one()
        assert digest(frozen) == identity
        return {"rows": counts, "identity": digest([original, feature, sid, identity, *values])}


def prepare(path, batch):
    facts = {"documents": [{"id": i, "text": ("公开资料" + str(i)) * 180} for i in range(72)]}
    receipt = {
        "path": str(path),
        "file_sha256": sha256(path.read_bytes()).hexdigest(),
        "payload_hash": digest(json.loads(path.read_bytes())),
    }
    packets = {
        period: {"canonical_json": canonical({"packet": {"horizon": period, "batch": batch}, "data": facts})}
        for period in ("T1", "T5_V1")
    }
    archive = {
        "version": publication.VERSION,
        "policy_hash": POLICY,
        "owner_audit": {"owner_hash": OWNER, "current_fund_codes": [CODE]},
        "manifest": {"captured_at": AT},
        "cases": [{"case": {"fund_code": CODE}}],
        "source_packets": packets,
        "source_receipts": [receipt],
    }
    return {
        "archive": archive,
        "contentHash": digest(archive),
        "policyHash": POLICY,
        "summary": {},
        "views": {CODE: {"batch": batch}},
    }


def seed_mixed(engine, prepared):
    # 保留第一个整包，第二个按旧版不含 storage_scope 的真实格式封存。
    archive = deepcopy(prepared["archive"])
    packet = archive["source_packets"]["T5_V1"]
    raw = packet["canonical_json"]
    node = canonical({"kind": "value", "value": json.loads(raw)}).encode()
    key = sha256(node).hexdigest()
    archive["source_packets"]["T5_V1"] = {REF: key, "serialized": False, "sha256": sha256(raw.encode()).hexdigest()}
    with engine.begin() as conn:
        conn.execute(
            text("INSERT INTO prediction_release_evidence VALUES (:key, :payload)"),
            {"key": key, "payload": zlib.compress(node)},
        )
        conn.execute(
            text("""INSERT INTO prediction_review_v2_release
            (release_id,version,policy_hash,content_hash,archive,views)
            VALUES(:id,:version,:policy,:hash,CAST(:archive AS jsonb),CAST(:views AS jsonb))"""),
            dict(
                id=uuid4(),
                version=publication.VERSION,
                policy=POLICY,
                hash=prepared["contentHash"],
                archive=canonical(archive),
                views=canonical(prepared["views"]),
            ),
        )


def scan(engine):
    with engine.connect() as conn:
        rows = conn.execute(text("SELECT * FROM prediction_review_v2_release ORDER BY content_hash")).mappings().all()
        seen = set()
        identities = []
        for row in rows:
            reader = ReleaseEvidence(conn)
            restored = reader.read_archive(row["archive"])
            assert digest(restored) == row["content_hash"]
            seen.update(reader.loaded)
            identities.append(
                [
                    str(row["release_id"]),
                    row["content_hash"],
                    digest(row["views"]),
                    digest(row["archive"]),
                    row["adopted_at"].isoformat(),
                    row["policy_hash"],
                    row["version"],
                ]
            )
        assert seen == set(conn.scalars(text("SELECT content_hash FROM prediction_release_evidence")))
    return {"releases": len(rows), "evidence": len(seen), "identity": digest(identities)}


def exercise(db, directory):
    install(db.engine)
    samples = sample_other_tables(db.engine, directory)
    other = verify_other_tables(db.engine, samples)
    path = directory / "fixture.json"
    path.write_bytes(b'{"source":"synthetic"}')
    complete = Mock()
    with ExitStack() as stack:
        stack.enter_context(patch.object(publication, "SOURCE_ROOT", directory))
        stack.enter_context(patch.object(publication, "storage_check", lambda _: None))
        stack.enter_context(
            patch.object(publication, "current_holdings", lambda: {"owner_hash": OWNER, "scope": [CODE]})
        )
        stack.enter_context(patch.object(requests, "complete_from_release", complete))
        stack.enter_context(patch.dict(os.environ, FUND_RELEASE_SHARED_WRITES="1"))

        def publish(item):
            return publication._publish(item, adopt=True)

        with patch.dict(os.environ, FUND_RELEASE_SHARED_WRITES="0"):
            old = publish(prepare(path, 0))
        assert old["storage"]["mode"] == "FULL"
        mixed = prepare(path, 1)
        seed_mixed(db.engine, mixed)
        legacy = publish(mixed)
        assert legacy["reused"] and legacy["storage"]["mode"] == "MIXED"
        gate = Barrier(2, timeout=10)
        item = prepare(path, 2)
        backends = set()

        def together(conn, cursor, statement, params, context, many):
            if "pg_advisory_xact_lock" in statement:
                backends.add(conn.connection.driver_connection.info.backend_pid)
                gate.wait()

        event.listen(db.engine, "before_cursor_execute", together)
        try:
            with ThreadPoolExecutor(max_workers=2) as threads:
                concurrent = list(threads.map(publish, [item, item]))
        finally:
            event.remove(db.engine, "before_cursor_execute", together)
        first, repeated = sorted(concurrent, key=lambda x: x["reused"])
        assert len(backends) == 2 and not first["reused"] and repeated["reused"]
        assert first["releaseId"] == repeated["releaseId"] and not repeated["storage"]["new_payload_bytes"]
        later = publish(prepare(path, 3))
        assert first["storage"]["mode"] == "SHARED" and later["storage"]["inserted"] == 2
        assert later["storage"]["reused"] > 0 and len(set(later["storage"]["fact_hashes"].values())) == 1
        assert later["storage"]["fact_hashes"] == first["storage"]["fact_hashes"]
        before = scan(db.engine)
        bad = prepare(path, 4)
        complete.reset_mock()

        def interrupt(conn, cursor, statement, params, context, many):
            if "INSERT INTO prediction_review_v2_release" in statement:
                assert conn.scalar(text("SELECT count(*) FROM prediction_release_evidence")) > before["evidence"]
                raise RuntimeError("TEST_INTERRUPT_AFTER_EVIDENCE")

        event.listen(db.engine, "before_cursor_execute", interrupt)
        try:
            with pytest.raises(RuntimeError, match="TEST_INTERRUPT_AFTER_EVIDENCE"):
                publish(bad)
        finally:
            event.remove(db.engine, "before_cursor_execute", interrupt)
        assert before == scan(db.engine)
        with pytest.raises(ValueError, match="DATABASE_READBACK_MISMATCH"):
            publish(dict(bad, contentHash="0" * 64))
        assert before == scan(db.engine)
        # 漏掉一个新对象，模拟只写到了引用。既有证据保持只追加，不需关闭保护或删行。
        flush = ReleaseEvidence._flush

        def skip_one(reader):
            reader.pending.popitem()
            flush(reader)

        with patch.object(ReleaseEvidence, "_flush", skip_one), pytest.raises(ValueError, match="EVIDENCE_MISSING"):
            publish(bad)
        assert before == scan(db.engine)
        absent = deepcopy(bad)
        absent["archive"]["source_receipts"][0]["path"] = str(directory / "absent.json")
        absent["contentHash"] = digest(absent["archive"])
        with pytest.raises(FileNotFoundError):
            publish(absent)
        assert before == scan(db.engine)
        original = path.read_bytes()
        path.write_bytes(original + b" ")
        with pytest.raises(ValueError, match="SOURCE_CHANGED_BEFORE_COMMIT"):
            publish(bad)
        assert before == scan(db.engine)
        complete.assert_not_called()
        path.write_bytes(original)
        with patch.dict(os.environ, FUND_RELEASE_SHARED_WRITES="0"):
            assert publish(bad)["storage"]["mode"] == "FULL"
            assert publish(item)["releaseId"] == first["releaseId"]
        assert publish(prepare(path, 5))["storage"]["mode"] == "SHARED"
        source = scan(db.engine)
        restored, size, checksum = db.restore()
        assert scan(restored) == source and source["releases"] == 6
        assert verify_other_tables(restored, samples) == other
        with patch.object(publication, "get_engine", lambda: restored):
            assert publish(item)["releaseId"] == first["releaseId"]
            assert publish(mixed)["storage"]["mode"] == "MIXED"
            assert publish(prepare(path, 0))["storage"]["mode"] == "FULL"
        assert scan(restored) == source
        return {
            "postgres": "16.14",
            "fixture": "synthetic",
            "persistent_volumes": 0,
            "backends": len(backends),
            "same_release_rows": 1,
            "first": first["storage"],
            "repeat": repeated["storage"],
            "next": later["storage"],
            "rollback": ["interruption", "readback", "missing_object", "file_missing", "file_changed"],
            "modes": ["FULL", "MIXED", "SHARED", "FULL", "SHARED"],
            "restore": {**source, "other_tables": other, "dump_bytes": size, "dump_sha256": checksum, "verified": True},
        }


def main():
    if not __debug__ or PROJECT.drive.upper() != "D:":
        raise RuntimeError("R04 requires D drive and enabled assertions")
    directory = PROJECT.parent / (".r4-" + uuid4().hex[:8])
    directory.mkdir()
    with isolated_postgres() as db, patch.object(publication, "get_engine", lambda: db.engine):
        result = exercise(db, directory)
        # 旧测试自行建临时 schema，也必须封在同一隔离实例内。
        status = pytest.main(
            [
                "-q",
                "-p",
                "no:cacheprovider",
                "--basetemp",
                str(directory / "t"),
                "--tb=short",
                str(PROJECT / "tests/test_prediction_review_v2_publication.py"),
            ]
        )
        if status:
            raise SystemExit(int(status))
    print(json.dumps(result, ensure_ascii=False, sort_keys=True))


if __name__ == "__main__":
    main()
