"""只用隔离的调度库、票据和命令替身，绝不调用真实开票或采集。"""

import json
import os
import shutil
import sqlite3
import subprocess
import sys
from contextlib import closing
from datetime import datetime, timedelta
from pathlib import Path

import pytest
from app.commands import fund_daily_start_check as check
from app.services.fund_daily_scope import select_single_holding
from app.services.fund_daily_stop_gate import armed_ticket
from app.services.fund_materials_store import versioned_save

AT = datetime.fromisoformat("2026-12-20T00:34:00+08:00")
CODE, THREAD = "008888", "scheduled-thread"


@pytest.fixture
def launch(tmp_path, monkeypatch):
    project = tmp_path / "03-python"
    home = tmp_path / "home"
    (home / "sqlite").mkdir(parents=True)
    monkeypatch.setattr("app.services.fund_materials_store.PROJECT", project)
    monkeypatch.setattr(check, "PROJECT", project)
    monkeypatch.setattr(check, "verify_running_services", lambda: {"python": "a" * 64, "java": "b" * 64})
    monkeypatch.setattr(check, "now", lambda: AT)
    monkeypatch.setenv("CODEX_HOME", str(home))
    monkeypatch.setenv("CODEX_THREAD_ID", THREAD)
    with closing(sqlite3.connect(home / "sqlite/codex.db")) as db:
        db.execute("CREATE TABLE automations(id,status)")
        db.execute("INSERT INTO automations VALUES(?, 'ACTIVE')", (CODE,))
        db.execute("CREATE TABLE automation_runs(automation_id,thread_id,created_at,source_cwd,status)")
        db.execute("INSERT INTO automation_runs VALUES(?,?,?,?,?)",
                   (CODE, THREAD, int(AT.timestamp() * 1000) - 1000, str(tmp_path), "RUNNING"))
        db.commit()
        yield db


@pytest.mark.parametrize("change", [
    "UPDATE automations SET status='PAUSED'",
    "UPDATE automation_runs SET thread_id='different'",
    "UPDATE automation_runs SET automation_id='017437'",
    "UPDATE automation_runs SET source_cwd='other'",
    "UPDATE automation_runs SET created_at=created_at-86400000",
    "INSERT INTO automation_runs SELECT * FROM automation_runs",
])
def test_dispatch_fails_closed(launch, change):
    launch.execute(change)
    launch.commit()
    with pytest.raises(ValueError, match="DISPATCH_MISMATCH"):
        check.inspect_start(CODE)


@pytest.fixture
def early(launch, monkeypatch):
    at = datetime.fromisoformat("2026-12-22T00:27:40.739000+08:00")
    launch.execute("UPDATE automation_runs SET created_at=?, status='IN_PROGRESS'", (int(at.timestamp() * 1000),))
    launch.commit()
    monkeypatch.setattr(check, "now", lambda: at)
    monkeypatch.setattr(check, "sleep", lambda _: pytest.fail("未核实原派发不得等待"))
    return at.replace(minute=30, second=0, microsecond=0)


@pytest.mark.parametrize("lead", [139.261, 130.166, 119, 0.001])
def test_early_wakeup_waits_in_one_cli_invocation(early, lead, monkeypatch, capsys):
    calls = []
    monkeypatch.setattr(check, "now", lambda: early - timedelta(seconds=lead))

    def wait(seconds):
        assert not (check.PROJECT / ".local-runs").exists()
        calls.append(seconds)
        monkeypatch.setattr(check, "now", lambda: early)

    monkeypatch.setattr(check, "sleep", wait)
    monkeypatch.setattr(check, "_prior", lambda root, code, at: calls.append(at))
    assert check.main(["--fund-code", CODE]) == 0
    expected = json.loads(capsys.readouterr().out)
    assert calls == [lead, early]
    assert expected["day"] == "2026-12-22" and expected["initialize"] is True
    assert not Path(expected["run_dir"]).exists()


@pytest.mark.parametrize("change", [
    "UPDATE automation_runs SET status='PENDING_REVIEW'",
    "UPDATE automation_runs SET status='ERROR'",
    "UPDATE automation_runs SET status='CANCELED'",
    "UPDATE automation_runs SET thread_id='other'",
    "UPDATE automations SET status='PAUSED'",
    "INSERT INTO automation_runs SELECT * FROM automation_runs",
])
@pytest.mark.parametrize("during", [False, True])
def test_early_dispatch_invalid_before_or_during_wait(early, launch, monkeypatch, change, during):
    def invalidate(_):
        launch.execute(change)
        launch.commit()
        if during:
            monkeypatch.setattr(check, "now", lambda: early)

    if during:
        monkeypatch.setattr(check, "sleep", invalidate)
    else:
        invalidate(None)
    with pytest.raises(ValueError, match="DAILY_START_DISPATCH_MISMATCH"):
        check.inspect_start(CODE)


@pytest.mark.parametrize("change", ["clock", "day", "thread", "replaced", "ticket"])
def test_wait_never_moves_to_another_batch(early, launch, monkeypatch, change):
    def wake(_):
        resumed = {"clock": early - timedelta(seconds=1), "day": early + timedelta(days=1)}.get(change, early)
        monkeypatch.setattr(check, "now", lambda: resumed)
        if change == "thread":
            monkeypatch.setenv("CODEX_THREAD_ID", "another-thread")
        if change == "replaced":
            launch.execute("UPDATE automation_runs SET created_at=created_at+1")
            launch.commit()
        if change == "ticket":
            path = check.PROJECT / ".local-runs/daily-recovery/funds" / CODE / "armed.json"
            versioned_save(path, {"day": str(early.date()), "enabled": False})

    monkeypatch.setattr(check, "sleep", wake)
    with pytest.raises(ValueError, match="DAILY_START_(SESSION_OR_TIME|DISPATCH_MISMATCH|CLOSED_OR_CHANGED)"):
        check.inspect_start(CODE)


def test_early_wait_is_only_for_008888(early, monkeypatch):
    for other in ("002112", "017437"):
        with pytest.raises(ValueError, match="DAILY_START_SESSION_OR_TIME"):
            check.inspect_start(other)
    monkeypatch.setattr(check, "now", lambda: early)
    assert check.inspect_start(CODE)["initialize"]


def test_no_takeover_or_reinitialization(launch):
    first = check.inspect_start(CODE)
    directory = Path(first["run_dir"])
    assert first["initialize"] and not directory.exists()
    state = {"scope": [CODE], "scope_selection": select_single_holding(CODE, [CODE]), "owner_user_id": "test",
             "checked_at": AT.isoformat(), "supplement_run_id": "job", "status": "READY_FOR_DISPATCH",
             "window": {"deadline_at": (AT + timedelta(hours=1)).isoformat()}}
    versioned_save(directory / "run.json", state)
    with pytest.raises(ValueError, match="TICKET_MISSING"):
        check.inspect_start(CODE)
    ticket = armed_ticket(directory, state, THREAD, AT, fund_code=CODE)
    root = directory.parent / "daily-recovery/funds" / CODE
    versioned_save(root / "active-session.json", ticket)
    versioned_save(root / "armed.json", ticket)
    assert not check.inspect_start(CODE)["initialize"]
    versioned_save(root / "armed.json", {**ticket, "enabled": False})
    with pytest.raises(ValueError, match="CLOSED_OR_CHANGED"):
        check.inspect_start(CODE)


@pytest.mark.skipif(os.name != "nt", reason="PowerShell 工作区脚本")
@pytest.mark.parametrize("scenario,steps", [
    ("new", "start_check arm prediction arm commander focus"),
    ("combined", "start_check arm prediction arm commander focus focus"),
    ("combinedstop", "start_check arm prediction arm commander focus focus"),
    ("combinedlate", "start_check arm prediction arm commander focus focus"),
    ("combineddenied", "start_check arm prediction arm commander focus"),
    ("combinedfull", "start_check arm prediction arm commander focus focus"),
    ("combinedps5", "start_check arm prediction arm commander focus focus"),
    ("combinedjoint", "start_check arm prediction arm commander focus focus joint"),
    ("combinedjointps5", "start_check arm prediction arm commander focus focus joint"),
    ("existing", "start_check arm commander focus"),
    ("late", "start_check arm commander focus"),
    ("stop", "start_check arm focus"),
    ("firststop", "start_check arm"),
    ("firstlate", "start_check arm"),
    ("firstdenied", "start_check arm"),
    ("failure", "start_check arm prediction"),
    ("diagnostic", "start_check arm prediction"),
    ("guard", "start_check arm prediction"),
    ("empty", "start_check arm prediction arm"),
])
def test_start_script_uses_only_local_stubs(tmp_path, scenario, steps):
    script = tmp_path / "daily-start.ps1"
    shutil.copyfile(check.PROJECT.parent / "daily-start.ps1", script)
    modules = tmp_path / "03-python/app/commands"
    modules.mkdir(parents=True)
    (modules.parent / "__init__.py").touch()
    (modules / "__init__.py").touch()
    (tmp_path / "dev-env.ps1").write_text(
        f"$pythonExe = '{sys.executable}'\n$env:PYTHONPATH = (Get-Location).Path\n", encoding="utf-8-sig")
    (tmp_path / "dev.ps1").write_text(
        "param($Action, $FundCode)\nif ($Action -ne 'DailyArm' -or $FundCode -ne '008888') { exit 9 }\n"
        "& $pythonExe -B -m app.commands.fund_daily_arm\nexit $LASTEXITCODE\n", encoding="utf-8-sig")
    full = scenario in {"combinedfull", "combinedps5"}
    if full:
        from app.services import fund_daily_focus as focus

        guard = dict(status="CONSERVE", stop_new_work=False, reserve_tokens=85000, supplement_closed=False,
                     total_tokens=205000, remaining_tokens=95000, supplement_deadline_at=AT.isoformat())
        base = focus.header(CODE, "2026-12-20", "BOUND", guard)
        base.update(cutoff="2026-12-20T00:30:00+08:00", version="1" * 64)
        summary = dict(monthly=dict(verified=["rating_return"], pending=["rating_cost"]),
                       receipts=dict(total=50, verified=23, pending=23, unattempted=4),
                       rating=dict(score="46.2", kind="估算分", pending=15, applicability={"primary": ["holdings"]}),
                       local_checks=dict(sample=dict(by_day=["行情" * 850], verified_each_day=False)))
        views = {"round": dict(part="round", summary=summary, version="2" * 64, formal=False),
                 "overview": dict(signals={"market": [["2026-12-18", 0.11416, 6, 4]]}, formal=False)}
        for key, local in views.items():
            data = focus.encode(focus.short_view(dict(base, local=local)))
            (modules.parents[1] / (key + ".json")).write_text(data, encoding="utf-8")
    stub = """
import json, os, sys
from pathlib import Path
stage = Path(__file__).stem.removeprefix('fund_daily_')
mode = os.environ['SCENARIO']
log = Path('steps.txt')
with log.open('a') as f:
    f.write(stage+' ')
armed = mode in ('stop','existing','late') or 'prediction' in log.read_text()
info = dict(day='2026-12-20',fund_code='008888',run_dir=str(Path.cwd()/'isolated'))
if stage == 'start_check':
    info.update(initialize=not armed,no_position=False)
    info.update(joint_review=mode.startswith('combinedjoint')
                or mode in ('combinedlate','combineddenied','combinedstop'))
    info.update(prior=dict(pending=3))
elif stage == 'joint':
    assert sys.argv[1:]==['--action','prepare','--fund-code','008888']
    info.update(status='REVIEW_ONCE', review='原件短编号与审阅要求', batch='b'*64)
elif stage == 'arm':
    info.update(identity={'job_id':'job'} if armed else None,enabled=True,thread_id='scheduled-thread',
                armed_at='start',guard={'stop_new_work':mode in ('stop','firststop'),
                                         'status':'PAUSED_METER' if mode in ('stop','firststop') else 'OPEN',
                                         'supplement_closed':mode=='firstlate','supplement_allowed':mode!='firstdenied'})
elif stage == 'prediction':
    assert sys.argv[1:] == ['--initialize-only','--single-fund','008888']
    if mode == 'failure':
        sys.exit(1)
    if mode == 'diagnostic':
        print(json.dumps(dict(error='DAILY_START_PREDICTION_FAILED',cause='F03_MAINTENANCE_SIZE',
                              location='fund_stage4_runtime.py:52',exception='ValueError',raw='sensitive')))
        sys.exit(1)
    if mode == 'guard':
        print(json.dumps(dict(guard=dict(stop_new_work=True,status='PAUSED_TOKEN_LIMIT',raw='sensitive'))))
        sys.exit(2)
    info['status']='NO_POSITIVE_POSITION' if mode=='empty' else 'READY_FOR_DISPATCH'
elif stage == 'commander':
    assert sys.argv[-3:] == ['--action','status','--details']
    info.update(identity={'job_id':'job'},can_finish=False, funds=[dict(fund_code='008888',action='DISPATCH',
                remaining=['sensitive'*10000],counts={'CONTINUE':1})])
elif stage == 'focus':
    if mode in ('combinedfull','combinedps5'):
        print(Path('round.json' if '--field' in sys.argv else 'overview.json').read_text(encoding='utf-8'))
        sys.exit(0)
    info.update(ticket='BOUND',read_only=True,before_new_work='STOP' if mode=='stop' else 'CHECK')
    if mode.startswith('combined'):
        info.update(guard={'reserve_tokens':65000},cutoff='2026-12-21T00:30:00+08:00')
        info.update(local={'signals': {'market': []}})
        if mode=='combineddenied':
            info['guard']['supplement_allowed']=False
        if '--field' in sys.argv:
            assert sys.argv[-4:]==['--section','local','--field','round']
            info.update(local={'summary':{'rating':{'score':'46.2'}}})
            if mode=='combinedstop':
                info['before_new_work']='STOP'
                info['guard']['status']='PAUSED_TOKEN_RESERVE'
            if mode=='combinedlate':
                info['before_new_work']='EXISTING_ONLY'
    if mode=='late':
        info['before_new_work']='EXISTING_ONLY'
print(json.dumps(info))
sys.exit(2 if stage=='commander' else 0)
"""
    for name in ("start_check", "arm", "prediction", "commander", "focus", "joint"):
        (modules / f"fund_daily_{name}.py").write_text(stub, encoding="utf-8")
    (modules / "fund_daily_start_memory.py").write_text("""
import os, sys
from pathlib import Path
Path("note.txt").write_text(" ".join(sys.argv[1:]))
if os.environ["SCENARIO"] == "failure":
    sys.exit("sensitive")
print("RECORDED")
""", encoding="utf-8")
    shell = "powershell.exe" if scenario.endswith("ps5") else shutil.which("pwsh.exe") or "powershell.exe"
    policy = ["-ExecutionPolicy", "RemoteSigned"] if shell == "powershell.exe" else []
    run = subprocess.run([shell, "-NoProfile", "-NonInteractive", *policy, "-File", str(script), "-FundCode", CODE],
                         cwd=tmp_path, env={**os.environ, "SCENARIO": scenario, "CODEX_THREAD_ID": THREAD},
                         creationflags=subprocess.CREATE_NO_WINDOW, capture_output=True, timeout=25)
    assert run.returncode == int(scenario in {"failure", "diagnostic", "guard"}), (run.stdout[-450:], run.stderr[-350:])
    assert (modules.parents[1] / "steps.txt").read_text().strip() == steps
    assert len(run.stdout) < (8192 if full else 1500) and b"sensitive" not in run.stdout
    result = json.loads(run.stdout.decode("utf-8-sig"))
    note = modules.parents[1] / "note.txt"
    if result.get("before_new_work") == "STOP":
        assert result["startup_memory"] == ("UNCONFIRMED" if scenario == "failure" else "RECORDED")
        assert note.is_file()
        if scenario == "guard":
            assert note.read_text() == "--stage prediction --reason PAUSED_TOKEN_LIMIT"
        if scenario == "combinedstop":
            assert note.read_text() == "--stage focus --reason PAUSED_TOKEN_RESERVE"
    else:
        assert not note.exists() and "startup_memory" not in result
    if scenario.startswith("combinedjoint"):
        assert result["status"] == "REVIEW_ONCE" and result["before_new_work"] == "SUBMIT_ONCE"
        assert result["batch"] == "b" * 64 and result["review"] == "原件短编号与审阅要求"
        assert "focus" not in result and "round" not in result
        return
    if scenario not in ("failure", "diagnostic", "guard", "empty"):
        assert result["prior"] == {"pending": 3}
    if scenario in ("stop", "firststop", "firstlate", "firstdenied", "failure", "empty", "diagnostic", "guard"):
        assert result["before_new_work"] == "STOP" and "commander" not in result
        if scenario == "diagnostic":
            assert result["stage"] == "prediction" and result["cause"] == "F03_MAINTENANCE_SIZE"
            assert result["location"] == "fund_stage4_runtime.py:52" and result["exit_code"] == 1
        if scenario == "guard":
            assert result["guard"] == "PAUSED_TOKEN_LIMIT" and result["exit_code"] == 2
    elif full:
        short = result["round"]["summary"]
        assert short["rating"]["kind"] == "估算分" and short["receipts"]["verified"] == 23
        assert short["local_checks"]["query"] == "--section local --field checks"
        assert result["focus"]["local"]["signals"]["market"][0][2:] == [6, 4]
    elif scenario == "combined":
        assert result["round"]["summary"]["rating"]["score"] == "46.2"
        assert result["commander"]["action"] == "DISPATCH"
    elif scenario == "combinedstop":
        assert result["before_new_work"] == "STOP" and "commander" not in result and "round" not in result
        assert "local" not in result["focus"]
    elif scenario in ("late", "combinedlate", "combineddenied"):
        assert result["before_new_work"] == "EXISTING_ONLY" and "commander" not in result
    else:
        assert result["commander"]["action"] == "DISPATCH"


def test_launch_failure_hides_exception_text():
    from app.commands.fund_daily_prediction import _startup_failure
    from app.services.fund_stage4_runtime import _checks_path

    with pytest.raises(ValueError) as exc:
        _checks_path(None, "../../sensitive")
    result = _startup_failure(exc.value)
    assert result["cause"] == "F03_MAINTENANCE_CHECKS_KEY"
    assert result["location"].startswith("fund_stage4_runtime.py:")
    assert result["before_new_work"] == "STOP" and "sensitive" not in json.dumps(result)
    assert "cause" not in _startup_failure(ValueError("DAILY_UNAVAILABLE: sensitive"))
