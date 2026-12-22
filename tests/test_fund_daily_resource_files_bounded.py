"""缩小额度模拟扩展目录超限。只在独立的测试目录取元数据。"""

import json
import os
from datetime import datetime, timedelta
from hashlib import sha256

import pytest
from app.services import fund_daily_resource_files as files
from app.services import fund_daily_storage as storage
from app.services.fund_daily_usage import ZONE

AT = datetime.now(ZONE).replace(hour=8, minute=0, second=0, microsecond=0)


def _put(path, payload=b"data"):
    path.parent.mkdir(exist_ok=True, parents=True)
    path.write_bytes(payload)
    return path


def _top(selected, prefix=""):
    return next(name for n in range(512) if
                (sha256((name := f"{prefix}batch-{n}").encode()).digest()[0] < 16) == selected)


@pytest.mark.parametrize("scope", ["temporary", "tests"])
def test_stable_temp_subset_never_replaces_a_missing_name_with_another(tmp_path, scope):
    project = tmp_path / "work"
    root = files.roots(project)[scope]
    prefix = "suite/" if scope == "tests" else ""
    accepted, skipped = _top(True, prefix), _top(False, prefix)
    _put(root / "direct", b"full")
    _put(root / accepted / "sub" / "selected-file", b"chosen")
    _put(root / skipped / "not-chosen", b"ignored")
    first = storage.snapshot(project, AT)
    assert first["temporary_directories"][scope] == {"selected": 1, "skipped": 1}
    assert first["buckets"][scope][scope]["files"] == 2
    assert first["buckets"][scope][scope]["logical"] == 10
    assert accepted not in json.dumps(first) and skipped not in json.dumps(first)
    _put(root / skipped / "more", b"x" * 8192)
    second = storage.snapshot(project, AT + timedelta(seconds=1), prior=first)
    assert storage.difference(first, second)["sample_net"] == 0
    new = _put(root / accepted / "more", b"x" * 8192)
    end = storage.snapshot(project, AT + timedelta(seconds=2), prior=second)
    assert storage.difference(first, end)["by_scope"][scope] == storage._allocation(new, new.stat())
    tomorrow = storage.snapshot(project, AT + timedelta(days=1), prior=end)
    assert tomorrow["buckets"][scope][scope]["files"] == 0


@pytest.mark.parametrize("budget", ["MAX_NAMES", "MAX_FILES"])
def test_temp_cannot_starve_other_scopes_or_charge_a_partial_hard_link(tmp_path, monkeypatch, budget):
    project = tmp_path / "work"
    roots = files.roots(project)
    monkeypatch.setattr(files, budget, 32)
    selected = roots["temporary"] / _top(True)
    shared = _put(selected / "linked")
    for i in range(36):
        _put(selected / str(i))
    roots["tests"].mkdir(parents=True)
    os.link(shared, roots["tests"] / "sibling")
    for name in ("parse", "frontend", "logs", "cache"):
        _put(roots[name] / "regular")
    _put(roots["shared"] / "f0" / "new")
    trace = _put(tmp_path / "trace")
    sample = storage.snapshot(project, AT, sessions={"a": trace})
    reason = "ENTRY_LIMIT" if budget == "MAX_NAMES" else "FILE_LIMIT"
    assert sample["issues"] == ["temporary/" + reason]
    assert sample["allocated"] is None and "temporary" not in sample["buckets"]
    assert sample["files_checked"] <= files.MAX_FILES and sample["entries_checked"] <= files.MAX_NAMES
    assert sample["sessions"]["files"] == 1
    for name in ("parse", "frontend", "logs", "cache", "tests", "shared"):
        assert sample["buckets"][name][name]["files"] == 1


def test_session_identity_is_reserved_but_the_regular_file_keeps_its_original_priority(tmp_path):
    project = tmp_path / "work"
    path = _put(files.roots(project)["logs"] / "trace")
    sample = storage.snapshot(project, AT, sessions={"a": path})
    assert sample["duplicate_links"] == 1 and sample["sessions"]["files"] == 0
    assert sample["buckets"]["logs"]["logs"]["files"] == 1


def test_large_test_folder_can_use_spare_budget_after_business_files(tmp_path, monkeypatch):
    project = tmp_path / "work"
    roots = files.roots(project)
    monkeypatch.setattr(files, "MAX_FILES", 32)
    for i in range(25):
        _put(roots["tests"] / _top(True, "suite/") / str(i))
    for i in range(10):
        _put(roots["shared"] / "ef" / str(i))
    first = storage.snapshot(project, AT)
    assert first["issues"] == ["tests/FILE_LIMIT"] and first["allocated"] is None
    assert first["buckets"]["shared"]["shared"]["files"] == 10
    second = storage.snapshot(project, AT + timedelta(minutes=5), prior=first)
    assert second["files_checked"] == 25 and second["reused_partitions"] == 1
    assert not second["issues"] and second["buckets"]["tests"]["tests"]["files"] == 25


@pytest.mark.parametrize("budget,limit", [("MAX_FILES", 9), ("MAX_NAMES", 20)])
def test_shards_share_turns_and_resume_only_complete_unchanged_parts(tmp_path, monkeypatch, budget, limit):
    project = tmp_path / "work"
    roots = files.roots(project)
    monkeypatch.setattr(files, budget, limit)
    for scope in ("shared", "derived"):
        for name in ("04", "02", "00", "03", "01"):
            for i in range(2):
                _put(roots[scope] / name / str(i))
    trace = _put(tmp_path / "trace")
    first = storage.snapshot(project, AT, sessions={"a": trace})
    assert first["allocated"] is None and first["issues"] and first["sessions"]["files"] == 1
    assert {"shared/00", "derived/00", "shared/01", "derived/01"} <= first["index"].keys()
    assert first["remaining_shards"] == 10 - len(first["index"]) > 0
    assert all(len(part[1]) == 2 for part in first["index"].values())
    assert first["files_checked"] <= files.MAX_FILES and first["entries_checked"] <= files.MAX_NAMES
    point = first
    for i in range(1, 4):
        after = storage.snapshot(project, AT + timedelta(seconds=i), prior=point, sessions={"a": trace})
        assert after["remaining_shards"] < point["remaining_shards"]
        assert after["files_checked"] <= files.MAX_FILES and after["entries_checked"] <= files.MAX_NAMES
        point = after
        if not after["remaining_shards"]:
            break
    assert not point["issues"] and point["remaining_shards"] == 0
    assert all(point["buckets"][scope][scope]["files"] == 10 for scope in ("shared", "derived"))
    folder = roots["shared"] / "04"
    _put(folder / "third")
    stamp = point["index"]["shared/04"][0][-1] + 2_000_000_000
    os.utime(folder, ns=(stamp, stamp))
    changed = storage.snapshot(project, AT + timedelta(seconds=5), prior=point, sessions={"a": trace})
    assert changed["reused_partitions"] == 9 and changed["buckets"]["shared"]["shared"]["files"] == 11
    tomorrow = storage.snapshot(project, AT + timedelta(days=1), prior=changed)
    assert tomorrow["reused_partitions"] == 0 and set(tomorrow["index"]) == {"shared/00", "derived/00"}


def test_bad_shard_never_removes_other_scopes_or_creates_a_partial_index(tmp_path):
    project = tmp_path / "work"
    roots = files.roots(project)
    _put(roots["shared"] / "00" / "ok")
    _put(roots["shared"] / "de" / "unexpected" / "nested")
    _put(roots["derived"] / "de" / "ok")
    sample = storage.snapshot(project, AT)
    assert sample["issues"] == ["shared/UNEXPECTED_OBJECT"] and sample["remaining_shards"] == 1
    assert "shared/de" not in sample["index"] and sample["allocated"] is None
    assert "shared" not in sample["buckets"] and sample["buckets"]["derived"]["derived"]["files"] == 1
