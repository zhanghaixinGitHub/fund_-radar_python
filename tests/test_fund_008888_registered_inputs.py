"""登记输入只从已核对象仓读。演练仓不能掩盖原件丢失，异常后也不能泄漏写入路径。"""

from datetime import datetime, timedelta

import pytest
from app.services import daily_shared_inputs as shared
from app.services import fund_008888_sandbox_freeze as freeze
from app.services import fund_workflow_materials as workflow
from app.services.direction_1d_protocol import digest
from app.services.fund_exposure_common import read, save


@pytest.mark.parametrize("fault", [None, "changed", "missing", "late"])
def test_read_registered_source_separately_from_trial_store(tmp_path, monkeypatch, fault):
    root, local, origin = tmp_path / "workflow", tmp_path / "isolated", tmp_path / "origin"
    monkeypatch.setattr(shared, "STORE_ROOT", origin)
    monkeypatch.setattr(workflow, "workflow_root", lambda *_: root)
    monkeypatch.setattr(freeze, "BASE", tmp_path / "trial")
    monkeypatch.setattr(freeze, "check_storage", lambda: None)
    monkeypatch.setenv("FUND_DAILY_SHARED_WRITES", "1")
    data = dict(fund_code="008888", source_hash=digest("registered"), facts=[{"field": "company", "body": "原件"}])
    at = datetime.fromisoformat("2026-12-25T00:30:00+08:00")
    path = root / "materials/008888.json"
    key = root / "candidate.json"
    save(path, data, share_materials=True)
    save(key, data, share_materials=False)
    assert read(path, resolve_shared=False)["storage_format"] == "SHARED_FUND_MATERIALS_V1"
    save(workflow.receipt_path("008888"), dict(
        fund_code="008888", materials_path=str(key), workflow_source_hash=data["source_hash"],
        materials_hash=digest(data), workflow_materials_hash=digest(data),
        checked_at=(at + timedelta(seconds=int(fault == "late"))).isoformat()), share_materials=False)
    if fault == "changed":
        save(path, dict(data, source_hash=digest("changed")), replace=True, share_materials=True)
    if fault == "missing":
        monkeypatch.setattr(shared, "STORE_ROOT", tmp_path / "unavailable")
    with shared.isolated_directory(local):
        if fault:
            with pytest.raises((ValueError, FileNotFoundError)):
                freeze.source_materials(at)
        else:
            assert freeze.source_materials(at) == data
        assert shared._disk_root.get() == local and not local.exists()
        name = shared.put_object({"scope": "trial"})
        assert shared.object_path(name).is_relative_to(local)
    assert shared._disk_root.get() is None
