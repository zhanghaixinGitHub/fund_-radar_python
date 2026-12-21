"""T04 隔离验证。只写测试自己的临时目录，发布归档由小型内存替身提供。"""

from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from hashlib import sha256
from pathlib import Path
from threading import Barrier

import pytest
from app.services import daily_shared_inputs as shared
from app.services import fund_evidence_manifest as freeze
from app.services import shared_material_packages as packages
from app.services.direction_1d_protocol import canonical, digest
from app.services.prediction_release_evidence import ReleaseEvidence

CUTOFF = "2026-12-16T00:30:00+08:00"
SCOPE = dict(owner_hash=digest("private-owner"), batch_id="batch-001", fund_code="008888", cutoff=CUTOFF)


def packet(value, *, multi=False):
    return dict(format=freeze.MULTI if multi else freeze.SINGLE, input=value, input_hash=digest(value))


@pytest.fixture
def args():
    data = dict(fund_code="008888", information_cutoff=CUTOFF, as_of="2026-12-16T11:08:00+08:00",
                documents=[dict(id="x", body="公告" * 2500)], facts={"nav": "1.1"})
    packets = {"T1": packet(data)}
    for horizon in freeze.PERIODS[1:]:
        packets[horizon] = packet(dict(data=deepcopy(data), horizon_id=horizon,
                                      dates={"horizonId": horizon}, analysis_policy={"version": 1}), multi=True)
    return dict(SCOPE, root=freeze.MemoryStore(), packets=packets, references=[{
        "source_version_id": digest("source"), "fact_version_id": digest("fact"), "receipt_id": digest("receipt")}],
        model_version="v1", rule_version="r1", calculation_version="c1", pending=[],
        published_at="2026-12-16T12:20:00+08:00")


def test_four_periods_one_base_and_same_content_across_sessions(args):
    root = args["root"]
    key = freeze.freeze_manifest(**args)
    before = dict(root.objects)
    assert freeze.freeze_manifest(**args) == key
    replacement = freeze.freeze_manifest(**dict(args, batch_id="batch-002", model_version="v2"))
    assert replacement != key and root.objects == before and len(root.manifests) == 2
    result = freeze.read_manifest(key, **SCOPE, root=root)
    assert len({v["reference"]["manifest"] for v in result["periods"].values()}) == 1
    assert result["packets"] == args["packets"] and result["model_version"] == "v1"
    assert "owner_hash" not in result and "private-owner" not in canonical(result)
    result["packets"]["T1"]["input"]["facts"]["nav"] = "changed"
    assert result["packets"]["T5_V1"]["input"]["data"]["facts"]["nav"] == "1.1"
    assert freeze.read_manifest(key, **SCOPE, root=root)["packets"] == args["packets"]


def test_period_specific_change_and_references_are_frozen(args):
    root = args["root"]
    first = freeze.freeze_manifest(**args)
    changed = args["packets"]["T5_V1"]["input"]
    changed["data"]["facts"]["nav"] = "3.2"
    args["packets"]["T5_V1"] = packet(changed, multi=True)
    args["references"][0]["fact_version_id"] = digest("correction")
    second = freeze.freeze_manifest(**args)
    assert second != first
    original = freeze.read_manifest(first, **SCOPE, root=root)
    corrected = freeze.read_manifest(second, **SCOPE, root=root)
    assert original["references"] != corrected["references"]
    assert original["packets"]["T5_V1"]["input"]["data"]["facts"]["nav"] == "1.1"
    assert corrected["packets"] == args["packets"]


@pytest.mark.parametrize("changed", [{"owner_hash": digest("other")}, {"batch_id": "different"},
                                     {"fund_code": "002112"}, {"cutoff": "2026-12-16T07:00:00+08:00"}])
def test_cannot_cross_owner_fund_batch_or_cutoff(args, changed):
    key = freeze.freeze_manifest(**args)
    with pytest.raises(ValueError, match="BINDING"):
        freeze.read_manifest(key, **(SCOPE | changed), root=args["root"])


@pytest.mark.parametrize("field,bad", [
    ("fund_code", "002112"), ("owner_hash", digest("another")), ("owner_user_id", "private-owner"),
    ("information_cutoff", "2026-12-16T07:00:00+08:00"), ("job_id", "another-batch"),
    ("scope", {"fundCode": "017437"}), ("binding", {"informationCutoff": "2026-12-16T07:00:00+08:00"}),
])
def test_each_period_checks_its_own_scope_before_writing(args, field, bad):
    later = args["packets"]["M6_V1"]["input"]
    later["data"][field] = bad
    args["packets"]["M6_V1"] = packet(later, multi=True)
    with pytest.raises(ValueError, match="FUND_MANIFEST_"):
        freeze.freeze_manifest(**args)
    assert not args["root"].manifests and not args["root"].objects


@pytest.mark.parametrize("field,bad", [
    ("published_at", "2026-12-16T00:29:00+08:00"), ("cutoff", "2026-12-16T00:30:00"),
    ("model_version", "latest"), ("calculation_version", ""), ("owner_hash", "unsafe"),
    ("batch_id", "../batch"), ("references", []), ("references", [dict.fromkeys(freeze.FIELDS, "latest")]),
])
def test_reject_malformed_or_unpinned_metadata(args, field, bad):
    with pytest.raises(ValueError, match="FUND_MANIFEST_"):
        freeze.freeze_manifest(**dict(args, **{field: bad}))
    assert not args["root"].manifests


def test_partial_periods_are_never_inferred(args):
    args["packets"].pop("T5_V1")
    with pytest.raises(ValueError, match="MISSING_PERIOD"):
        freeze.freeze_manifest(**args)
    args["pending"] = ["MISSING:T5_V1", "open-case-17"]
    key = freeze.freeze_manifest(**args)
    assert freeze.read_manifest(key, **SCOPE, root=args["root"])["pending"] == args["pending"]


@pytest.mark.parametrize("issue", ["missing", "corrupt", "manifest"])
def test_missing_or_damaged_objects_never_use_newer_inputs(args, issue):
    store = args["root"]
    old = freeze.freeze_manifest(**args)
    freeze.freeze_manifest(**dict(args, published_at="2026-12-16T13:00:00+08:00"))
    key = next(iter(store.objects))
    if issue == "missing":
        store.objects.pop(key)
    elif issue == "corrupt":
        store.objects[key] += b" "
    else:
        store.manifests[old] += b" "
    with pytest.raises((ValueError, FileNotFoundError)):
        freeze.read_manifest(old, **SCOPE, root=store)


def test_legacy_full_packet_r02_material_archive_and_new_manifest(args, tmp_path, monkeypatch):
    monkeypatch.setattr(shared, "STORE_ROOT", tmp_path / "legacy")
    original = args["packets"]
    data = original["T1"]["input"]
    base = shared.store_data(data, pack_small=True)
    stored = {period: shared.packet_reference(p, base) for period, p in original.items()}
    stored["T1"] = packages.pack_package({"source_file": "input.json", "value": data})
    assert freeze.resolve_packet({"source_file": "input.json", "value": data}) == original["T1"]
    assert freeze.resolve_packet(data) == original["T1"]
    assert freeze.resolve_packet(stored["T1"]) == original["T1"]
    key = freeze.freeze_manifest(**dict(args, packets=stored))
    assert freeze.read_manifest(key, **SCOPE, root=args["root"])["packets"] == original
    assert freeze.resolve_packet(original["T1"]) == original["T1"]


def test_old_ungrouped_base_is_reused_even_when_first_period_is_full(args, tmp_path, monkeypatch):
    monkeypatch.setattr(shared, "STORE_ROOT", tmp_path / "old")
    monkeypatch.setattr(freeze, "ROOT", tmp_path / "evidence")
    args.pop("root")
    original = deepcopy(args["packets"])
    base = shared.store_data(original["T1"]["input"], pack_small=False)
    args["packets"]["T5_V1"] = shared.packet_reference(original["T5_V1"], base)
    before = set(shared.STORE_ROOT.rglob("*.json"))
    result = freeze.read_manifest(freeze.freeze_manifest(**args), **SCOPE)
    assert {v["reference"]["manifest"] for v in result["periods"].values()} == {base}
    assert result["packets"] == original
    assert set(shared.STORE_ROOT.rglob("*.json")) == before


def test_isolated_references_can_be_reused_without_fallback(args):
    store = args["root"]
    prior = freeze.read_manifest(freeze.freeze_manifest(**args), **SCOPE, root=store)
    packets = {name: record["reference"] for name, record in prior["periods"].items()}
    with pytest.raises(FileNotFoundError):
        freeze.freeze_manifest(**dict(args, packets=packets, source_root=freeze.MemoryStore()))
    assert len(store.manifests) == 1
    objects = dict(store.objects)
    key = freeze.freeze_manifest(**dict(args, batch_id="second", packets=packets, source_root=store))
    assert objects == store.objects and len(store.manifests) == 2
    assert freeze.read_manifest(key, **dict(SCOPE, batch_id="second"), root=store)["packets"] == args["packets"]


def test_default_uses_existing_r02_store_and_short_circuits_repeat(args, tmp_path, monkeypatch):
    monkeypatch.setattr(shared, "STORE_ROOT", tmp_path / "objects")
    monkeypatch.setattr(freeze, "ROOT", tmp_path / "evidence")
    args.pop("root")
    key = freeze.freeze_manifest(**args)
    count = len(list(shared.STORE_ROOT.rglob("*.json")))
    assert shared.store_data(args["packets"]["T1"]["input"], pack_small=True)
    assert count == len(list(shared.STORE_ROOT.rglob("*.json")))
    assert freeze.read_manifest(key, **SCOPE)["packets"] == args["packets"]


def test_old_release_packet_and_referenced_archive_replay(args):
    class FakeDB:
        def __init__(self):
            self.rows = {}

        def execute(self, sql, params):
            if "payloads" in params:
                self.rows.update(zip(params["ids"], params["payloads"], strict=True))
                result = [(key,) for key in params["ids"]]
            else:
                result = [(key, self.rows[key]) for key in params["ids"] if key in self.rows]
            return type("Result", (), {"all": lambda _: result})()

    evidence = ReleaseEvidence(FakeDB())
    original = args["packets"]["T1"]
    old = {"canonical_json": canonical(dict(packet=original, data=original["input"]))}
    archive = evidence.write_archive({"source_packets": {"T1": old}})
    ref = archive["source_packets"]["T1"]
    assert freeze.resolve_packet(old) == original
    assert freeze.resolve_packet(ref, release_evidence=evidence) == original
    key = freeze.freeze_manifest(**dict(args, packets=dict(args["packets"], T1=ref), release_evidence=evidence))
    assert freeze.read_manifest(key, **SCOPE, root=args["root"])["packets"] == args["packets"]
    with pytest.raises(ValueError, match="RELEASE_REF"):
        freeze.resolve_packet(dict(ref, packet=original), release_evidence=evidence)
    with pytest.raises(ValueError, match="RELEASE_READER"):
        freeze.resolve_packet(ref)
    with pytest.raises(ValueError, match="RELEASE_DATA"):
        freeze.resolve_packet({"canonical_json": canonical(dict(packet=original, data={}))})


def test_concurrent_identical_freezes_publish_one_manifest(args, tmp_path):
    barrier = Barrier(3)

    def save(_):
        barrier.wait(timeout=5)
        return freeze.freeze_manifest(**dict(args, root=tmp_path))

    with ThreadPoolExecutor(max_workers=3) as pool:
        keys = list(pool.map(save, range(3)))
    assert len(set(keys)) == 1 and len(list((tmp_path / "manifests").rglob("*.json"))) == 1
    assert not list(tmp_path.rglob("*.tmp"))
    assert freeze.read_manifest(keys[0], **SCOPE, root=tmp_path)["packets"] == args["packets"]


def test_temporary_tamper_before_publish_never_exposes_partial_manifest(tmp_path, args, monkeypatch):
    original = Path.read_bytes

    def changed(path):
        raw = original(path)
        return raw + b"x" if "manifests" in path.parts and path.suffix == ".tmp" else raw

    monkeypatch.setattr(Path, "read_bytes", changed)
    with pytest.raises(ValueError, match="TEMPORARY_CHANGED"):
        freeze.freeze_manifest(**dict(args, root=tmp_path))
    assert not list((tmp_path / "manifests").rglob("*.json"))


def test_wrong_horizon_with_rehashed_archive_still_rejected(args):
    store = args["root"]
    key = freeze.freeze_manifest(**args)
    value = store.get(key, kind="manifests")
    value["periods"]["T5_V1"] = value["periods"]["T20_V1"]
    forged = store.put(value, kind="manifests")
    assert sha256(store.manifests[forged]).hexdigest() == forged
    with pytest.raises(ValueError, match="HORIZON"):
        freeze.read_manifest(forged, **SCOPE, root=store)
