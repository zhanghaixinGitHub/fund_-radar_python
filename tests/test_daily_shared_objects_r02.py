"""R02 只对隔离仓库做冲突、缓存、故障和旧版恢复试验。"""

import os
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier

import pytest
from app.services import daily_shared_inputs as shared
from app.services import daily_shared_metrics as metrics
from app.services.direction_1d_protocol import canonical, digest
from app.services.fund_evidence_manifest import MemoryStore
from app.services.fund_exposure_common import read, save


@pytest.fixture
def sample(tmp_path, monkeypatch):
    monkeypatch.setattr(shared, "STORE_ROOT", tmp_path / "isolated-objects")
    data = {"fund_code": "008888", "documents": [{"body": "财报正文" * 1300}], "facts": [{"confirmed": True}]}
    packet = {"format": "CODEX_FUND_INPUT_V1", "input_hash": digest(data), "input": data}
    return data, packet


def test_concurrent_object_publish_only_charges_winner(sample, monkeypatch):
    data, _ = sample
    barrier = Barrier(3)
    link = os.link

    def simultaneous(source, target):
        barrier.wait(timeout=10)
        return link(source, target)

    def write(_):
        m = metrics.Measurement()
        with m.track():
            key = shared.put_object(data)
        return key, m.summary()

    monkeypatch.setattr(shared.os, "link", simultaneous)
    with ThreadPoolExecutor(max_workers=3) as pool:
        reports = list(pool.map(write, range(3)))
    assert {k for k, report in reports} == {digest(data)}
    assert sum(report["objects_created"] for k, report in reports) == 1
    assert sum(report["object_hits"] for k, report in reports) == 2
    assert all(report["temporary_writes"] == 1 and not report["issues"] for k, report in reports)
    assert sum(report["object_bytes"] for k, report in reports) == len(canonical(data).encode("utf-8"))
    assert list(shared.STORE_ROOT.rglob("*.*")) == [shared.object_path(digest(data))]


def test_concurrent_same_packet_and_conflicting_packet_are_immutable(sample, tmp_path):
    data, packet = sample
    key = shared.store_data(data, pack_small=True)
    path = tmp_path / "bound/input.json"
    barrier = Barrier(2)

    def publish(_):
        m = metrics.Measurement()
        barrier.wait(timeout=10)
        with m.track():
            shared.save_packet(path, packet, key)
        return m.summary()

    with ThreadPoolExecutor(max_workers=2) as pool:
        reports = list(pool.map(publish, range(2)))
    assert sum(v["references_created"] for v in reports) == sum(v["reference_hits"] for v in reports) == 1
    assert read(path) == packet
    before = path.read_bytes()
    with pytest.raises(ValueError, match="V2_IMMUTABLE_ARTIFACT_CONFLICT"):
        shared.save_packet(path, dict(packet, period="wrong"), key)
    assert path.read_bytes() == before
    assert not list(tmp_path.rglob("*.tmp"))


@pytest.mark.parametrize("target", ["manifest", "block", "row", "text"])
def test_cached_input_rechecks_every_dependency_before_next_publication(sample, tmp_path, target):
    data, packet = sample
    key = shared.store_data(data, pack_small=True)
    manifest = shared.get_object(key)
    keys = {"manifest": key, "block": next(iter(manifest["sections"]["facts"]["blocks"].values())),
            "row": manifest["sections"]["documents"]["list"][0], "text": digest(data["documents"][0]["body"])}
    current = shared.object_path(keys[target])
    second = tmp_path / "later.json"
    with shared.shared_reads():
        shared.save_packet(tmp_path / "first.json", packet, key)
        modified = shared.load_data(key)
        modified["facts"].clear()
        assert shared.load_data(key) == data
        original = current.read_bytes()
        current.write_bytes(b"!" + original[1:])
        with pytest.raises(ValueError, match="OBJECT_CHANGED"):
            shared.save_packet(second, packet, key)
        assert not second.exists()
        current.unlink()
        with pytest.raises(FileNotFoundError):
            shared.save_packet(second, packet, key)
        assert not second.exists()
        current.write_bytes(original)
        shared.save_packet(second, packet, key)
    assert read(second) == packet


def test_cache_reuses_verified_payload_and_never_leaks_to_another_store(sample, monkeypatch):
    data, _ = sample
    key = shared.store_data(data, pack_small=True)
    with shared.shared_reads():
        assert shared.load_data(key) == data
        monkeypatch.setattr(shared, "_verified_bytes", lambda *a, **kw: pytest.fail("unexpected content read"))
        assert shared.load_data(key) == data
        other = MemoryStore()
        with shared.isolated_objects(other), shared.shared_reads():
            with pytest.raises(FileNotFoundError):
                shared.load_data(key)
            assert shared.store_data(data, pack_small=True) == key
            assert shared.load_data(key) == data
            other.objects.pop(key)
            with pytest.raises(FileNotFoundError):
                shared.load_data(key)
        assert shared.load_data(key) == data


def test_old_packet_and_ungrouped_reference_survive_reuse_and_rollback(sample, tmp_path, monkeypatch):
    data, packet = sample
    full, old, new = (tmp_path / (k + ".json") for k in ("complete", "per-row", "block"))
    save(full, packet)
    old_key = shared.store_data(data, pack_small=False)
    shared.save_packet(old, packet, old_key)
    before = [p.read_bytes() for p in (full, old)]
    key = shared.store_data(data, pack_small=True)
    assert old_key != key
    for p in (full, old, new):
        shared.save_packet(p, packet, key)
    assert before == [p.read_bytes() for p in (full, old)]
    monkeypatch.setenv("FUND_DAILY_SHARED_WRITES", "0")
    assert all(read(p) == packet for p in (full, old, new))
    assert read(old, resolve_shared=False)["manifest"] == old_key
    assert read(new, resolve_shared=False)["manifest"] == key


def test_temporary_tampering_never_publishes_or_charges_success(sample, monkeypatch):
    data, _ = sample
    before = metrics.staged

    def corrupt(path, size):
        before(path, size)
        path.write_bytes(b"corrupt")

    monkeypatch.setattr(metrics, "staged", corrupt)
    measurement = metrics.Measurement()
    with measurement.track(), pytest.raises(ValueError, match="TEMPORARY_CHANGED"):
        shared.put_object(data)
    assert not shared.object_path(digest(data)).exists()
    assert not measurement.temporary and not measurement.summary()["objects_created"]
    assert not list(shared.STORE_ROOT.rglob("*.tmp"))


def test_existing_temp_is_not_owned_by_new_writer(sample, monkeypatch):
    data, _ = sample
    path = shared.object_path(digest(data))
    path.parent.mkdir(parents=True)
    temp = path.with_name("reserved.tmp")
    temp.write_bytes(b"belongs to another process")
    monkeypatch.setattr(shared, "uuid4", lambda: type("Name", (), {"hex": "reserved"}))
    with pytest.raises(FileExistsError):
        shared.put_object(data)
    assert temp.read_bytes() == b"belongs to another process" and not path.exists()


def test_publisher_checks_identity_even_when_target_exists(sample):
    data, _ = sample
    key = shared.put_object(data)
    path = shared.object_path(key)
    with pytest.raises(ValueError, match="ID_INVALID"):
        shared.publish_object(path, b"{}", key)
    with pytest.raises(ValueError, match="ID_INVALID"):
        shared.publish_object(path, b"{}", digest({}))
    assert shared.get_object(key) == data


def test_unexpected_fields_and_equal_python_values_with_wrong_digest_are_rejected(sample, tmp_path):
    data, packet = sample
    key = shared.store_data(data, pack_small=True)
    changed = dict(data, facts=[{"confirmed": 1}])
    assert changed == data and digest(changed) != digest(data)
    with pytest.raises(ValueError, match="PACKET_CHANGED"):
        shared.save_packet(tmp_path / "bad.json", dict(packet, input=changed), key)
    manifest = shared.get_object(key)
    manifest["fields"]["facts"] = []
    with pytest.raises(ValueError, match="MANIFEST_INVALID"):
        shared.load_data(shared.put_object(manifest))
    manifest["fields"].pop("facts")
    manifest["sections"]["facts"]["dict"] = {}
    with pytest.raises(ValueError, match="SECTION_INVALID"):
        shared.load_data(shared.put_object(manifest))
    assert not (tmp_path / "bad.json").exists()


def test_long_path_round_trip(sample, tmp_path, monkeypatch):
    data, packet = sample
    deep = Path(tmp_path, *("long-" + str(i) + "-" + "x" * 40 for i in range(5)))
    monkeypatch.setattr(shared, "STORE_ROOT", deep / "objects")
    path = deep / "T1/input.json"
    assert len(str(path)) > 260
    shared.save_packet(path, packet, shared.store_data(data, pack_small=True))
    assert read(path) == packet
