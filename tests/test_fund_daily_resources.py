"""小样本复核资源计量。使用临时目录和本地模拟数据库，不读取真实账户。"""

import json
import os
import sqlite3
from contextlib import closing
from datetime import datetime, timedelta

import pytest
from app.commands import fund_daily_resources as reports
from app.services.fund_daily_storage import difference, inventory
from app.services.fund_daily_usage import scan_trace, totals, usage
from app.services.fund_exposure_common import read

AT = datetime.fromisoformat("2026-12-16T15:00:00+08:00")
DAY = AT.date()
MAIN = "primary-0001"
CHILD = "child-000002"
OTHER = "other-000003"


def _line(kind, at=AT, **payload):
    return (json.dumps({"timestamp": at.isoformat(), "type": kind, "payload": payload}) + "\n").encode()


def _value(i):
    return dict(input_tokens=i * 10, cached_input_tokens=i * 7, output_tokens=i, total_tokens=i * 11,
                reasoning_output_tokens=i)


def _counter(i, last=1, at=AT):
    return _line("event_msg", at, type="token_count", info={"total_token_usage": _value(i),
                                                            "last_token_usage": _value(last)})


def _header(tid):
    return _line("session_meta", id=tid) + _line("turn_context", model="model-one")


def _home(home):
    (home / "sqlite").mkdir(parents=True)
    (home / "sessions").mkdir()
    stamp = int(AT.timestamp())
    with closing(sqlite3.connect(home / "sqlite/codex.db")) as db, db:
        db.execute("CREATE TABLE automation_runs(automation_id,thread_id,created_at,status)")
        db.execute("INSERT INTO automation_runs VALUES (?,?,?,?)", ("002112", MAIN, stamp * 1000, "done"))
    with closing(sqlite3.connect(home / "state_5.sqlite")) as db, db:
        db.execute("CREATE TABLE threads(id,rollout_path,created_at,updated_at)")
        db.execute("CREATE TABLE thread_spawn_edges(parent_thread_id,child_thread_id)")
        db.execute("INSERT INTO thread_spawn_edges VALUES (?,?)", (MAIN, CHILD))
        for tid in (MAIN, CHILD, OTHER):
            path = home / "sessions" / f"rollout-{tid}.jsonl"
            path.write_bytes(_header(tid) + _counter(1) + _counter(1))
            db.execute("INSERT INTO threads VALUES (?,?,?,?)", (tid, str(path), stamp, stamp))
    return home


def test_incremental_partial_and_no_double_count(tmp_path):
    path = tmp_path / "local.jsonl"
    content = _header(MAIN) + _counter(1) + _counter(1) + _counter(2)[:-1]
    path.write_bytes(content)
    cur, _ = scan_trace(path, MAIN, DAY, None, 4096)
    assert cur["pending"] and totals([cur])["total_tokens"] == 11
    path.write_bytes(content + b"\n")
    cur, _ = scan_trace(path, MAIN, DAY, cur, 4096)
    assert not cur["pending"] and totals([cur])["uncached_input"] == 6
    cur, n = scan_trace(path, MAIN, DAY, cur, 4096)
    assert n == 0 and totals([cur])["events"] == 2
    path.write_bytes(_header(MAIN) + _counter(1))
    cur, _ = scan_trace(path, MAIN, DAY, cur, 4096)
    assert "TRACE_REPLACED" in cur["issues"] and totals([cur])["total_tokens"] == 11


def test_beijing_midnight_reset_and_missing_baseline(tmp_path):
    path = tmp_path / "local.jsonl"
    before = AT.replace(hour=0) - timedelta(seconds=1)
    after = datetime.fromisoformat("2026-12-15T16:00:01+00:00")
    path.write_bytes(_header(MAIN) + _counter(5, 5, before) + _counter(6, at=after) + _counter(1) + _counter(2))
    cur, _ = scan_trace(path, MAIN, DAY, None, 4096)
    assert totals([cur])["total_tokens"] == 22 and "RESET_OR_MISSING" in cur["issues"]
    path.write_bytes(_header(MAIN) + _counter(5))
    cur, _ = scan_trace(path, MAIN, DAY, None, 4096)
    assert "MISSING_BASELINE" in cur["issues"] and totals([cur])["events"] == 0


def test_classify_children_manual_and_budget(tmp_path):
    home = _home(tmp_path)
    first = usage(home, DAY, {}, budget=200)
    assert first["issues"] and first["bytes_read"] <= 200
    result = usage(home, DAY, first["threads"], include_other=True)
    assert result["scheduled"]["total_tokens"] == 22
    assert result["by_role"]["other"]["total_tokens"] == 11
    assert result["funds"]["002112"]["children"] == 1
    result = usage(home, DAY, {}, manual={OTHER: "008888"})
    assert result["by_role"]["manual"]["total_tokens"] == 11 and result["scheduled"]["total_tokens"] == 22


def test_verify_trace_identity_and_not_save_chat(tmp_path):
    home = _home(tmp_path)
    path = home / "sessions" / f"rollout-{CHILD}.jsonl"
    path.write_bytes(_header(MAIN) + _counter(1))
    other = home / "sessions" / f"rollout-{MAIN}.jsonl"
    other.write_bytes(other.read_bytes() + _line("response_item", text="private-sample"))
    result = usage(home, DAY, {})
    assert result["issues"] and result["scheduled"]["total_tokens"] == 11
    assert "private-sample" not in json.dumps(result)
    with pytest.raises(ValueError, match="IDENTITY"):
        scan_trace(other, CHILD, DAY, result["threads"][MAIN], 999)


def test_file_identity_not_logical_length(tmp_path):
    path = tmp_path / "input.json"
    path.write_bytes(b"abc")
    os.link(path, tmp_path / "same.bin")
    result = inventory({"002112": tmp_path}, allocated=lambda p, info: 4096)
    assert result["allocated"] == 4096
    assert sum(b["logical"] for b in result["buckets"]["002112"].values()) == 3
    assert inventory({"002112": tmp_path}, limit=1)["allocated"] is None


def test_window_not_database_plus_virtual_disk():
    first = dict(at="2026-12-16T01:00", drive="D:", free=500, allocated=100, scope=["x"], scope_day="2026-12-16")
    end = dict(first, at="2026-12-16T02:00", free=430, allocated=130, database=60, virtual=60)
    assert difference(None, first)["drive_net"] is None
    result = difference(first, end)
    assert result["drive_net"] == 70 and result["sample_net"] == 30 and result["unassigned"] == 40
    end.update(scope_day="2026-12-17", free=550)
    assert difference(first, end)["sample_net"] is None and difference(first, end)["drive_net"] == -50


def test_repeat_report_and_readback(tmp_path):
    home = _home(tmp_path / "home")
    gate = tmp_path / "work" / ".local-runs" / "daily-recovery"
    path, r = reports.collect(tmp_path / "work", gate, home, AT)
    assert r["delta"]["drive_net"] is None and r["usage"]["bytes_read"] > 0
    _, updated = reports.collect(tmp_path / "work", gate, home, AT + timedelta(minutes=1))
    assert read(path) == updated and updated["usage"]["bytes_read"] == 0
    assert updated["usage"]["scheduled"] == r["usage"]["scheduled"]
    assert updated["delta"]["sample_net"] == 0 and updated["sample_count"] == 2
    assert "区间采样" in path.with_suffix(".md").read_text(encoding="utf-8")


def test_paused_schedule_does_not_hide_prior_misses(tmp_path):
    from app.services.fund_daily_run_audit import audit_runs

    home = _home(tmp_path)
    with closing(sqlite3.connect(home / "sqlite/codex.db")) as db, db:
        db.execute("CREATE TABLE automations(id,status,updated_at,model,reasoning_effort)")
        db.execute("INSERT INTO automations VALUES ('002112','PAUSED',?,'test','xhigh')",
                   (int((AT + timedelta(days=1)).timestamp() * 1000),))
    result = audit_runs(AT + timedelta(days=2), home=home)
    assert [r["status"] for r in result["schedule"] if r["fund_code"] == "002112"] == ["POSSIBLE_MISSED", "PAUSED"]
    assert not any("2026-12-18/002112" in x for x in result["warnings"])


def test_cross_day_fold_and_resume_no_replay(tmp_path):
    home = _home(tmp_path / "home")
    project = tmp_path / "work"
    gate = project / ".local-runs" / "daily-recovery"
    old_path, prior = reports.collect(project, gate, home, AT)
    assert prior["usage"]["scheduled"]["total_tokens"] == 22
    unchanged = old_path.read_bytes()
    late = _counter(2, at=AT.replace(hour=23, minute=58))
    midnight = datetime.fromisoformat("2026-12-16T16:00:01+00:00")
    fresh = _counter(3, at=midnight)
    with (home / "sessions" / f"rollout-{MAIN}.jsonl").open("ab") as stream:
        stream.write(late + fresh)
    with closing(sqlite3.connect(home / "state_5.sqlite")) as db, db:
        db.execute("UPDATE threads SET updated_at=? WHERE id=?", (int(midnight.timestamp()), MAIN))
    directory = project / ".local-runs" / "daily-prediction-20261217-fund-002112"
    directory.mkdir()
    (directory / "input.json").write_bytes(b"k" * 4096)
    _, report = reports.collect(project, gate, home, midnight + timedelta(seconds=1))
    assert report["usage"]["day"] == "2026-12-17"
    assert report["previous_day"]["late_tokens"] == 11 and report["usage"]["scheduled"]["total_tokens"] == 11
    assert report["usage"]["bytes_read"] == len(fresh)
    assert report["month"]["scheduled_observed"] == 44 and report["month"]["days_recorded"] == 2
    assert report["overnight"]["sample_net"] == report["first"]["allocated"]
    assert report["delta"]["sample_net"] is None and old_path.read_bytes() == unchanged
    _, new = reports.collect(project, gate, home, midnight + timedelta(minutes=1))
    assert new["month"]["scheduled_observed"] == 44
    assert new["prior_bytes_read"] == new["usage"]["bytes_read"] == 0
    assert read(old_path) == prior


def test_month_gap_and_existing_future_folder(tmp_path):
    from app.services.fund_daily_storage import snapshot

    project = tmp_path / "work"
    (project / ".local-runs" / "daily-prediction-20261217-fund-002112").mkdir(parents=True)
    first = snapshot(project, AT)
    assert "next_scope" not in first
    second = snapshot(project, AT + timedelta(days=1))
    assert difference(first, second)["sample_net"] is None
    gate = project / ".local-runs" / "daily-recovery"
    home = _home(tmp_path / "home")
    reports.collect(project, gate, home, AT)
    _, after = reports.collect(project, gate, home, AT + timedelta(days=2))
    assert after["previous_day"] == {} and after["overnight"]["drive_net"] is None
    assert "2026-12-17" in after["month"]["days_without_report"]
    assert after["month"]["days_with_usage"] == 1
    assert "2026-12-16" in after["month"]["unconfirmed_days"]


def test_phase_boundaries_and_unknown_are_not_invented(tmp_path, monkeypatch):
    from app.services import fund_daily_resource_phases as phases

    home = _home(tmp_path)
    with (home / "sessions" / f"rollout-{MAIN}.jsonl").open("ab") as stream:
        stream.write(_counter(2, at=AT + timedelta(seconds=40)) + _counter(3, at=AT + timedelta(minutes=1)))
    u = usage(home, DAY, {})
    assert phases.phase_usage(tmp_path, u)["002112"]["tokens"] == {"未能归属": 44}
    gate = {MAIN: ([(AT + timedelta(seconds=12), "开启后")], {})}
    monkeypatch.setattr(phases, "_markers", lambda *args: gate)
    parts = phases.phase_usage(tmp_path, u)["002112"]["tokens"]
    assert parts == {"跨环节待分": 22, "开启前": 11, "开启后": 11}
    assert sum(parts.values()) == u["scheduled"]["total_tokens"]


def test_invalid_clock_and_foreign_carry(tmp_path):
    with pytest.raises(ValueError, match="TIMEZONE"):
        reports.collect(tmp_path, tmp_path, tmp_path, AT.replace(tzinfo=None))
    first = tmp_path / "trace.jsonl"
    first.write_bytes(_header(MAIN) + _counter(1))
    old, _ = scan_trace(first, MAIN, DAY, None, 4096)
    with pytest.raises(ValueError, match="IDENTITY"):
        scan_trace(first, MAIN, DAY + timedelta(days=2), old, 4096)
