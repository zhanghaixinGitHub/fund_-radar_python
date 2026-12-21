"""所有票据、回执和 PowerShell 脚本副本只放在 pytest 的临时目录。"""

import json
import shutil
import subprocess
from contextlib import nullcontext
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from app.commands import fund_daily_commander as command
from app.commands import fund_daily_gate as gate
from app.services import fund_daily_budget as budget
from app.services.fund_daily_scope import select_single_holding, single_run_name
from app.services.fund_daily_stop_gate import armed_ticket
from app.services.fund_exposure_common import read
from app.services.fund_materials_store import versioned_save

AT = datetime.fromisoformat("2026-12-17T07:00:00+08:00")
CODE = "017437"
THREAD = "original-session"


def bind(tmp_path, monkeypatch):
    root = tmp_path / ".local-runs"
    directory = root / single_run_name(AT, CODE)
    monkeypatch.setattr(budget, "GATE_ROOT", root / "daily-recovery")
    monkeypatch.setattr(budget, "PROJECT", tmp_path)
    monkeypatch.setenv("CODEX_THREAD_ID", THREAD)
    state = {
        "checked_at": AT.isoformat(), "owner_user_id": "original-owner", "supplement_run_id": "job-id",
        "scope": [CODE], "scope_selection": select_single_holding(CODE, [CODE]),
        "window": {"deadline_at": AT.replace(hour=15).isoformat()},
    }
    versioned_save(directory / "run.json", state)
    ticket = armed_ticket(directory, state, THREAD, AT, fund_code=CODE)
    gate._save_ticket(budget.GATE_ROOT / "funds" / CODE / "armed.json", ticket)
    return directory


@pytest.mark.parametrize("code,hour,minute", [("002112", 0, 30), ("008888", 0, 30), (CODE, 7, 0)])
def test_first_arm_must_reach_scheduled_beijing_time_and_cannot_reset(tmp_path, monkeypatch, code, hour, minute):
    monkeypatch.setattr(gate, "PROJECT", tmp_path)
    scheduled = AT.replace(hour=hour, minute=minute)
    path = tmp_path / ".local-runs/daily-recovery/funds" / code / "armed.json"
    args = SimpleNamespace(fund_code=code, thread_id=THREAD, rerun_current_window=False, run_dir=None)
    name = single_run_name(AT, code)
    with pytest.raises(ValueError, match=f"北京时间 {scheduled:%H:%M}"):
        gate.arm(args, scheduled - timedelta(seconds=1), name, path)
    assert not path.exists()
    gate.arm(args, scheduled, name, path)
    gate.arm(args, scheduled + timedelta(minutes=8), name, path)
    assert read(path)["armed_at"] == scheduled.isoformat()
    assert read(path.with_name("active-session.json"))["deadline_at"] == (scheduled + timedelta(hours=2)).isoformat()
    path.unlink()
    with pytest.raises(ValueError, match="ORIGINAL_TICKET_MISSING"):
        gate.arm(args, scheduled + timedelta(minutes=9), name, path)


def test_every_write_requires_original_session_and_unchanged_identity(tmp_path, monkeypatch):
    directory = bind(tmp_path, monkeypatch)
    budget.assert_daily_budget(directory, AT)
    monkeypatch.delenv("CODEX_THREAD_ID")
    with pytest.raises(ValueError, match="ORIGINAL_THREAD_REQUIRED"):
        budget.assert_daily_budget(directory, AT)
    monkeypatch.setenv("CODEX_THREAD_ID", "unrelated")
    with pytest.raises(ValueError, match="ORIGINAL_THREAD_REQUIRED"):
        budget.assert_daily_budget(directory, AT)
    monkeypatch.setenv("CODEX_THREAD_ID", THREAD)
    state = read(directory / "run.json")
    state["owner_user_id"] = "another-owner"
    versioned_save(directory / "run.json", state)
    with pytest.raises(ValueError, match="ORIGINAL_IDENTITY_CHANGED"):
        budget.assert_daily_budget(directory, AT)


@pytest.mark.parametrize("action", ["dispatch", "merge", "accept", "release", "checkpoint", "verify", "finish"])
def test_waiting_for_locks_cannot_extend_authorization(tmp_path, monkeypatch, action):
    from app.commands import fund_daily_prediction as cli
    from app.services import prediction_trial_v2

    directory = bind(tmp_path, monkeypatch)
    monkeypatch.setattr(command, "PROJECT", tmp_path)
    times = iter([AT, AT + timedelta(minutes=120)])
    monkeypatch.setattr(command, "now", lambda: next(times))
    monkeypatch.setattr(cli, "run_lock", lambda *a, **k: nullcontext())
    monkeypatch.setattr(cli, "fund_execution_lock", lambda *a, **k: nullcontext())
    monkeypatch.setattr(prediction_trial_v2, "storage_check", lambda *a: pytest.fail("已到期，不能继续执行"))
    monkeypatch.setattr("sys.argv", ["commander", "--run-dir", str(directory), "--action", action,
                                     "--fund-code", CODE])
    with pytest.raises(budget.DailyBudgetReached):
        command.main()
    assert not (directory / "commander.json").exists()


def test_late_business_result_and_direct_publication_are_rejected(tmp_path, monkeypatch):
    from app.commands import fund_daily_fund
    from app.services import prediction_review_v2_publication as publication

    directory = bind(tmp_path, monkeypatch)
    expired = AT + timedelta(minutes=120)
    monkeypatch.setattr(fund_daily_fund, "now", lambda: expired)
    with pytest.raises(budget.DailyBudgetReached):
        fund_daily_fund.merge_fund_result(directory, {"fund_code": CODE}, None)
    monkeypatch.setattr(publication, "SOURCE_ROOT", tmp_path / ".local-runs")
    monkeypatch.setattr(publication, "datetime", SimpleNamespace(now=lambda zone: expired))
    monkeypatch.setattr(publication, "prepare_trial_release", lambda *a: pytest.fail("不得发起正式发布"))
    with pytest.raises(budget.DailyBudgetReached):
        publication.publish_trial(directory / "funds" / CODE / "T1" / "trial", adopt=True)
    with pytest.raises(budget.DailyBudgetReached):
        publication.publish_trial(tmp_path / "external-trial", adopt=True, daily_directory=directory)


def test_publication_rolls_back_if_time_expires_during_readback(tmp_path, monkeypatch):
    from app.services import prediction_review_v2_publication as publication
    from app.services.direction_1d_protocol import digest
    from app.services.prediction_release_evidence import ReleaseEvidence

    directory = bind(tmp_path, monkeypatch)
    clock = [AT]
    monkeypatch.setattr(publication, "datetime", SimpleNamespace(now=lambda zone: clock[0]))
    monkeypatch.setattr(publication, "storage_check", lambda *args: None)
    monkeypatch.setattr(publication, "current_holdings", lambda: {"owner_hash": "owner", "scope": [CODE]})
    monkeypatch.setattr(publication, "_check_live_reference_nav", lambda *args: None)
    engine = MagicMock()
    transaction = engine.begin.return_value
    connection = transaction.__enter__.return_value
    monkeypatch.setattr(publication, "get_engine", lambda: engine)
    archive = {"manifest": {"captured_at": AT.isoformat()}, "owner_audit": {"owner_hash": "owner"}, "cases": []}
    prepared = {"views": {CODE: {}}, "archive": archive, "contentHash": digest(archive), "policyHash": "policy"}
    connection.scalar.return_value = None
    connection.execute.return_value.mappings.return_value.first.side_effect = [None, prepared]

    def delayed_readback(self, value):
        clock[0] = AT + timedelta(minutes=120)
        return value

    monkeypatch.setattr(ReleaseEvidence, "read_archive", delayed_readback)
    with pytest.raises(budget.DailyBudgetReached):
        publication._publish(prepared, adopt=True, daily_directory=directory)
    assert any("INSERT INTO prediction_review_v2_release" in str(call.args[0])
               for call in connection.execute.call_args_list)
    assert transaction.__exit__.call_args.args[0] is budget.DailyBudgetReached


def test_original_rerun_session_can_initialize_but_not_bypass_daily_arm(tmp_path, monkeypatch):
    source = bind(tmp_path, monkeypatch)
    path = budget.GATE_ROOT / "funds" / CODE / "armed.json"
    ticket = read(path)
    ticket.update(enabled=False, pause_status="PAUSED_TIME_LIMIT")
    gate._save_ticket(path, ticket)
    directory = source.parent / "independent-replay"
    at = AT + timedelta(hours=2)
    marker = {"mode": "AUTHORIZED_INDEPENDENT_RERUN", "run_dir": str(directory), "thread_id": THREAD,
              "armed_at": at.isoformat(), "window_deadline_at": AT.replace(hour=15).isoformat(),
              "fund_code": CODE, "source_run_dir": str(source)}
    versioned_save(directory / budget.INDEPENDENT_RERUN_TICKET, marker)
    with budget.initializing_rerun():
        budget.assert_daily_budget(directory, at)
        monkeypatch.setenv("CODEX_THREAD_ID", "other-session")
        with pytest.raises(ValueError, match="ORIGINAL_THREAD_REQUIRED"):
            budget.assert_daily_budget(directory, at)
    monkeypatch.setenv("CODEX_THREAD_ID", THREAD)
    with pytest.raises(ValueError, match="GATE_NOT_ACTIVE"):
        budget.assert_daily_budget(directory, at)


def run_stop(tmp_path, session, *, single=True):
    hook = "fund-single-daily-stop-hook.ps1" if single else "fund-daily-stop-hook.ps1"
    source = Path(__file__).resolve().parents[2] / hook
    if not source.is_file() or not shutil.which("pwsh.exe"):
        pytest.skip("需要工作区入口和 PowerShell 7")
    target = tmp_path / hook
    shutil.copyfile(source, target)
    result = subprocess.run(
        ["pwsh.exe", "-NoProfile", "-NonInteractive", "-File", str(target),
         *(["-FundCode", CODE] if single else ["-ThreadId", THREAD])],
        cwd=tmp_path, capture_output=True, input=json.dumps({"hook_event_name": "Stop", "session_id": session}),
        encoding="utf-8", check=True, timeout=20,
    )
    return json.loads(result.stdout)


def test_damaged_primary_ticket_uses_session_marker_without_blocking_other_chats(tmp_path):
    path = tmp_path / "03-python/.local-runs/daily-recovery/funds" / CODE / "armed.json"
    at = datetime.now(AT.tzinfo)
    ticket = armed_ticket(tmp_path / single_run_name(at, CODE), {}, THREAD, at, fund_code=CODE)
    gate._save_ticket(path, ticket)
    path.write_text("{", encoding="utf8")
    assert run_stop(tmp_path, THREAD)["decision"] == "block"
    other = run_stop(tmp_path, "other")
    assert other == {}
    path.unlink()
    ticket["armed_at"] = (at - timedelta(minutes=120)).isoformat()
    gate._save_ticket(path, ticket)
    path.unlink()
    assert run_stop(tmp_path, THREAD)["continue"] is False


def test_missing_entrypoint_does_not_block_unrelated_legacy_or_single_sessions(tmp_path):
    root = tmp_path / "03-python/.local-runs/daily-recovery"
    at = datetime.now(AT.tzinfo)
    ticket = armed_ticket(tmp_path / single_run_name(at, CODE), {}, THREAD, at, fund_code=CODE)
    gate._save_ticket(root / "funds" / CODE / "armed.json", ticket)
    versioned_save(root / "armed.json", {"enabled": True, "thread_id": THREAD, "armed_at": at.isoformat()})
    for single in (True, False):
        assert run_stop(tmp_path, "other", single=single) == {}
        assert run_stop(tmp_path, THREAD, single=single)["decision"] == "block"


def test_empty_checker_response_requires_a_real_closed_ticket(tmp_path):
    root = tmp_path / "03-python/.local-runs/daily-recovery"
    at = datetime.now(AT.tzinfo)
    ticket = armed_ticket(tmp_path / single_run_name(at, CODE), {}, THREAD, at, fund_code=CODE)
    gate._save_ticket(root / "funds" / CODE / "armed.json", ticket)
    (tmp_path / "dev-env.ps1").write_text(
        "function global:Invoke-EmptyGate { process { $global:LASTEXITCODE = 0; '{}' } }\n"
        "function global:Join-Path { param($root,$child) if ($child -eq '.venv/Scripts/python.exe') "
        "{ 'Invoke-EmptyGate' } else { Microsoft.PowerShell.Management\\Join-Path $root $child } }\n",
        encoding="utf-8")
    assert run_stop(tmp_path, THREAD)["decision"] == "block"
