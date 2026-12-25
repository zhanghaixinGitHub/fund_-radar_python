"""只启用临时派发库，不发模型请求。测试夹具不填充用量。"""

import json
import os
import sqlite3
from contextlib import closing
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

import pytest
from app.commands import fund_daily_gate as gate
from app.commands import fund_daily_start_check as check
from app.services import fund_008888_desktop_start as entry
from app.services import fund_008888_sandbox_identity as sandbox
from app.services import fund_daily_budget as budget
from app.services import fund_daily_guard as guard
from app.services import fund_daily_token_meter as meter
from app.services import fund_daily_usage as usage
from app.services import fund_exposure_common as common
from app.services import fund_materials_store as store

THREAD = "desktop-008888-test"
SENT = "2026-12-23T00:28:06.738+08:00"
NOW = datetime.fromisoformat("2026-12-23T09:41:21+08:00")


@pytest.fixture
def workspace(tmp_path, monkeypatch):
    work = tmp_path / ".test-tmp" / "d23test01"
    home = work / "home"
    (work / "03-python").mkdir(parents=True)
    (home / "sqlite").mkdir(parents=True)
    monkeypatch.setattr(entry, "PROJECT", tmp_path)
    monkeypatch.setattr(entry, "DAY", NOW.date())
    monkeypatch.setattr(check, "JOINT_FROM", NOW.date())
    for module in (guard, meter, usage):
        monkeypatch.setattr(module, "NATIVE_START", str(NOW.date()))
    monkeypatch.setattr(check, "verify_running_services", lambda: {"python": "a" * 64, "java": "b" * 64})
    monkeypatch.setattr(sandbox, "BASE", tmp_path / "reports")
    monkeypatch.setattr(common, "now", lambda: NOW)
    monkeypatch.setenv("ISOLATED_IMPORT", str(tmp_path))
    monkeypatch.setenv("CODEX_HOME", str(home))
    monkeypatch.setenv("CODEX_THREAD_ID", THREAD)
    monkeypatch.setenv("DISPATCH_EPOCH", "1000")
    monkeypatch.setenv("SIMULATED_DISPATCH", SENT)
    monkeypatch.setenv("FUND_TRIAL", "demo23a")
    monkeypatch.setenv("FUND_DAILY_PROGRESS_GATE", "enforce")
    # configure 用在一次性子进程中。这里逐项登记撤销，不能将测试日界带入其他用例。
    for module, name in ((gate, "PROJECT"), (check, "PROJECT"), (store, "PROJECT"), (budget, "GATE_ROOT"),
                         (gate, "GATE_ROOT"), (guard, "NATIVE_START"), (usage, "NATIVE_START"),
                         (meter, "NATIVE_START"), (check, "JOINT_FROM")):
        monkeypatch.setattr(module, name, getattr(module, name))
    with closing(sqlite3.connect(home / "sqlite/codex.db")) as db, db:
        db.execute("CREATE TABLE automations(id,status)")
        db.execute("CREATE TABLE automation_runs(automation_id,thread_id,created_at,source_cwd,status)")
        db.execute("INSERT INTO automations VALUES('008888','ACTIVE')")
        db.execute("INSERT INTO automation_runs VALUES('008888',?,?,?,'IN_PROGRESS')",
                   (THREAD, int(datetime.fromisoformat(SENT).timestamp() * 1000), str(work)))
    return work


@pytest.mark.parametrize("seconds_before", [113.262, 236.042])
def test_check_waits_for_cutoff_and_gate_keeps_unknown_meter_stopped(workspace, monkeypatch, capsys, seconds_before):
    sent = SENT if seconds_before < 180 else "2026-12-23T00:26:03.958+08:00"
    monkeypatch.setenv("SIMULATED_DISPATCH", sent)
    with closing(sqlite3.connect(workspace / "home/sqlite/codex.db")) as db, db:
        db.execute("UPDATE automation_runs SET created_at=?", (int(datetime.fromisoformat(sent).timestamp() * 1000),))
    seconds = [1000.0]

    def delay(amount):
        seconds[0] += amount

    monkeypatch.setattr(entry, "time", SimpleNamespace(time=lambda: seconds[0], perf_counter=lambda: seconds[0],
                                                      sleep=delay))
    ctx = entry.configure(workspace, "demo23a")
    assert ctx.ticket.is_relative_to(workspace) and ctx.directory.is_relative_to(workspace)
    assert guard.NATIVE_START == meter.NATIVE_START == usage.NATIVE_START == "2026-12-23"
    assert entry._run(ctx, "start_check", ["--fund-code", "008888"]) == 0
    expected = json.loads(capsys.readouterr().out)
    assert expected["initialize"] and expected["joint_review"] and expected["run_dir"] == str(ctx.directory)
    assert float((ctx.here / "waited.txt").read_text("utf8")) == pytest.approx(seconds_before)
    assert not ctx.ticket.exists() and not ctx.trial.exists()
    assert entry._run(ctx, "arm", []) == 0
    armed = json.loads(capsys.readouterr().out)
    assert armed["token_reserve"] == meter.WAIT_POLICY and armed["guard"]["stop_new_work"] is True
    assert armed["guard"]["total_tokens"] is None and not armed["identity"]
    with pytest.raises(ValueError, match="DESKTOP_TRIAL_GUARD"):
        entry._run(ctx, "prediction", ["--initialize-only", "--single-fund", "008888"])
    assert not ctx.trial.exists() and not ctx.directory.exists()


def test_existing_sample_cannot_reinitialize_or_read_another_trial(workspace):
    ctx = entry.configure(workspace, sandbox.folder("2026-12-23", "demo23a"))
    ctx.trial.mkdir(parents=True)
    with pytest.raises(ValueError, match="ALREADY_USED"):
        entry._run(ctx, "start_check", ["--fund-code", "008888"])
    with pytest.raises(ValueError, match="ARM_ORDER"):
        entry._run(ctx, "arm", [])
    with pytest.raises(ValueError, match="BINDING"):
        entry.configure(workspace, "other")
    assert not ctx.ticket.exists()


def test_prediction_starts_one_new_sample_without_passing_formal_session(workspace, monkeypatch, capsys):
    from app.services import fund_008888_sandbox_run as flow

    ctx = entry.configure(workspace, "demo23a")
    ticket = dict(fund_code="008888", day=str(entry.DAY), enabled=True, identity=None,
                  thread_id=THREAD, armed_at=NOW.isoformat(), run_dir=str(ctx.directory),
                  token_reserve=meter.WAIT_POLICY)
    common.save(ctx.ticket, ticket, share_materials=False)
    state = dict(sandbox_only=True, formal=False, status="READY_FOR_DISPATCH")
    args = ["--initialize-only", "--single-fund", "008888"]
    calls = []

    def start(name):
        assert "CODEX_THREAD_ID" not in os.environ and not ctx.trial.exists()
        assert Path.cwd() == store.PROJECT == entry.PROJECT
        calls.append(name)
        ctx.trial.mkdir(parents=True)
        return ctx.trial

    monkeypatch.setattr(guard, "current", lambda *a, **k: dict(stop_new_work=False, supplement_closed=False))
    monkeypatch.setattr(flow, "start", start)
    monkeypatch.setattr(flow, "binding", lambda root: (dict(started_at=NOW.isoformat()), {}, state))
    assert entry._run(ctx, "prediction", args) == 0
    assert json.loads(capsys.readouterr().out)["run_dir"] == str(ctx.directory)
    assert common.read(ctx.directory / "run.json") == state
    assert os.environ["CODEX_THREAD_ID"] == THREAD and store.PROJECT == ctx.here
    with pytest.raises(ValueError, match="PREDICTION"):
        entry._run(ctx, "prediction", args)
    assert calls == ["demo23a"]


@pytest.mark.parametrize("bad", ["work", "home", "source", "day", "thread"])
def test_isolation_checked_before_changing_paths(workspace, monkeypatch, bad):
    old = gate.GATE_ROOT
    if bad == "work":
        workspace = entry.PROJECT.parent
    elif bad == "home":
        monkeypatch.setenv("CODEX_HOME", str(entry.PROJECT))
    elif bad == "source":
        monkeypatch.setenv("ISOLATED_IMPORT", str(Path(os.environ["CODEX_HOME"])))
    elif bad == "thread":
        monkeypatch.setenv("CODEX_THREAD_ID", "")
    else:
        monkeypatch.setattr(common, "now", lambda: NOW.replace(day=24))
    with pytest.raises(ValueError, match="DESKTOP_TRIAL_"):
        entry.configure(workspace, "demo23a")
    assert gate.GATE_ROOT == old
