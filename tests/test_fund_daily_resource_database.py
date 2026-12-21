"""R01 / T02 只用隔离的目录元数据和系统目录查询回执。"""

import ctypes
import json
import os
import stat
from copy import deepcopy
from unittest.mock import MagicMock

import pytest
from app.services import fund_daily_resource_database as db
from app.services import fund_daily_storage as storage


@pytest.fixture
def observed(monkeypatch):
    def _read(role):
        return {"id": role, "logical_bytes": 200, "table_bytes": 100, "index_bytes": 30,
                "tables": {"sample": [7, 100, 30]}, "error": None}

    def _disk():
        return {"allocated_bytes": 1000, "errors": [], "files": {
            "main": {"id": "1:2", "drive": "C:", "allocated_bytes": 100},
            "data": {"id": "3:4", "drive": "D:", "allocated_bytes": 900},
        }}

    monkeypatch.setattr(db, "_database", _read)
    monkeypatch.setattr(db, "_virtual_disk", _disk)
    return db.sample()


def test_separate_logical_physical_and_drive_changes(observed):
    end = json.loads(json.dumps(observed))
    end["databases"]["java"].update(logical_bytes=250, table_bytes=110, index_bytes=28,
                                    tables={"sample": [7, 110, 28]})
    disk = end["virtual_disk"]
    disk["files"]["main"]["allocated_bytes"] += 14
    disk["files"]["data"]["allocated_bytes"] -= 50
    disk["allocated_bytes"] -= 36
    diff = db.difference(observed, end)
    assert (diff["status"], diff["errors"]) == ("OK", [])
    assert diff["logical_delta_bytes"] == 50
    assert diff["physical_delta_bytes"] == -36
    assert diff["physical_d_delta_bytes"] == -50
    assert diff["databases"]["java"] == {
        "logical_delta_bytes": 50, "table_delta_bytes": 10, "index_delta_bytes": -2, "other_delta_bytes": 42,
        "changed_tables": {"sample": {"table_delta_bytes": 10, "index_delta_bytes": -2}},
    }
    assert db.difference(observed, observed)["physical_delta_bytes"] == 0


@pytest.mark.parametrize("start", [None, {}, {"schema_version": 0}, {"schema_version": 1}])
def test_missing_endpoint_not_counted_as_zero(observed, start):
    diff = db.difference(start, observed)
    assert diff["status"] == "MISSING"
    assert diff["logical_delta_bytes"] is diff["physical_delta_bytes"] is None


def test_reversed_or_damaged_endpoints(observed):
    old = deepcopy(observed)
    old.update(started_at="2020-12-17T01:01:01+08:00", finished_at="2020-12-17T01:02:01+08:00")
    diff = db.difference(observed, old)
    assert diff["status"] == "MISSING" and "TIME_REVERSED" in diff["errors"]
    old.update(databases=None, virtual_disk=None)
    assert db.difference(old, observed)["status"] == "MISSING"


def test_replaced_disk_and_database_incomparable(observed):
    end = deepcopy(observed)
    end["virtual_disk"]["files"]["data"]["id"] = "9:0"
    end["databases"]["java"]["id"] = "replaced"
    diff = db.difference(observed, end)
    assert diff["status"] == "PARTIAL"
    assert diff["logical_delta_bytes"] is diff["physical_delta_bytes"] is None
    assert diff["databases"]["python"]["logical_delta_bytes"] == 0
    assert "virtual_disk.IDENTITY_CHANGED" in diff["errors"]


def test_duplicate_database_and_disk_excluded(observed):
    observed["databases"]["java"]["id"] = "python"
    observed["virtual_disk"]["files"]["data"]["id"] = "1:2"
    diff = db.difference(observed, observed)
    assert "DUPLICATE_DATABASE" in diff["errors"]
    assert diff["logical_delta_bytes"] is diff["physical_delta_bytes"] is None


@pytest.mark.parametrize("table", [[8, 100, 30], [7, 101, 30], [7, None, 30], [7]])
def test_table_recreated_or_incomplete_does_not_invalidate_whole_db(observed, table):
    end = deepcopy(observed)
    end["databases"]["python"]["tables"]["sample"] = table
    diff = db.difference(observed, end)
    assert diff["logical_delta_bytes"] == 0
    assert diff["databases"]["python"]["table_delta_bytes"] is None
    assert diff["status"] == "PARTIAL"


def test_offline_no_paths_or_credentials(monkeypatch):
    def _unavailable(*args):
        raise PermissionError("sensitive-content")

    monkeypatch.setattr(db, "_engine", _unavailable)
    monkeypatch.setattr(db, "_disk_paths", _unavailable)
    snap = db.sample()
    assert "sensitive-content" not in json.dumps(snap)
    assert "java.PermissionError" in snap["errors"]
    assert snap["status"] == "MISSING"
    assert db.difference(snap, snap)["status"] == "MISSING"


def test_read_only_limited_catalog_access_and_java_disposal(monkeypatch):
    engine = MagicMock()
    conn = engine.connect.return_value.__enter__.return_value
    stmt = conn.execute.return_value.mappings.return_value
    stmt.one.return_value = {"datname": "secret", "oid": 1, "cluster_id": "private", "bytes": 200}
    stmt.all.return_value = [{"oid": i, "relname": str(i), "table_bytes": 2, "index_bytes": 1}
                             for i in range(db._LIMIT + 1)]
    monkeypatch.setattr(db, "_engine", lambda role: engine)
    result = db._database("java")
    engine.dispose.assert_called_once()
    calls = conn.execute.call_args_list
    assert "READ ONLY" in str(calls[0].args[0])
    assert "lock_timeout" in str(calls[1].args[0])
    assert "pg_database_size" in str(calls[2].args[0])
    assert "pg_catalog.pg_class" in str(calls[3].args[0])
    assert calls[3].args[1]["limit"] == db._LIMIT + 1
    assert result["error"] == "TABLE_LIMIT" and result["table_bytes"] is None
    assert "secret" not in json.dumps(result) and "private" not in json.dumps(result)


def test_disk_uses_allocation_and_rejects_missing_or_aliased_file(tmp_path, monkeypatch):
    main, data = tmp_path / "main.vhdx", tmp_path / "data.vhdx"
    main.touch()
    monkeypatch.setattr(db, "_disk_paths", lambda: {"main": main, "data": data})
    monkeypatch.setattr(db, "_allocation", lambda path, info: 4096)
    assert db._virtual_disk()["allocated_bytes"] is None
    data.touch()
    assert db._virtual_disk()["allocated_bytes"] == 8192
    monkeypatch.setattr(db, "_disk_paths", lambda: {"main": main, "data": main})
    assert db._virtual_disk()["allocated_bytes"] is None


@pytest.mark.parametrize("source", ["_database", "_disk_paths"])
def test_media_errors_propagate(monkeypatch, source):
    def _bad_media(*args):
        raise OSError("hardware")

    monkeypatch.setattr(db, "_database", lambda role: {"logical_bytes": 1, "error": None})
    monkeypatch.setattr(db, source, _bad_media)
    with pytest.raises(OSError):
        db.sample()


@pytest.mark.skipif(os.name != "nt", reason="Windows 稀疏和压缩文件计量")
@pytest.mark.parametrize("flag", [stat.FILE_ATTRIBUTE_SPARSE_FILE, stat.FILE_ATTRIBUTE_COMPRESSED])
def test_windows_compressed_allocation_counts_high_bits(monkeypatch, tmp_path, flag):
    kernel = MagicMock()

    def _size(path, pointer):
        ctypes.cast(pointer, ctypes.POINTER(ctypes.c_uint32))[0] = 4
        return 0xFFFFFFFF

    kernel.GetCompressedFileSizeW.side_effect = _size
    monkeypatch.setattr(ctypes, "WinDLL", lambda *args, **kwargs: kernel)
    assert storage._allocation(tmp_path / "mock", MagicMock(st_file_attributes=flag)) == (5 << 32) - 1
