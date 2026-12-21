"""R05 只使用隔离票据、假业务结果与真实的摘要和版本核验。"""

import io
import json
import os
import shutil
import subprocess
import sys
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
from app.commands import fund_daily_gate as gate
from app.services import fund_daily_budget as budget
from app.services import fund_daily_execution as execution
from app.services import fund_daily_stop_receipt as receipts
from app.services import fund_daily_stop_wait as waiting
from app.services import fund_f04_execution as f04
from app.services.direction_1d_protocol import digest
from app.services.fund_daily_analysis import PERIODS, VERSION
from app.services.fund_daily_commander import Commander
from app.services.fund_daily_quality import HORIZONS
from app.services.fund_daily_scope import select_single_holding, single_run_name
from app.services.fund_exposure_common import read, save
from app.services.prediction_daily_guidance import scheduled_information_cutoff
from app.services.prediction_window_v2 import POLICY

AT = datetime.fromisoformat("2026-12-17T07:00:00+08:00")
EVENT = {"hook_event_name": "Stop", "session_id": "fixture", "turn_id": "turn", "last_assistant_message": "secret"}


def write(path, value):
    save(path, value, replace=True, share_materials=False)


@pytest.fixture
def scenario(tmp_path, monkeypatch, capsys, request):
    code = getattr(request, "param", "008888")
    base = tmp_path / ".local-runs"
    root = base / "daily-recovery"
    folder = root / "funds" / code
    path = folder / "armed.json"
    directory = base / single_run_name(AT, code)
    clock = [AT + timedelta(minutes=2)]
    monkeypatch.setattr(gate, "PROJECT", tmp_path)
    monkeypatch.setattr(gate, "GATE_ROOT", root)
    monkeypatch.setattr(budget, "GATE_ROOT", root)
    monkeypatch.setattr(gate, "now", lambda: clock[0])
    monkeypatch.setattr("app.services.fund_materials_store.PROJECT", tmp_path)
    monkeypatch.setattr("app.services.prediction_trial_v2.storage_check", lambda _: None)
    monkeypatch.setenv("CODEX_THREAD_ID", "fixture")
    monkeypatch.setenv("FUND_DAILY_PROGRESS_GATE", "observe")
    window = {"generation_policy": POLICY, "window_open_at": AT.replace(hour=0).isoformat(),
              "deadline_at": (AT + timedelta(hours=3)).isoformat(), "base_nav_date": "2026-12-17",
              "target_nav_date": "2026-12-18"}
    cutoff = scheduled_information_cutoff(window, code).isoformat()
    state = dict(scope=[code], scope_selection=select_single_holding(code, [code]), owner_user_id="test",
                 checked_at=AT.isoformat(), window=window, supplement_run_id="job", status="CLOSED",
                 commander_status="SUCCEEDED")
    write(directory / "run.json", state)
    args = SimpleNamespace(fund_code=code, thread_id="fixture", run_dir=None, rerun_current_window=False)
    gate.arm(args, AT, directory.name, path)
    capsys.readouterr()
    ticket = read(path)
    assert ticket["stop_protocol"] == receipts.PROTOCOL
    binding = ticket["identity"]
    storage = {"status": "PASSED", "counts": {}}
    quality = dict(passed=True, issues=[], fund_code=code, information_cutoff=cutoff, rating={"score": 1},
                   refresh={"done": True}, ledger={"done": True, "cross_market": True},
                   release=dict(release_id="verified", periods=sorted(HORIZONS), market={"done": True},
                                analysis=dict(version=VERSION, fund_code=code, cutoff=cutoff, basis_hash="input",
                                              metrics={"sample": 1}, periods=dict.fromkeys(PERIODS, True))))
    control = dict(identity=binding, status="SUCCEEDED", assignments={},
                   events=[{"action": "FINISH", "at": (AT + timedelta(minutes=1)).isoformat()}])
    live = dict(commander_identity=binding, commander_fingerprint="version", holdings_results_verified=True,
                daily_quality=quality, original_storage=storage, checked_at=AT.isoformat())
    write(directory / "commander.json", control)
    write(directory / "commander-live-check.json", live)
    snapshot = dict(identity=binding, status="SUCCEEDED", can_finish=True, live_verified=True,
                    verification_fingerprint="version", funds=[dict(fund_code=code, action="COMPLETE")],
                    original_storage=storage, next_action="FINISH")
    original = directory / "originals/doc.pdf"
    original.parent.mkdir(parents=True)
    original.write_bytes(b"fixture")
    prepared = AT + timedelta(seconds=65)
    ready = receipts.receipt_path(folder, ticket)

    def seal(phase="finish"):
        write(directory / "commander-next.json", {**snapshot, "daily_quality": quality,
                                                   "checked_at": (AT + timedelta(minutes=1)).isoformat()})
        receipts.prepare_for_active(directory, snapshot, phase, prepared)

    def hook(event=EVENT):
        monkeypatch.setattr(sys, "argv", ["gate", "--action", "hook", "--fund-code", code])
        monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(event)))
        gate.main()
        return json.loads(capsys.readouterr().out)

    def no_heavy_work(*args, **kwargs):
        pytest.fail("Stop should not execute heavy reads")

    monkeypatch.setattr(Commander, "snapshot", no_heavy_work)
    monkeypatch.setattr(execution, "build_report", no_heavy_work)
    monkeypatch.setattr(execution, "audit_runs", no_heavy_work)
    return SimpleNamespace(**locals())


@pytest.mark.parametrize("scenario", ["002112", "008888", "017437"], indirect=True)
def test_valid_real_entry_requires_verify_finish_and_bound_callback(scenario):
    s = scenario
    s.seal()
    report = execution.report_path(s.folder, s.ticket)
    key = digest([s.code, s.ticket["day"], "fixture", str(s.directory), s.ticket["armed_at"]])
    write(report, dict(key=key, binding_hash=digest(s.binding), stop_status="PENDING_STOP"))
    report.with_suffix(".md").write_text("# 报告\n\n**结束钩子　等待**\n保留正文", "utf-8")
    assert s.hook() == {}
    closed = read(s.path)
    check = read(s.folder / "last-stop-check.json")
    assert not closed["enabled"] and check["accepted"] and closed["accepted_at"] == check["checked_at"]
    assert read(report)["stop_status"] == "ACCEPTED" and read(report)["checked_at"] == check["checked_at"]
    assert report.with_suffix(".md").read_text("utf-8").endswith("保留正文")
    with pytest.raises(ValueError, match="STOP_WRAPPER_UNCONFIRMED"):
        f04._stop({}, s.folder, closed, s.clock[0])
    wrapper = dict(stage="RESPONSE_VALIDATED", invocation_id=check["invocation_id"], fund_code=s.code, elapsed_ms=10)
    (s.folder / "last-hook-wrapper.json").write_text(json.dumps(wrapper), "utf-8")
    assert f04._stop({}, s.folder, closed, s.clock[0])["accepted"]
    assert gate.callback_health(s.folder, closed, s.clock[0])["stage"] == "RESPONSE_VALIDATED"
    assert "secret" not in (s.folder / "last-hook-invocation.json").read_text("utf-8")


@pytest.mark.parametrize("fault", ["missing", "expired", "old_verify", "changed", "tampered", "original",
                                   "wrong_scope", "wrong_ticket", "future", "checkpoint", "no_finish",
                                   "bad_live", "bad_quality", "pending", "no_turn", "same_size", "bad_marker"])
def test_invalid_receipts_never_pass(scenario, fault):
    s = scenario
    if fault == "no_finish":
        s.control["events"] = []
    if fault == "pending":
        s.control["pending_receipts"] = {s.code: {"work": "pending"}}
    if fault == "bad_live":
        s.live["holdings_results_verified"] = False
    if fault == "bad_quality":
        s.live["daily_quality"]["issues"] = ["missing"]
    if fault == "old_verify":
        s.live["checked_at"] = (AT - timedelta(seconds=1)).isoformat()
    write(s.directory / "commander.json", s.control)
    write(s.directory / "commander-live-check.json", s.live)
    if fault != "missing":
        s.seal("checkpoint" if fault == "checkpoint" else "finish")
    if fault == "expired":
        s.clock[0] = AT + timedelta(minutes=8)
    if fault == "future":
        s.clock[0] = AT + timedelta(seconds=46)
    if fault == "tampered":
        s.ready.write_bytes(b'{"hash":"bad","payload":{}}')
    if fault == "changed":
        write(s.directory / "commander-live-check.json", {**s.live, "commander_fingerprint": "changed"})
    if fault == "same_size":
        file = s.directory / "commander-next.json"
        old = file.stat()
        file.write_bytes(file.read_bytes().replace(b"version", b"revised"))
        os.utime(file, ns=(old.st_atime_ns, old.st_mtime_ns))
    if fault == "original":
        s.original.write_bytes(b"mutated")
    if fault == "wrong_scope":
        write(s.directory / "run.json", {**s.state, "owner_user_id": "other"})
    if fault == "wrong_ticket":
        gate._save_ticket(s.path, {**s.ticket, "armed_at": (AT + timedelta(seconds=2)).isoformat()})
    if fault == "bad_marker":
        write(s.folder / "active-session.json", {"enabled": True, "fund_code": s.code})
    result = s.hook({**EVENT, "turn_id": None} if fault == "no_turn" else EVENT)
    assert result["decision"] == "block"
    assert not read(s.folder / "last-stop-check.json")["accepted"] and read(s.path)["enabled"]


@pytest.mark.parametrize("terminal", ["late", "slow", "missing_twice", "other"])
def test_terminal_branches(scenario, monkeypatch, terminal):
    s = scenario
    monkeypatch.setenv("FUND_DAILY_PROGRESS_GATE", "enforce")
    if terminal == "other":
        assert s.hook({**EVENT, "session_id": "different"}) == {}
        assert not (s.folder / "last-stop-check.json").exists()
        return
    if terminal == "late":
        s.seal()
        s.clock[0] = AT + timedelta(minutes=120)
    if terminal == "slow":
        s.seal()
        monkeypatch.setenv("FUND_DAILY_CALLBACK_UNTIL", "1")
    if terminal == "missing_twice":
        assert s.hook()["decision"] == "block"
    assert s.hook()["continue"] is False
    check = read(s.folder / "last-stop-check.json")
    assert not check["accepted"] and check["status"] == {
        "late": "PAUSED_TIME_LIMIT", "slow": "BLOCKED_SLOW_CHECK",
        "missing_twice": "PAUSED_NO_PROGRESS"}[terminal]
    assert "accepted_at" not in read(s.path) and read(s.path)["armed_at"] == s.ticket["armed_at"]


@pytest.mark.parametrize("reason", ["retry", "deadline", "lock", "worker", "changed", "outside"])
def test_program_waits_without_model_or_deadline_reset(scenario, reason, monkeypatch):
    s = scenario
    elapsed = [0.0]
    instant = receipts.deadline(s.ticket) - timedelta(seconds=1) if reason == "deadline" else AT
    step = {"awaiting_worker": True}
    if reason in {"retry", "outside"}:
        step = {"retry_at": (instant + timedelta(seconds=1 if reason == "retry" else 7200)).isoformat()}
    if reason == "lock":
        step = {"busy_lock": "FUND"}
    monkeypatch.setattr(waiting, "busy_lock", lambda _: reason == "lock" and elapsed[0] < 1)

    def advance(seconds):
        elapsed[0] += seconds
        if reason == "changed":
            write(s.path, {**s.ticket, "thread_id": "other"})

    result = waiting.wait_for_signal(s.path, s.ticket, step, seconds=2, timer=lambda: elapsed[0],
                                     clock=lambda: instant + timedelta(seconds=elapsed[0]), sleeper=advance)
    assert result == {"retry": "RETRY_DUE", "deadline": "EXPIRED", "lock": "CHANGED",
                      "worker": "STILL_WAITING", "changed": "TICKET_CHANGED", "outside": "OUTSIDE_WINDOW"}[reason]
    assert elapsed[0] <= (1 if reason == "deadline" else 2)


@pytest.mark.parametrize("action", ["ok", "no_pass", "wrong_id", "exit", "timeout"])
def test_real_powershell_boundary(tmp_path, action):
    if not shutil.which("pwsh.exe"):
        pytest.skip("Windows PowerShell 7 required")
    source = Path(__file__).resolve().parents[2] / "fund-single-daily-stop-hook.ps1"
    if not source.is_file():
        pytest.skip("Workspace script required")
    code = "008888"
    hook = tmp_path / source.name
    script = source.read_text("utf-8-sig")
    if action == "timeout":
        # 只缩短测试副本的内部看门时间。使用真实子进程等待和终止路径。
        script = script.replace("50000L - $timer.ElapsedMilliseconds", "2300L - $timer.ElapsedMilliseconds")
    hook.write_text(script, "utf-8-sig")
    base = tmp_path / "03-python"
    folder = base / ".local-runs/daily-recovery/funds" / code
    module = base / "app/commands"
    module.mkdir(parents=True)
    (base / "app/__init__.py").write_text("", "utf-8")
    (module / "__init__.py").write_text("", "utf-8")
    # 只在独立测试目录加载模拟模块，模拟不同输出与进程故障，不访问真实票据。
    (module / "fund_daily_gate.py").write_text("""
import json, os, sys, time
from pathlib import Path
root = Path('.local-runs/daily-recovery/funds/008888')
event = json.load(sys.stdin)
assert "last_assistant_message" not in event
iid = os.environ['FUND_DAILY_CALLBACK_ID']
def put(name, data):
    (root/name).write_text(json.dumps({"payload":data}), "utf-8")
put("last-hook-invocation.json", {"invocation_id":iid,"session_id":"fixture"})
action = os.environ['R05_TEST']
if action == "exit": sys.exit(1)
if action == "timeout": time.sleep(12)
if action == "no_pass":
    print(json.dumps({"continue":False,"stopReason":"pending"}))
    sys.exit(0)
closed = json.loads((root/'armed.json').read_text('utf-8'))['payload']
closed.update(enabled=False, accepted_at=closed['armed_at'])
put('armed.json',closed)
put('last-hook-response.json',dict(invocation_id=iid,status="ACCEPTED"))
put('last-stop-check.json', dict(invocation_id="wrong" if action=="wrong_id" else iid,
    accepted=True,status="ACCEPTED",turn_id=event['turn_id'],thread_id="fixture",checked_at=closed["armed_at"]))
print("{}")
""", "utf-8")
    (tmp_path / "dev-env.ps1").write_text(
        "function global:Join-Path { param($root,$child) if ($child -eq '.venv/Scripts/python.exe') "
        "{ $env:R05_TEST_PYTHON } else { Microsoft.PowerShell.Management\\Join-Path $root $child } }\n", "utf-8")
    stamp = datetime.now(AT.tzinfo).isoformat()
    write(folder / "armed.json", dict(enabled=True, thread_id="fixture", fund_code=code, run_dir=str(base),
                                     armed_at=stamp, stop_protocol="R05_V1"))
    result = subprocess.run(
        ["pwsh.exe", "-NoProfile", "-NonInteractive", "-File", str(hook), "-FundCode", code],
        input=json.dumps(EVENT), text=True, capture_output=True, encoding="utf-8", timeout=10,
        env={**os.environ, "PYTHONPATH": str(base), "R05_TEST": action, "R05_TEST_PYTHON": sys.executable},
        cwd=tmp_path, check=True)
    output = json.loads(result.stdout)
    wrapper = json.loads((folder / "last-hook-wrapper.json").read_text("utf-8"))
    assert wrapper["stage"] == {"ok": "RESPONSE_VALIDATED", "wrong_id": "INVALID_RESPONSE",
                                 "no_pass": "RESPONSE_VALIDATED", "exit": "CHILD_EXIT",
                                 "timeout": "CHILD_TIMEOUT"}[action]
    if action == "ok":
        assert output == {}
    elif action in {"no_pass", "timeout"}:
        assert output["continue"] is False and output["stopReason"]
    else:
        assert output["decision"] == "block"


@pytest.mark.parametrize("scenario", ["002112", "008888", "017437"], indirect=True)
def test_one_action_then_no_repeated_model_wakeup(scenario, monkeypatch):
    s = scenario
    monkeypatch.setenv("FUND_DAILY_PROGRESS_GATE", "enforce")
    s.snapshot.update(status="CONTINUE", can_finish=False, live_verified=False, next_action="CONTINUE",
                      funds=[dict(fund_code=s.code, action="RETURN_TO_WORKER", remaining=[
                          dict(field="nav", required_date=s.ticket["day"], outcome="CONTINUE",
                               receipt_status="NOT_ATTEMPTED", next_source="source")])])
    s.seal("checkpoint")
    assert s.hook()["decision"] == "block"
    check = read(s.folder / "last-stop-check.json")
    first = check["continuation"]
    assert first["next_step"] == "TRY_SOURCE" and first["work_id"] and first["field"] == "nav"
    event = {**EVENT, "turn_id": "turn-2", "stop_hook_active": True}
    assert s.hook(event)["continue"] is False
    closed = read(s.path)
    assert closed["pause_status"] == "PAUSED_NO_PROGRESS" and "accepted_at" not in closed
    assert closed["armed_at"] == s.ticket["armed_at"] and s.hook(event) == {}


def test_waiting_for_worker_precedes_expired_checkpoint(scenario, monkeypatch):
    s = scenario
    monkeypatch.setenv("FUND_DAILY_PROGRESS_GATE", "enforce")
    s.seal("checkpoint")
    s.clock[0] += timedelta(minutes=10)
    control = dict(identity=s.binding, status="OPEN", assignments={s.code: "collector"},
                   events=[dict(action="DISPATCH", fund_code=s.code, worker="collector", at=s.prepared.isoformat())])
    write(s.directory / "commander.json", control)
    monkeypatch.setattr(waiting, "wait_for_signal", lambda *a, **k: "STILL_WAITING")
    assert s.hook()["continue"] is False
    check = read(s.folder / "last-stop-check.json")
    assert check["status"] == "WAITING_IN_FLIGHT" and check["continuation"]["awaiting_worker"]
    assert read(s.path)["enabled"] and read(s.path)["armed_at"] == s.ticket["armed_at"]


@pytest.mark.parametrize("mode", ["observe", "enforce", "off"])
def test_pre_stop_source_timer_is_opt_in_and_budgeted(scenario, monkeypatch, mode):
    s = scenario
    monkeypatch.setenv("FUND_DAILY_PROGRESS_GATE", mode)
    s.snapshot.update(status="WAITING", can_finish=False, live_verified=False, next_action="CONTINUE",
                      funds=[dict(fund_code=s.code, action="WAITING", remaining=[
                          dict(field="nav", required_date=s.ticket["day"], outcome="WAITING",
                               receipt_status="TEMPORARY_FAILURE",
                               retry_at=(AT + timedelta(minutes=10)).isoformat())])])
    calls = []

    def timer(path, ticket, step, *, seconds):
        calls.append(seconds)
        assert ticket["armed_at"] == AT.isoformat() and path == s.path
        return "RETRY_DUE"

    monkeypatch.setattr(waiting, "wait_for_signal", timer)
    result = waiting.wait_after_verify(s.folder, s.ticket, s.snapshot, s.clock[0])
    if mode == "enforce":
        assert calls == [118 * 60] and result["status"] == "RETRY_DUE" and result["accepted"] is False
    else:
        assert not calls and result is None


def test_reserved_timeouts_and_unconfirmed_wrapper_are_distinct(scenario):
    s = scenario
    s.seal()
    assert s.hook() == {}
    saved = read(s.path)
    at = s.clock[0] + timedelta(minutes=1)
    assert gate.callback_health(s.folder, saved, at)["stage"] == "WRAPPER_UNCONFIRMED"
    iid = read(s.folder / "last-stop-check.json")["invocation_id"]
    (s.folder / "last-hook-wrapper.json").write_text(json.dumps(dict(
        invocation_id=iid, fund_code=s.code, elapsed_ms=50000, stage="CHILD_TIMEOUT")), "utf-8")
    assert gate.callback_health(s.folder, saved, at)["stage"] == "CHILD_TIMEOUT"
    with pytest.raises(ValueError, match="STOP_WRAPPER_UNCONFIRMED"):
        f04._stop({}, s.folder, saved, at)
