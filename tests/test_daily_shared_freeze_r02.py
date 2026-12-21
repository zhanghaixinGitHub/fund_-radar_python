"""R02 业务入口与计量。只写独立测试目录，四期模板沿用冻结测试。"""

import json
from copy import deepcopy
from hashlib import sha256
from pathlib import Path

import pytest
from app.commands import fund_daily_shared_check as replay
from app.services import daily_shared_inputs as shared
from app.services import prediction_trial_v2 as trial
from app.services.daily_shared_freeze import verify_saved, write_inputs
from app.services.direction_1d_protocol import canonical, digest
from app.services.fund_daily_storage import _allocation
from app.services.fund_exposure_common import read, save

from test_daily_shared_allocation import _samples
from test_fund_prediction_v2_sources import AT, command
from test_fund_prediction_v2_sources import isolated as isolated


def test_replay_reconciles_allocations_hit_rates_and_no_second_write(tmp_path, monkeypatch):
    _, packets = _samples()
    monkeypatch.setattr(shared, "STORE_ROOT", tmp_path / "production")
    originals = {}
    for period, packet in packets.items():
        path = tmp_path / "legacy" / period / "input.json"
        save(path, packet)
        raw = path.read_bytes()
        originals[period] = dict(bytes=len(raw), allocated=_allocation(path, path.stat()),
                                 file_sha256=sha256(raw).hexdigest(), packet_hash=digest(packet))
    report = replay.measure(tmp_path / "sample", packets, originals)
    assert not shared.STORE_ROOT.exists()
    assert report["measured"]["references"] == 4
    first, again = report["first"], report["repeat"]
    assert first["temporary_peak_bytes"] > 0 and first["temporary_peak_allocated"] is not None
    assert first["temporary_writes"] == first["objects_created"] + 4
    assert first["temporary_write_bytes"] == first["published_bytes"]
    assert first["object_hits"] > 0 and first["read_ms"] > 0 and first["write_ms"] > 0
    assert again["object_hits"] >= first["objects_created"] and not again["allocated_bytes"]
    assert again["avoided_logical_bytes"] == again["full_baseline_bytes"] == 0
    assert report["avoided_logical_bytes"] == first["avoided_logical_bytes"]
    with pytest.raises(ValueError, match="NEW_ISOLATED"):
        replay.measure(tmp_path / "sample", packets, originals)


@pytest.mark.parametrize("rollback", [False, True])
@pytest.mark.parametrize("wrong", ["valid_other_policy", "missing", "drop_hashes"])
def test_four_period_version_pinned_before_first_prepare(tmp_path, monkeypatch, isolated, wrong, rollback):
    inventory, _, _ = isolated
    monkeypatch.setattr(shared, "PROJECT", tmp_path)
    monkeypatch.setattr(shared, "STORE_ROOT", tmp_path / "isolated-objects")
    monkeypatch.setenv("FUND_DAILY_SHARED_WRITES", "0" if rollback else "1")
    folder = tmp_path / ".local-runs/daily-prediction-20261127/freeze"
    results = command.freeze_sources(folder, holdings_provider=lambda: inventory, clock=AT)
    row = results["funds"][0]
    assert row["input_storage"] == ("FULL" if rollback else "SHARED")
    assert row["input_metrics"]["complete"] and set(row["packet_hashes"]) == set(trial.HORIZONS)
    assert not rollback or not shared.STORE_ROOT.exists()
    file = folder / "funds/002112/T5_V1/input.json"
    selection = Path(results["selection_path"])
    if wrong == "missing":
        file.rename(file.with_suffix(".missing"))
    elif wrong == "valid_other_policy":
        packet = read(file)
        packet["input"]["prediction_policy"] = {"new": True}
        packet["input_hash"] = digest(packet["input"])
        save(file, packet, replace=True)
        with pytest.raises(ValueError, match="V2_PERIOD_VERSION"):
            verify_saved(results, folder, code="002112", owner_hash=inventory["owner_hash"])
    else:
        entries = json.loads(selection.read_bytes())
        del entries[0]["packet_hashes"]
        selection.write_text(canonical(entries), encoding="utf-8")
    with pytest.raises(ValueError, match="V2_PERIOD|V2_FREEZE_RECEIPT"):
        trial.prepare_trial(tmp_path / "trial", selection, holdings=inventory, clock=AT)
    assert not (tmp_path / "trial/manifest.json").exists()


def test_sharing_never_reports_a_silent_full_fallback(tmp_path, monkeypatch):
    _, packets = _samples()
    monkeypatch.setattr(shared, "STORE_ROOT", tmp_path / "objects")
    monkeypatch.setattr(shared, "save_packet", lambda p, data, _: save(p, data))
    row = {}
    with pytest.raises(ValueError, match="FELL_BACK"):
        write_inputs(tmp_path / "fund", packets, use_shared=True, row=row)
    assert not row["input_metrics"]["complete"] and row["input_metrics"]["avoided_logical_bytes"] is None
    assert "shared_manifest" not in row


def test_other_base_cannot_be_combined_in_full_mode(tmp_path):
    _, packets = _samples()
    changed = deepcopy(packets["T5_V1"])
    changed["input"]["data"]["nav"] = []
    changed["input_hash"] = digest(changed["input"])
    with pytest.raises(ValueError, match="BASE_MISMATCH"):
        write_inputs(tmp_path, dict(packets, T5_V1=changed), use_shared=False, row={})
    assert not (tmp_path / "T1/input.json").exists()


def test_rollback_applies_to_manual_market_explicit_and_old_references(tmp_path, monkeypatch):
    from app.core.config import get_settings

    monkeypatch.setattr(shared, "PROJECT", tmp_path)
    monkeypatch.setattr(shared, "STORE_ROOT", tmp_path / "objects")
    monkeypatch.setattr(get_settings(), "fund_insight_directory", str(tmp_path / "insights"))
    data, _ = _samples()
    old = tmp_path / "old.json"
    save(old, data, share_materials=True)
    before = {p: p.stat().st_mtime_ns for p in shared.STORE_ROOT.rglob("*.json")}
    monkeypatch.setenv("FUND_DAILY_SHARED_WRITES", "0")
    current = dict(data, nav=[{"price": "9.99"}])
    for path, flag in [(tmp_path / ".local-runs/manual-test/materials-normalized.json", None),
                       (tmp_path / "insights/market-workflow/materials/008888.json", None),
                       (tmp_path / "explicit.json", True)]:
        save(path, current, share_materials=flag)
        assert read(path, resolve_shared=False) == current
    assert read(old) == data
    assert before == {p: p.stat().st_mtime_ns for p in shared.STORE_ROOT.rglob("*.json")}
