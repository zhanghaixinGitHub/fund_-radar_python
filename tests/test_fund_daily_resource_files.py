"""资源采样只使用测试目录、模拟回执和已知的物理字节。"""

import json
import os
from datetime import datetime, timedelta

import pytest
from app.services import fund_daily_resource_files as files
from app.services import fund_daily_resource_periods as periods
from app.services import fund_daily_storage as storage
from app.services.direction_1d_protocol import digest
from app.services.fund_daily_resource_view import disk_lines
from app.services.fund_daily_usage import ZONE
from app.services.fund_exposure_common import save

AT = datetime.now(ZONE).replace(hour=8, minute=0, second=0, microsecond=0)
DAY = str(AT.date())


def _write(path, size=10):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"u" * size)
    return path


def _run(project):
    return project / f".local-runs/daily-prediction-{AT:%Y%m%d}-fund-002112"


def test_immutable_reuse_and_cross_directory_hard_links(tmp_path):
    project = tmp_path / "work"
    scope = files.roots(project)
    a = _write(scope["shared"] / "00" / "one.json", 4096)
    same = _run(project) / "input.json"
    same.parent.mkdir(parents=True)
    os.link(a, same)
    _write(scope["derived"] / "ab" / "derived.json")
    first = storage.snapshot(project, AT)
    assert first["buckets"]["shared"]["shared"]["files"] == 0
    assert first["buckets"]["derived"]["derived"]["files"] == 1
    assert first["duplicate_links"] == 1
    second = storage.snapshot(project, AT + timedelta(seconds=1), prior=first)
    assert second["reused_partitions"] == 2 and second["files_checked"] == 0
    assert storage.difference(first, second)["sample_net"] == 0
    _write(a.parent / "two.json", 10000)
    # 粗粒度文件系统也能检测目录变化。
    stamp = first["index"]["shared/00"][0][-1] + 2_000_000_000
    os.utime(a.parent, ns=(stamp, stamp))
    after = storage.snapshot(project, AT + timedelta(seconds=3), prior=second)
    assert after["reused_partitions"] == 1 and after["buckets"]["shared"]["shared"]["files"] == 1
    delta = storage.difference(first, after)
    assert delta["sample_net"] == delta["by_scope"]["shared"] > 0
    assert "one.json" not in json.dumps(after) and str(tmp_path) not in json.dumps(after)


def test_rotated_logs_and_optional_caches_are_deduplicated(tmp_path):
    project = tmp_path / "work"
    cache = files.roots(project)
    for name in ("cache", "parse", "tests", "temporary", "frontend", "logs"):
        _write(cache[name] / "a", 4096)
    live = _write(project / ".local-runs/workspace-runtime/current.log", 10000)
    _write(live.parent / "run.jar", 10000)
    first = storage.snapshot(project, AT)
    live.rename(live.with_suffix(".log.1"))
    _write(live, 8192)
    end = storage.snapshot(project, AT + timedelta(seconds=1), prior=first)
    d = storage.difference(first, end)
    assert d["by_scope"]["runtime"] == storage._allocation(live, live.stat())
    assert sum(d["by_scope"].values()) == d["sample_net"] == d["accounted_net"]
    assert d["drive_net"] == d["accounted_net"] + d["unassigned"]
    assert end["buckets"]["runtime"]["java"]["files"] == 1
    assert end["buckets"]["runtime"]["runtime_logs"]["files"] == 2
    view = "\n".join(disk_lines({"first": first, "latest": end, "delta": d}))
    assert "| 启动包 | 1 |" in view and "| 日志与运行辅助文件 | 2 |" in view
    assert all(d["by_scope"][key] == 0 for key in ("cache", "parse", "tests", "temporary", "frontend", "logs"))


def test_session_change_does_not_charge_history(tmp_path):
    project = tmp_path / "work"
    project.mkdir()
    sessions = {"trace-a": _write(tmp_path / "trace-a", 4096)}
    first = storage.snapshot(project, AT, sessions=sessions)
    _write(sessions["trace-a"], 16384)
    end = storage.snapshot(project, AT + timedelta(seconds=1), sessions=sessions)
    d = storage.difference(first, end)
    assert d["sessions_net"] == d["accounted_net"] > 0
    sessions["trace-b"] = _write(tmp_path / "trace-b", 10000)
    more = storage.snapshot(project, AT + timedelta(seconds=2), sessions=sessions)
    d = storage.difference(first, more)
    assert d["sessions_net"] is None and d["accounted_net"] == 0
    assert d["issues"] == ["SESSION_SCOPE_INCOMPARABLE"]


def test_incomplete_inventory_and_missing_endpoint(tmp_path, monkeypatch):
    project = tmp_path / "work"
    _write(files.roots(project)["parse"] / "unavailable")
    monkeypatch.setattr(files, "MAX_FILES", 0)
    row = storage.snapshot(project, AT)
    assert row["allocated"] is None and "parse/FILE_LIMIT" in row["issues"]
    last = dict(row, at=(AT + timedelta(seconds=1)).isoformat())
    assert storage.difference(row, last)["unassigned"] is None
    for label in ("at", "free", "drive"):
        first = {k: v for k, v in row.items() if k != label}
        assert storage.difference(first, last)["drive_net"] is None


def test_io_error_is_not_a_zero(tmp_path, monkeypatch):
    project = tmp_path / "work"
    _write(files.roots(project)["parse"] / "cache")
    def fail(*_args):
        raise OSError("BAD_DISK")

    monkeypatch.setattr(files, "_allocation", fail)
    with pytest.raises(OSError, match="BAD_DISK"):
        storage.snapshot(project, AT)


def test_authorized_rerun_uses_receipt_not_directory_name(tmp_path):
    gate = tmp_path / ".local-runs/daily-recovery"
    folder = gate.parent / "new-unique-batch"
    ticket = {"fund_code": "002112", "thread_id": "tid-test-one", "armed_at": AT.isoformat(),
              "independent_rerun": True, "day": DAY, "run_dir": str(folder)}
    save(gate / "funds/002112/armed.json", ticket, share_materials=False)
    assert periods.rerun_info(gate, AT.date())[3] == ["002112/RERUN_DIRECTORY_UNVERIFIED"]
    save(folder / "independent-rerun-budget.json", dict(ticket, mode="AUTHORIZED_INDEPENDENT_RERUN"),
         share_materials=False)
    manual, since, roots, issues = periods.rerun_info(gate, AT.date())
    assert not issues and list(roots.values()) == [folder]
    assert manual == {"tid-test-one": "002112"} and since == {"tid-test-one": AT.isoformat()}


def test_only_matching_stop_confirms_the_run(tmp_path, monkeypatch):
    gate = tmp_path / "daily-recovery"
    base = gate / "funds/002112"
    t = {"day": DAY, "fund_code": "002112", "thread_id": "test-thread", "run_dir": "run",
         "armed_at": AT.isoformat()}
    save(base / "armed.json", t, share_materials=False)
    row = dict(fund_code="002112", status="DISPATCHED", dispatch_count=1)
    monkeypatch.setattr(periods, "audit_runs", lambda *a, **k: dict(schedule=[row], config_now={}))
    usage = {"day": DAY, "runs": {"scheduled/test-thread": {"code": "002112"}}}
    record = dict(t, key="stale", stop_status="ACCEPTED", phase="STOP")
    path = periods.report_path(base, t)
    save(path, record, share_materials=False)
    assert periods.execution(gate, tmp_path, AT, usage)["002112"]["stop"] == "UNCONFIRMED"
    record["key"] = digest(["002112", DAY, "test-thread", "run", AT.isoformat()])
    save(path, record, replace=True, share_materials=False)
    assert periods.execution(gate, tmp_path, AT, usage)["002112"]["stop"] == "ACCEPTED"
    row.update(dispatch_count=2)
    assert periods.execution(gate, tmp_path, AT, usage)["002112"]["stop"] == "UNCONFIRMED"
