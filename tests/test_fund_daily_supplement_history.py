import pytest
from app.services import fund_daily_supplement_history as history
from app.services.direction_1d_protocol import digest
from app.services.fund_exposure_common import read, save
from app.services.fund_materials_store import versioned_save


def _row(field, **changes):
    return {"fund_code": "002112", "field": field, "required_date": "2026-11-26",
            "status": "NOT_ATTEMPTED", "summary": "例" * 500, **changes}


def _archive(path, value):
    return path.parent / "versions" / (digest({"source_file": path.name, "value": value}) + ".json")


def test_old_versions_and_new_delta_keep_exact_order_and_content(tmp_path):
    path = tmp_path / "source-rechecks.json"
    first = {"job_id": "one", "items": [_row(str(i)) for i in range(8)]}
    versioned_save(path, first)
    new_items = first["items"][2:] + [first["items"][1], _row("new", status="VERIFIED")]
    second = {"job_id": "one", "items": new_items}
    assert history.save_listing(path, second) == digest(second)
    assert read(path) == second
    assert read(_archive(path, first)) == {"source_file": path.name, "value": first}
    assert read(_archive(path, second)) == {"source_file": path.name, "value": second}
    stored = read(_archive(path, second), resolve_history=False)
    assert stored["depth"] == 1 and stored["patch"]["order"]
    assert _archive(path, second).stat().st_size < _archive(path, first).stat().st_size // 2
    modified_at = path.stat().st_mtime_ns
    history.save_listing(path, second)
    assert path.stat().st_mtime_ns == modified_at


def test_checkpoint_bounds_chain_and_preserves_duplicate_legacy_rows(tmp_path, monkeypatch):
    monkeypatch.setattr(history, "MAX_DELTAS", 2)
    path = tmp_path / "supplement-tasks.json"
    fallback = {"tasks": [_row("same"), _row("same", status="CHANGED")]}
    values = [{"checked_at": str(i), "tasks": [_row(str(j)) for j in range(8)]} for i in range(4)]
    for value in [*values, fallback]:
        history.save_listing(path, value)
    assert [read(_archive(path, v), resolve_history=False)["depth"] for v in values] == [0, 1, 2, 0]
    assert read(path) == fallback
    assert read(_archive(path, fallback), resolve_history=False)["depth"] == 0
    assert [read(_archive(path, v))["value"] for v in values] == values


def test_current_pointer_survives_interrupted_switch_and_retry(tmp_path, monkeypatch):
    path = tmp_path / "supplement-tasks.json"
    before = {"tasks": [_row("one")]}
    after = {"tasks": [_row("one", status="VERIFIED")]}
    history.save_listing(path, before)

    def interrupted(target, value, *, replace=False):
        if target == path:
            raise OSError("injected failure")
        return save(target, value, replace=replace)

    with monkeypatch.context() as patch:
        patch.setattr(history, "save", interrupted)
        with pytest.raises(OSError, match="injected failure"):
            history.save_listing(path, after)
    assert read(path) == before
    assert read(_archive(path, after))["value"] == after
    history.save_listing(path, after)
    assert read(path) == after


def test_readback_rejects_archive_with_incorrect_content_even_with_valid_envelope(tmp_path):
    path = tmp_path / "source-rechecks.json"
    value = {"items": [_row("one")]}
    history.save_listing(path, value)
    archive = _archive(path, value)
    node = read(archive, resolve_history=False)
    node["value"]["items"][0]["status"] = "CHANGED"
    save(archive, node, replace=True)
    with pytest.raises(ValueError, match="SUPPLEMENT_HISTORY_VERSION_CHANGED"):
        read(path)
