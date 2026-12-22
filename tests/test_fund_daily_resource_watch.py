"""隔离复核登录巡检采样、重试和缺测，不启动生产服务或写入生产账户。"""

from datetime import UTC, timedelta

import pytest
from app.commands import fund_daily_resources as reports
from app.commands import simulation_recovery as command
from app.services import fund_daily_resource_watch as watch
from app.services import fund_daily_storage as storage
from app.services.fund_exposure_common import read, save
from tests.test_fund_daily_resources import AT, _home


@pytest.fixture()
def gate(tmp_path, monkeypatch):
    folder = tmp_path / "work/.local-runs/daily-recovery"
    folder.mkdir(parents=True)
    monkeypatch.setattr(watch, "GATE", folder)
    monkeypatch.setattr(watch, "PROJECT", tmp_path / "work")
    monkeypatch.setenv("FUND_RECOVERY_LOGON", "15400")
    monkeypatch.delenv("FUND_DAILY_RESOURCE_AUTO", raising=False)
    monkeypatch.setattr(watch.recovery, "check_storage", lambda: AT)
    monkeypatch.setattr(watch, "now", lambda: AT.astimezone(UTC))
    monkeypatch.setattr(watch, "_collect", lambda *a: pytest.fail("unexpected observation"))
    return folder


@pytest.mark.parametrize("hour,minute,expected", [(0, 2, "FIRST"), (0, 19, "FIRST"), (0, 20, None),
                                                (0, 34, None), (0, 35, "FIRST"), (2, 39, "FIRST"),
                                                (2, 40, "AFTER_WINDOW"), (23, 40, "EVENING"), (23, 55, None)])
def test_slot(gate, hour, minute, expected):
    assert watch._slot(gate, AT.replace(hour=hour, minute=minute)) == expected


def test_stop_only_after_same_day_settles(gate):
    at = AT.replace(hour=0, minute=40)
    path = gate / "funds/008888/reports" / str(AT.date()) / "execution-quality.json"
    row = dict(day=str(at.date()), fund_code="008888", phase="STOP", stop_checked_at=at.isoformat())
    for change in (dict(phase="ARM"), dict(day="2026-12-14"), dict(fund_code="002112"), {}):
        save(path, row | change, replace=True, share_materials=False)
        assert watch._slot(gate, at + timedelta(minutes=1)) == "FIRST"
        assert watch._slot(gate, at + timedelta(minutes=2)) == ("FIRST" if change else "AFTER_STOP")


@pytest.mark.parametrize("skip", ["no_login", "disabled", "manual", "near_start"])
def test_skip_keeps_original_flow(gate, monkeypatch, skip):
    if skip == "no_login":
        monkeypatch.delenv("FUND_RECOVERY_LOGON")
    elif skip == "disabled":
        monkeypatch.setenv("FUND_DAILY_RESOURCE_AUTO", "0")
    elif skip == "manual":
        manual = gate.parent / "workspace-runtime/recovery-manual-stop.txt"
        manual.parent.mkdir()
        manual.write_text("15401", encoding="utf8")
    else:
        monkeypatch.setattr(watch, "now", lambda: AT.replace(hour=0, minute=29))
    watch.after_recovery()
    assert not (gate / "resource-watch.json").exists()


@pytest.mark.parametrize("failure", ["slow", "failed", "done"])
def test_rate_limit_day_and_status_without_details(gate, monkeypatch, failure):
    events = []

    def observe(folder, at):
        events.append(at)
        if failure == "failed":
            raise RuntimeError("provider-private-value")
        return dict(issues=["shared/ENTRY_LIMIT"] if failure == "slow" else [], sample_count=len(events))

    monkeypatch.setattr(watch, "_collect", observe)
    for minute in (0, 0, 3, 5, 10, 15, 20):
        monkeypatch.setattr(watch, "now", lambda m=minute: AT + timedelta(minutes=m))
        watch.after_recovery()
    row = read(gate / "resource-watch.json")
    assert row["attempts"] == len(events) == (1 if failure == "done" else 3)
    assert "provider-private-value" not in str(row)
    assert row["status"] == {"slow": "PARTIAL", "failed": "FAILED", "done": "RECORDED"}[failure]
    monkeypatch.setattr(watch, "now", lambda: AT + timedelta(days=1))
    watch.after_recovery()
    assert read(gate / "resource-watch.json")["attempts"] == 1


def test_storage_error_stops_without_recording_success(gate, monkeypatch):
    def failing(*args):
        raise OSError("storage")

    monkeypatch.setattr(watch, "_collect", failing)
    with pytest.raises(OSError):
        watch.after_recovery()
    assert not (gate / "resource-watch.json").exists()


def test_missing_first_kept_and_comparable_window_counts_only_later_growth(gate, tmp_path, monkeypatch):
    home = _home(tmp_path / "home")
    project = gate.parent.parent
    make = reports.snapshot

    def limited(*args, **kwargs):
        point = make(*args, **kwargs)
        return dict(point, issues=["tests/FILE_LIMIT"], allocated=None)

    monkeypatch.setattr(reports, "snapshot", limited)
    path, a = reports.collect(project, gate, home, AT)
    assert a["first"]["allocated"] is None
    monkeypatch.setattr(reports, "snapshot", make)
    _, b = reports.collect(project, gate, home, AT + timedelta(minutes=1))
    assert b["first"] == a["first"] and b["delta"]["sample_net"] is None
    assert b["before_comparable"]["sample_net"] is None
    run = gate.parent / "daily-prediction-20261216-fund-008888"
    run.mkdir()
    (run / "result.json").write_bytes(b"f" * 8192)
    _, c = reports.collect(project, gate, home, AT + timedelta(minutes=2))
    assert read(path) == c and c["first"] == a["first"]
    assert c["delta"]["from"] == b["checked_at"] and c["delta"]["sample_net"] > 0
    assert c["delta"]["sample_net"] == c["delta"]["by_scope"]["008888"]
    assert c["usage"]["bytes_read"] == 0 and c["usage"]["scheduled"] == a["usage"]["scheduled"]
    assert "最早采样" in path.with_suffix(".md").read_text(encoding="utf8")


def test_overnight_core_retained_without_certifying_incomplete_extra(gate, monkeypatch):
    from app.services import fund_daily_resource_files as files

    project = gate.parent.parent
    monkeypatch.setattr(files, "expand", lambda *a: {"buckets": {}, "issues": ["tests/FILE_LIMIT"]})
    first = storage.snapshot(project, AT)
    assert first["allocated"] is None and first["next_scope"]["runtime_only"]
    run = gate.parent / "daily-prediction-20261217-fund-008888"
    run.mkdir()
    (run / "result.json").write_bytes(b"q" * 4096)
    end = storage.snapshot(project, AT + timedelta(days=1))
    assert end["allocated"] is None and end["core_allocated"] > 0
    assert storage.difference(first, end)["sample_net"] == end["core_allocated"]
    assert storage.difference(first, dict(end, core_allocated=None))["sample_net"] is None
    assert storage.difference(first, dict(end, scope=["foreign"]))["sample_net"] is None


def test_account_command_only_observes_after_successful_login_cycle(gate, monkeypatch):
    events = []
    monkeypatch.setattr(watch.recovery, "run_cycle", lambda: events.append("account") or {})
    monkeypatch.setattr(watch, "after_recovery", lambda: events.append("resources"))
    assert command.main(["--storage-check"]) == 0 and events == []
    assert command.main(["--apply"]) == 0 and events == ["account", "resources"]
    monkeypatch.setattr(watch, "after_recovery", lambda: (_ for _ in ()).throw(watch.recovery.StorageStop()))
    assert command.main(["--apply"]) == 3


def test_real_collector_with_isolated_login_and_next_day(tmp_path, monkeypatch):
    home = _home(tmp_path / "home")
    project = tmp_path / "work"
    root = project / ".local-runs/daily-recovery"
    root.mkdir(parents=True)
    monkeypatch.setattr(watch, "GATE", root)
    monkeypatch.setattr(watch, "PROJECT", project)
    monkeypatch.setattr(watch.recovery, "check_storage", lambda: AT)
    monkeypatch.setattr(watch.recovery, "run_cycle", lambda: {})
    monkeypatch.setenv("CODEX_HOME", str(home))
    monkeypatch.setenv("FUND_RECOVERY_LOGON", "15400")
    monkeypatch.delenv("FUND_DAILY_RESOURCE_AUTO", raising=False)
    monkeypatch.setattr(reports.database, "sample", None)
    today = root / "reports" / str(AT.date()) / "resource-usage.json"
    for stamp, count in ((AT, 1), (AT + timedelta(minutes=5), 1), (AT.replace(hour=23, minute=44), 2)):
        monkeypatch.setattr(watch, "now", lambda value=stamp: value)
        assert command.main(["--apply"]) == 0
        assert read(today)["sample_count"] == count
    before = today.read_bytes()
    next_day = (AT + timedelta(days=1)).replace(hour=0, minute=3)
    monkeypatch.setattr(watch, "now", lambda: next_day)
    assert command.main(["--apply"]) == 0
    tomorrow = read(root / "reports" / str(next_day.date()) / "resource-usage.json")
    assert tomorrow["sample_count"] == 1 and tomorrow["previous_day"]["late_tokens"] == 0
    assert before == today.read_bytes() and tomorrow["overnight"]["sample_net"] == 0
    assert read(root / "resource-watch.json")["slot"] == "FIRST"
