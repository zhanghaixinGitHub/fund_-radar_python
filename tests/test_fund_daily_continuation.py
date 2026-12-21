"""R05 隔离 Stop 回放。全程只用临时的单基金票据和核查结果。"""

import io
import json
import sys
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
from app.commands import fund_daily_gate as gate
from app.services import fund_daily_stop_gate as stop
from app.services.fund_daily_continuation import apply_plan
from app.services.fund_daily_scope import select_single_holding, single_run_name
from app.services.fund_exposure_common import read
from app.services.fund_materials_store import versioned_save

AT = datetime.fromisoformat("2026-12-17T00:30:00+08:00")
CODE = "002112"


@pytest.fixture
def case(tmp_path, monkeypatch):
    monkeypatch.setattr("app.services.fund_materials_store.PROJECT", tmp_path)
    directory = tmp_path / ".local-runs" / single_run_name(AT, CODE)
    state = {"scope": [CODE], "scope_selection": select_single_holding(CODE, [CODE]),
             "owner_user_id": "fixture", "checked_at": AT.isoformat(), "supplement_run_id": "job",
             "window": {"window_open_at": AT.replace(minute=0).isoformat(),
                        "deadline_at": (AT + timedelta(hours=3)).isoformat()}}
    versioned_save(directory / "run.json", state)
    ticket = stop.armed_ticket(directory, state, "fixture", AT, fund_code=CODE)
    item = {"field": "nav", "required_date": "2026-12-16", "outcome": "CONTINUE",
            "receipt_status": "REVIEW_REQUIRED", "next_source": "不得作为模型指令"}
    row = {"fund_code": CODE, "action": "RETURN_TO_WORKER", "remaining": [item]}
    snapshot = {"identity": ticket["identity"], "funds": [row], "next_action": "CONTINUE"}
    return ticket, snapshot, item


def run(case, previous=None, mode="enforce"):
    return apply_plan(*case[:2], previous or {}, AT, stop.block("原规则"),
                      {"status": "BLOCKED_INCOMPLETE", "accepted": False}, mode)


def test_repeat_and_progress_are_scoped_to_the_original_ticket(case):
    ticket, snapshot, item = case
    _, observed = run(case, mode="observe")
    first, record = run(case, observed)
    assert first["decision"] == "block"
    item.update(summary="只改措辞", next_source="只改提示", attempted_at=AT.isoformat())
    snapshot.update(checked_at=AT.isoformat(), verification_fingerprint="changed", counts={"repeat": 32})
    stopped, repeated = run(case, record)
    assert stopped["continue"] is False and not repeated["accepted"]
    assert repeated["status"] == "PAUSED_NO_PROGRESS"
    assert "不得作为模型指令" not in str(first)
    # 业务交付变化可以继续读回，但不能重新派发没有新证据的同一份取数工作。
    row = snapshot["funds"][0]
    row["advice_delivered"] = True
    decision, delivered = run(case, repeated)
    assert decision["continue"] is False and delivered["status"] == "PAUSED_NO_PROGRESS"
    assert delivered["continuation"]["progress"] != repeated["continuation"]["progress"]
    row["action"] = "RETURN_BUSINESS_GAPS"
    decision, business = run(case, delivered)
    assert decision["decision"] == "block" and business["continuation"]["next_step"] == row["action"]
    assert run(case, business)[0]["continue"] is False
    snapshot["advice_body_verified"] = True
    decision, changed = run(case, business)
    assert decision["decision"] == "block" and changed["continuation"]["next_step"] == row["action"]
    ticket["thread_id"] = "another"
    assert run(case, changed)[0]["decision"] == "block"


def test_only_matching_progress_counts_survive_terminal_check(case):
    from app.services.fund_daily_continuation import segment_summary

    ticket, _, _ = case
    _, first = run(case, mode="observe")
    _, second = run(case, first, "observe")
    second["thread_id"] = ticket["thread_id"]
    summary = segment_summary(ticket, second, "observe")
    assert summary == {"mode": "observe", "counts": {"CONTINUE": 1, "WAIT": 0, "NO_PROGRESS": 1}}
    assert not segment_summary(ticket, second, "enforce")
    assert not segment_summary({**ticket, "run_dir": "other"}, second, "observe")
    assert not segment_summary({**ticket, "thread_id": "different"}, second, "observe")


def test_collect_before_redispatch_and_each_untried_path_once(case):
    _, snapshot, item = case
    row = snapshot["funds"][0]
    row.update(action="COLLECT_WORKER", worker="current")
    first, record = run(case)
    assert "merge、accept" in first["reason"]
    assert run(case, record)[0]["continue"] is False
    row["action"] = "RETURN_TO_WORKER"
    item["receipt_status"] = "NOT_ATTEMPTED"
    row["remaining"].append({**item, "field": "dividend"})
    first, record = run(case)
    # 仅发出提示后没有实际取数，不能挨个轮询整份清单。已执行且明确受限则可换项。
    paused, record = run(case, record)
    assert paused["continue"] is False and record["status"] == "PAUSED_NO_PROGRESS"
    item.update(receipt_status="ACCESS_REQUIRED", outcome="WAITING")
    second, record = run(case, record)
    assert "nav" in first["reason"] and "dividend" in second["reason"]
    assert run(case, record)[0]["continue"] is False


def test_wait_original_budget_and_observe_mode(case):
    ticket, snapshot, item = case
    item.update(outcome="WAITING", receipt_status="TEMPORARY_FAILURE", retry_at=(AT + timedelta(minutes=7)).isoformat())
    snapshot["funds"][0]["action"] = "WAITING"
    decision, record = run(case, mode="observe")
    assert decision == stop.block("原规则") and record["status"] == "BLOCKED_INCOMPLETE"
    decision, record = run(case)
    assert decision["continue"] is False and record["status"] == "PAUSED_WAITING"
    assert record["continuation"]["retry_at"] == item["retry_at"]
    ticket["identity"]["window"]["deadline_at"] = (AT + timedelta(minutes=6)).isoformat()
    assert "retry_at" not in run(case)[1]["continuation"]
    snapshot["identity"] = {}
    assert run(case)[0] == stop.block("原规则")


def test_new_verified_evidence_allows_a_fresh_attempt(case):
    ticket, _, _ = case
    _, record = run(case)
    path = Path(ticket["run_dir"]) / "supplement-funds" / f"{CODE}.json"
    row = {"field": "other", "fund_code": CODE, "status": "NEW_VERIFIED", "evidence_sha256": "a" * 64}
    ledger = {"fund_code": CODE, "day": ticket["day"], "job_id": "job", "window": ticket["identity"]["window"],
              "items": [row]}
    versioned_save(path, ledger)
    decision, record = run(case, record)
    assert decision["decision"] == "block"
    assert run(case, record)[0]["continue"] is False
    row["evidence_sha256"] = "b" * 64
    versioned_save(path, ledger)
    assert run(case, record)[0]["decision"] == "block"


def test_dispatch_to_self_then_handoff_once_and_late_receipt(case):
    ticket, snapshot, _ = case
    directory = Path(ticket["run_dir"])
    snapshot["funds"][0].update(action="COLLECT_WORKER", worker="fixture")
    event = {"action": "DISPATCH", "fund_code": CODE, "worker": "fixture", "at": AT.isoformat()}
    versioned_save(directory / "commander.json", {"identity": ticket["identity"], "events": [event],
                   "assignments": {CODE: "fixture"}, "acceptances": {}})
    first, record = run(case)
    assert "禁止重复派工" in first["reason"] and record["continuation"]["assignment_id"]
    _, record = run(case, record)
    assert record["status"] == "PAUSED_NO_PROGRESS"
    row = {"fund_code": CODE, "field": "nav", "status": "NOT_ATTEMPTED"}
    ledger = {"fund_code": CODE, "day": ticket["day"], "job_id": "job", "window": ticket["identity"]["window"],
              "items": [row]}
    versioned_save(directory / "supplement-funds" / f"{CODE}.json", ledger)
    path = directory / "worker-receipts" / f"{CODE}.json"
    receipt = {"identity": ticket["identity"], "fund_code": CODE, "items": [row], "reviewed_by": ""}
    versioned_save(path, receipt)
    _, record = run(case, record)
    assert record["continuation"]["handoff"] == "NO_NEW_ITEMS"
    row.update(status="NEW_VERIFIED", attempted_at=AT.isoformat(), evidence_sha256="d" * 64)
    versioned_save(path, receipt)
    decision, record = run(case, record)
    assert "worker-receipts" in decision["reason"] and record["continuation"]["receipt_id"]
    row.update(summary="改措辞", observations={"checked": 33})
    versioned_save(path, receipt)
    _, record = run(case, record)
    assert record["continuation"]["counts"] == {"CONTINUE": 2, "WAIT": 0, "NO_PROGRESS": 3}
    row.update(attempted_at=(AT + timedelta(minutes=121)).isoformat(), evidence_sha256="c" * 64)
    versioned_save(path, receipt)
    _, record = run(case, record)
    assert record["continuation"]["handoff"] == "OUTSIDE_TIME"
    assert not record["accepted"] and record["status"] == "PAUSED_NO_PROGRESS"


def test_other_worker_assignment_is_not_proof_of_exit(case):
    ticket, snapshot, _ = case
    snapshot["funds"][0].update(action="COLLECT_WORKER", worker="other")
    event = {"action": "DISPATCH", "fund_code": CODE, "worker": "other", "at": AT.isoformat()}
    versioned_save(Path(ticket["run_dir"]) / "commander.json", {"identity": ticket["identity"], "events": [event],
                   "assignments": {CODE: "other"}})
    for mode in ("observe", "enforce"):
        decision, record = run(case, mode=mode)
        assert record["continuation"]["awaiting_worker"] and not record["accepted"]
        if mode == "observe":
            assert decision == stop.block("原规则")
        else:
            assert record["status"] == "WAITING_IN_FLIGHT" and decision["continue"] is False


def test_lock_held_released_and_repeated_work(case):
    from app.commands.fund_daily_prediction import run_lock

    ticket, snapshot, item = case
    path = Path(ticket["run_dir"]) / "fund-business" / CODE / "execution.lock"
    with run_lock(path):
        decision, record = run(case)
        assert decision["continue"] is False and record["status"] == "WAITING_IN_FLIGHT"
        assert record["continuation"]["busy_lock"] == "FUND" and ticket["enabled"]
    assert path.is_file()
    first, record = run(case, record)
    assert first["decision"] == "block"
    item.update(outcome="WAITING", receipt_status="TEMPORARY_FAILURE",
                retry_at=(AT + timedelta(minutes=3)).isoformat())
    snapshot["funds"][0]["action"] = "WAITING"
    _, record = run(case, record)
    assert record["continuation"]["retry_at"] == item["retry_at"]
    item.update(outcome="CONTINUE", receipt_status="REVIEW_REQUIRED")
    snapshot["funds"][0]["action"] = "RETURN_TO_WORKER"
    _, record = run(case, record)
    assert record["status"] == "PAUSED_NO_PROGRESS"
    assert record["continuation"]["counts"] == {"CONTINUE": 1, "WAIT": 2, "NO_PROGRESS": 1}


def test_same_turn_missing_check_exit_and_checkpoint_are_not_success(case, tmp_path):
    ticket, _, _ = case
    versioned_save(Path(ticket["run_dir"]) / "commander.json",
                   {"status": "INTERRUPTED", "identity": ticket["identity"], "events": [{"action": "CHECKPOINT"}]})
    assert gate.callback_health(tmp_path, ticket, AT)["stage"] == "NO_MATCHING_ENTRY"
    entry = {"invocation_id": "second", "session_id": "fixture", "turn_id": "same", "applicable": True,
             "received_at": AT.isoformat()}
    versioned_save(tmp_path / "last-hook-invocation.json", entry)
    check = {"invocation_id": "first", "thread_id": "fixture", "turn_id": "same", "status": "ACCEPTED"}
    versioned_save(tmp_path / "last-stop-check.json", check)
    assert gate.callback_health(tmp_path, ticket, AT)["stage"] == "CHECK_PENDING"
    later = AT + timedelta(seconds=65)
    info = gate.callback_health(tmp_path, ticket, later)
    assert info["stage"] == "CHECK_MISSING" and "check_status" not in info
    check.update(invocation_id="second", status="BLOCKED_INCOMPLETE")
    versioned_save(tmp_path / "last-stop-check.json", check)
    info = gate.callback_health(tmp_path, ticket, later)
    assert info["stage"] == "RESPONSE_MISSING" and info["check_status"] == "BLOCKED_INCOMPLETE"


@pytest.mark.parametrize("mode", ["observe", "enforce", "during_timeout", "slow", "busy"])
def test_hook_entry_marker_and_original_time(case, tmp_path, monkeypatch, capsys, mode):
    ticket, snapshot, _ = case
    root = tmp_path / "gate"
    path = root / "funds" / CODE / "armed.json"
    gate._save_ticket(path, ticket)
    monkeypatch.setattr(gate, "GATE_ROOT", root)
    monkeypatch.setattr(gate, "now", lambda: AT)
    monkeypatch.setattr("app.services.prediction_trial_v2.storage_check", lambda _: None)
    monkeypatch.setattr("app.services.fund_daily_execution.save_report", lambda *args, **kw: None)
    monkeypatch.setattr(sys, "argv", ["gate", "--action", "hook", "--fund-code", CODE])
    if mode == "observe":
        monkeypatch.delenv("FUND_DAILY_PROGRESS_GATE", raising=False)
    else:
        monkeypatch.setenv("FUND_DAILY_PROGRESS_GATE", "enforce")

    def evaluate(*_, report_snapshot):
        assert mode != "busy"
        report_snapshot.update(snapshot)
        if mode == "slow":
            monkeypatch.setattr(gate, "perf_counter", lambda: 51)
            return {}, {"status": "ACCEPTED", "accepted": True}
        if mode == "during_timeout":
            monkeypatch.setattr(gate, "now", lambda: AT + timedelta(minutes=120))
        return stop.block("原规则"), {"status": "BLOCKED_INCOMPLETE", "accepted": False}

    monkeypatch.setattr(stop, "evaluate_stop", evaluate)
    if mode == "slow":
        monkeypatch.setattr(gate, "perf_counter", lambda: 0)
    if mode == "busy":
        monkeypatch.setattr("app.services.fund_daily_continuation.busy_lock", lambda _: "COMMANDER")
    for _ in range(1 if mode in {"during_timeout", "slow"} else 2):
        monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps({"hook_event_name": "Stop", "session_id": "fixture"})))
        gate.main()
        decision = json.loads(capsys.readouterr().out)
    saved = read(path)
    if mode in {"slow", "busy"}:
        status = gate.callback_health(path.parent, saved, AT)
        assert saved["enabled"] and "accepted_at" not in saved and status["stage"] == "RESPONSE_PREPARED"
        if mode == "slow":
            assert status["check_status"] == "BLOCKED_SLOW_CHECK" and status["elapsed_ms"] == 51000
            assert decision["decision"] == "block"
        else:
            assert status["check_status"] == "WAITING_IN_FLIGHT" and decision["continue"] is False
        return
    assert saved["enabled"] == read(path.with_name("active-session.json"))["enabled"] == (mode == "observe")
    record = read(path.with_name("last-stop-check.json"))
    assert not record["accepted"] and "accepted_at" not in saved
    if mode == "during_timeout":
        assert decision["continue"] is False and saved["pause_status"] == "PAUSED_TIME_LIMIT"
        assert record["checked_at"] == saved["paused_at"] == (AT + timedelta(minutes=120)).isoformat()
        return
    assert record["continuation"]["decision"] == "NO_PROGRESS"
    if mode == "enforce":
        assert decision["continue"] is False and saved["pause_status"] == "PAUSED_NO_PROGRESS"
        args = SimpleNamespace(thread_id="fixture", fund_code=CODE, rerun_current_window=False, run_dir=None)
        # 同轮恢复仅在原目录与原身份一致时允许。
        monkeypatch.setattr(gate, "PROJECT", tmp_path)
        gate.arm(args, AT + timedelta(minutes=5), Path(ticket["run_dir"]).name, path)
        assert read(path)["armed_at"] == AT.isoformat() and read(path)["enabled"]
