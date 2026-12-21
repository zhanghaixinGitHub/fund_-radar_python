import pytest
from app.core.config import get_settings
from app.services import daily_shared_inputs as shared
from app.services import fund_materials_store as materials
from app.services import shared_material_packages as packages
from app.services.direction_1d_protocol import digest
from app.services.fund_exposure_common import read, save
from app.services.fund_materials_store import versioned_save


@pytest.fixture
def store(tmp_path, monkeypatch):
    monkeypatch.setattr(materials, "PROJECT", tmp_path)
    monkeypatch.setattr(shared, "STORE_ROOT", tmp_path / "objects")
    return tmp_path


def _bundle():
    return {
        "fund_code": "006730",
        "documents": [{"id": "a", "body": "季报正文" * 1200, "available_at": "2026-11-25T23:00:00+08:00"}],
        "reports": [{"end": "2026-09-30", "holding_count": 10}],
        "market": {"index": {"price": 100}},
        "facts": {"policy": {"source_refs": ["a"]}},
    }


def _archive(path, data):
    record = {"source_file": path.name, "value": data}
    archive = path.parent / "versions" / (digest(record) + ".json")
    if len(str(archive.resolve())) > 210:
        record["source_path"] = str(path.resolve())
        return materials.PROJECT / ".local-runs/material-version-archives" / (digest(record) + ".json")
    return archive


def test_archive_and_current_use_one_version_and_only_add_changed_objects(store):
    path = store / "daily" / "bundle.json"
    first = _bundle()
    assert versioned_save(path, first, share_materials=True) == digest(first)
    current = read(path, resolve_shared=False)
    archived = read(_archive(path, first), resolve_shared=False)
    assert current["manifest"] == archived["manifest"]
    count = len(list(shared.STORE_ROOT.rglob("*.json")))
    assert save(store / "separate.json", first, share_materials=True) == digest(first)
    assert len(list(shared.STORE_ROOT.rglob("*.json"))) == count

    next_document = {"id": "b", "body": "新公告" * 1600, "available_at": "2026-11-26T02:00:00+08:00"}
    second = {**first, "documents": [*first["documents"], next_document]}
    versioned_save(path, second, share_materials=True)
    assert len(list(shared.STORE_ROOT.rglob("*.json"))) == count + 3
    assert read(path) == second
    assert read(_archive(path, first)) == {"source_file": path.name, "value": first}
    assert read(_archive(path, second)) == {"source_file": path.name, "value": second}


def test_current_paths_enable_sharing_while_old_daily_files_read_unchanged(store, monkeypatch):
    monkeypatch.setattr(shared, "PROJECT", store)
    monkeypatch.setattr(get_settings(), "fund_insight_directory", str(store / "insights"))
    daily = store / ".local-runs" / "daily-prediction-20261127" / "worker-evidence" / "006730" / "material.json"
    old = store / ".local-runs" / "daily-prediction-20261126" / "worker-evidence" / "006730" / "material.json"
    manual = store / ".local-runs" / "manual-006730-20261126" / "materials-normalized.json"
    market = store / "insights" / "market-workflow"
    original, approved = market / "materials" / "006730.json", market / "comprehensive-inputs" / "packages" / "p.json"
    value = _bundle()
    save(old, value)
    assert read(old, resolve_shared=False) == value
    for path in (daily, manual, original, approved):
        save(path, value)
        assert read(path, resolve_shared=False)["storage_format"] == packages.FORMAT
        assert read(path) == read(old)


def test_missing_shared_body_raises_and_does_not_change_legacy_value(store):
    path = store / "materials.json"
    old = store / "old.json"
    value = _bundle()
    save(old, value)
    save(path, value, share_materials=True)
    shared.object_path(digest(value["documents"][0]["body"])).unlink()
    with pytest.raises(FileNotFoundError):
        read(path)
    assert read(old) == value


def test_small_rows_use_bounded_blocks_and_keep_order_and_independent_values(store):
    path = store / "materials.json"
    rows = [{"id": str(i), "facts": [{"number": i}]} for i in range(1024)]
    data = {"fund_code": "006730", "documents": [*rows, rows[10]]}
    save(path, data, share_materials=True)
    assert len(list(shared.STORE_ROOT.rglob("*.json"))) <= 257
    restored = read(path)
    assert restored == data
    restored["documents"][10]["facts"][0]["number"] = -1
    assert restored["documents"][-1]["facts"][0]["number"] == 10
    assert read(path) == data
