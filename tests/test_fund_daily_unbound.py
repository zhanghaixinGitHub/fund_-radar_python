"""未绑定时不派工，原票据与停线回执一致后才能修正同一份报告。"""

import json
import sys
from datetime import datetime, timedelta

import pytest
from app.commands import fund_daily_gate as gate
from app.commands import fund_daily_start_check as start
from app.services import fund_daily_execution as execution
from app.services import fund_daily_guard as guard
from app.services.direction_1d_protocol import ZONE, digest
from app.services.fund_daily_scope import single_run_name
from app.services.fund_daily_stop_gate import armed_ticket
from app.services.fund_exposure_common import read, save

AT = datetime(2026, 12, 20, 0, 34, tzinfo=ZONE)
CODE = "008888"


@pytest.fixture
def case(tmp_path, monkeypatch):
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "isolated"))
    monkeypatch.setattr("app.services.fund_materials_store.PROJECT", tmp_path)
    base = tmp_path / ".local-runs"
    directory = base / single_run_name(AT, CODE)
    folder = base / "daily-recovery/funds" / CODE
    ticket = armed_ticket(directory, {}, "fixture", AT, fund_code=CODE)
    execution.save_report(folder, ticket, AT, phase="ARM")
    end = AT + timedelta(seconds=70)
    status = "PAUSED_TOKEN_LIMIT"
    ticket.update(enabled=False, paused_at=end.isoformat(), pause_status=status)
    record = dict(accepted=False, status=status, thread_id="fixture", checked_at=end.isoformat(), invocation_id="test",
                  guard=dict(total_tokens=320000, limit_tokens=300000, checked_at=end.isoformat()))
    return folder, ticket, end, record


@pytest.mark.parametrize("legacy", [True, False])
def test_real_stop_updates_arm_only_quality(case, legacy):
    folder, ticket, end, record = case
    path = execution.report_path(folder, ticket)
    if legacy:
        data = read(path)
        del data["binding_hash"]
        save(path, data, replace=True)
    assert execution.finalize_report(folder, ticket, end, record) == "SAVED"
    assert read(path)["stop_status"] == "PAUSED_TOKEN_LIMIT"
    text = path.with_suffix(".md").read_text(encoding="utf8")
    assert "320,000" in text and "清单尚未绑定" in text and "等待真实结束" not in text
    assert not (folder.parents[2] / single_run_name(AT, CODE)).exists()


@pytest.mark.parametrize("field", ["accepted", "thread_id", "identity", "checked_at"])
def test_unmatched_stop_never_changes_report(case, field):
    folder, ticket, end, record = case
    path = execution.report_path(folder, ticket)
    before = read(path)
    record[field] = "other"
    assert execution.finalize_report(folder, ticket, end, record) == "DEFERRED_OTHER_BATCH"
    assert read(path) == before


def test_unbound_check_never_enables_dispatch(case, monkeypatch, capsys):
    folder, ticket, _, _ = case
    ticket.update(enabled=True, work_guard=guard.VERSION)
    save(folder / "armed.json", ticket)
    monkeypatch.setattr(gate, "GATE_ROOT", folder.parents[1])
    monkeypatch.setattr(gate, "now", lambda: AT)
    monkeypatch.setenv("CODEX_THREAD_ID", "fixture")
    monkeypatch.setattr(sys, "argv", ["gate", "--action", "check", "--fund-code", CODE])
    with pytest.raises(SystemExit) as exit_code:
        gate.main()
    assert exit_code.value.code == 2
    data = json.loads(capsys.readouterr().out)
    assert data["stop_new_work"] and data["before_new_work"] == "STOP" and data["ticket"] == "NOT_BOUND"


def test_prior_stays_tiny_same_owner_only_and_skips_interrupted_day(tmp_path, monkeypatch):
    monkeypatch.setattr("app.services.fund_ready_index_precision.owner_id", lambda: "owner")
    at = AT - timedelta(days=2)
    path = tmp_path / single_run_name(at, CODE) / "commander-next.json"
    doc = dict(checked_at=at.isoformat(), identity=dict(day=str(at.date()), owner_hash=digest("owner"), scope=[CODE]),
               funds=[dict(fund_code=CODE, remaining=["private"] * 94)])
    save(path, doc)
    result = start._prior(tmp_path, CODE, AT)
    assert result == dict(day=str(at.date()), open_items=94, historical_only=True)
    doc["identity"]["owner_hash"] = digest("other")
    save(path, doc, replace=True)
    assert start._prior(tmp_path, CODE, AT)["status"] == "PRIOR_REVIEW"
