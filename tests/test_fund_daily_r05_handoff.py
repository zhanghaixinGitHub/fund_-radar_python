"""R05/T06 仅在独立目录模拟原票据、原件及派工进程中断。"""

import json
import sys
from contextlib import nullcontext
from copy import deepcopy
from datetime import datetime, timedelta
from hashlib import sha256

import pytest
from app.commands import fund_daily_commander as command
from app.services import fund_daily_budget as budget
from app.services import fund_exposure_common as exposure
from app.services.fund_daily_commander import Commander, identity, merge_worker_receipt
from app.services.fund_daily_handoff import receipt_id, template_order
from app.services.fund_daily_scope import select_single_holding, single_run_name
from app.services.fund_exposure_common import read
from app.services.fund_materials_store import versioned_save
from tests.test_fund_daily_commander import audit, state

AT = datetime.fromisoformat("2026-12-17T00:30:00+08:00")
CODE = "002112"


@pytest.fixture
def case(tmp_path, monkeypatch):
    from app.commands import fund_daily_check, fund_daily_prediction
    from app.services import prediction_trial_v2

    clock = [AT]
    monkeypatch.setattr(exposure, "now", lambda: clock[0])
    monkeypatch.setattr(command, "now", lambda: clock[0])
    monkeypatch.setattr(command, "PROJECT", tmp_path)
    monkeypatch.setattr(budget, "GATE_ROOT", tmp_path / "gate")
    monkeypatch.setenv("CODEX_THREAD_ID", "owner-thread")
    monkeypatch.setattr(fund_daily_prediction, "run_lock", lambda *a, **kw: nullcontext())
    monkeypatch.setattr(prediction_trial_v2, "storage_check", lambda *a: None)
    monkeypatch.setattr(fund_daily_check, "read_supplement_work", lambda directory, s, at: audit(s))
    return setup_case(tmp_path, clock)


def setup_case(tmp_path, clock, *, code=CODE, duration=180):
    directory = tmp_path / ".local-runs" / single_run_name(AT, code)
    s = state([code])
    s.update(scope_selection=select_single_holding(code, [code]), checked_at=AT.isoformat())
    s["window"].update(window_open_at=AT.isoformat(), base_nav_date="2026-12-16", target_nav_date="2026-12-17",
                       deadline_at=(AT + timedelta(minutes=duration)).isoformat())
    ticket = {"run_dir": str(directory), "fund_code": code, "enabled": True, "day": "2026-12-17",
              "armed_at": AT.isoformat(), "thread_id": "owner-thread", "identity": identity(s)}
    versioned_save(budget.GATE_ROOT / "funds" / code / "armed.json", ticket)
    versioned_save(directory / "run.json", s)
    task = {"fund_code": code, "field": "NAV", "required_date": "2026-12-16"}
    item = {**task, "status": "NOT_ATTEMPTED", "attempted_at": "", "attempted_source": "待取",
            "summary": "待取", "next_source": "官网", "evidence_ref": "placeholder"}
    versioned_save(directory / "supplement-catalog.json", {
        "job_id": "same-run", "window": s["window"], "tasks": [task],
    })
    versioned_save(directory / "source-rechecks.json", {"job_id": "same-run", "items": [item]})
    versioned_save(directory / "supplement-funds" / f"{code}.json", {
        "fund_code": code, "job_id": "same-run", "window": s["window"], "day": ticket["day"], "items": [item],
    })
    proof = directory / "proof.txt"
    proof.write_bytes(b"source unavailable")
    row = {**task, "status": "TEMPORARY_FAILURE", "attempted_at": AT.isoformat(), "attempted_source": "官网",
           "summary": "暂时不可用", "next_source": "原发布页", "observations": {"status": 503},
           "evidence_ref": str(proof), "evidence_sha256": sha256(proof.read_bytes()).hexdigest()}
    receipt = {"identity": identity(s), "fund_code": code, "reviewed_by": "reviewer", "items": [row]}
    return directory, s, clock, receipt


def commander(case):
    directory, s, clock, _ = case
    return Commander(directory, s, clock[0], audit=audit(s))


def dispatch(case):
    directory, s, _, receipt = case
    code = receipt["fund_code"]
    row = commander(case).change("dispatch", code=code, worker="worker-A")["funds"][0]
    receipt.update(template_order(directory, identity(s), code))
    assert row["dispatch"] == receipt["dispatch"]
    return receipt["dispatch"]


def merge(case, incoming=None):
    directory, s, clock, receipt = case
    s["checked_at"] = clock[0].isoformat()
    return merge_worker_receipt(directory, s, incoming or receipt, project=directory.parent.parent)


@pytest.mark.parametrize(("code", "minutes"), [("002112", 120), ("008888", 45), ("017437", 120)])
def test_dispatch_is_bound_to_original_deadline_and_checkpoint(case, tmp_path, code, minutes):
    if code != CODE:
        case = setup_case(tmp_path, case[2], code=code, duration=minutes if minutes < 120 else 240)
    directory, _, clock, _ = case
    clock[0] += timedelta(minutes=10)
    order = dispatch(case)
    assert order["deadline_at"] == (AT + timedelta(minutes=minutes)).isoformat()
    assert order["worker"] == "worker-A" and order["run_dir"] == str(directory)
    commander(case).change("checkpoint", reason="等待交回")
    c = commander(case)
    assert c.control["status"] == "INTERRUPTED"
    assert c.control["events"][-1]["assignment_id"] == order["assignment_id"]
    assert c.snapshot()["funds"][0]["action"] == "COLLECT_WORKER"
    with pytest.raises(ValueError, match="MERGED_RECEIPT_REQUIRED"):
        c.change("accept", code=code)
    with pytest.raises(ValueError, match="DUPLICATE_ASSIGNMENT"):
        c.change("dispatch", code=code, worker="other")


def test_validated_handoff_after_interruption_is_accepted_once(case):
    directory, _, _, receipt = case
    order = dispatch(case)
    result = merge(case)
    assert result["handoff"]["status"] == "AWAITING_ACCEPT"
    c = commander(case)
    assert c.snapshot()["funds"][0]["action"] == "VERIFY_RETURN"
    assert [e["action"] for e in c.control["events"]] == ["DISPATCH", "MERGE"]
    with pytest.raises(ValueError, match="ACCEPT_FIRST"):
        c.change("release", code=CODE, reason="不得跳过接收")
    assert merge(case)["handoff"]["status"] == "AWAITING_ACCEPT"
    c.change("accept", code=CODE)
    before = (directory / "commander.json").read_bytes()
    assert merge(case)["handoff"]["status"] == "ALREADY_ACCEPTED"
    commander(case).change("accept", code=CODE)
    assert (directory / "commander.json").read_bytes() == before
    assert list(c.control["accepted_receipts"]) == [receipt_id(receipt)]
    assert c.control["events"][-1]["assignment_id"] == order["assignment_id"]
    assert not c.control["assignments"] and not c.snapshot()["can_finish"]
    original = deepcopy(receipt)
    assert dispatch(case)["assignment_id"] != order["assignment_id"]
    assert merge(case, original)["handoff"]["status"] == "ALREADY_ACCEPTED"
    assert commander(case).control["assignments"][CODE] == "worker-A"


@pytest.mark.parametrize("key", ["assignment_id", "worker", "run_dir", "deadline_at", "dispatched_at"])
def test_misbound_receipts_never_reach_ledger(case, key):
    directory, _, _, receipt = case
    dispatch(case)
    receipt["dispatch"][key] += "changed"
    path = directory / "source-rechecks.json"
    before = path.read_bytes()
    with pytest.raises(ValueError, match="DISPATCH_MISMATCH"):
        merge(case)
    assert path.read_bytes() == before and not commander(case).control["acceptances"]


def test_late_result_after_release_or_budget_does_not_mutate_run(case):
    directory, _, clock, receipt = case
    dispatch(case)
    stale = deepcopy(receipt)
    commander(case).change("release", code=CODE, reason="原窗口已退出")
    dispatch(case)
    with pytest.raises(ValueError, match="DISPATCH_MISMATCH"):
        merge(case, stale)
    path = directory / "worker-receipts" / f"{CODE}.json"
    versioned_save(path, receipt)
    clock[0] = AT + timedelta(minutes=120)
    before = (directory / "commander.json").read_bytes()
    with pytest.raises(budget.DailyBudgetReached):
        merge(case)
    assert read(path) == receipt
    assert (directory / "commander.json").read_bytes() == before
    assert read(directory / "source-rechecks.json")["items"][0]["status"] == "NOT_ATTEMPTED"


def test_invalid_or_unreviewed_receipt_is_never_accepted(case):
    _, _, clock, receipt = case
    clock[0] += timedelta(minutes=4)
    dispatch(case)
    with pytest.raises(ValueError, match="STALE_ITEM"):
        merge(case)
    receipt["items"][0]["attempted_at"] = clock[0].isoformat()
    with pytest.raises(ValueError, match="IDENTITY"):
        merge(case, {**receipt, "reviewed_by": " "})
    receipt["items"][0]["evidence_sha256"] = "f" * 64
    with pytest.raises(ValueError, match="EVIDENCE_HASH"):
        merge(case)
    assert commander(case).control["assignments"][CODE]


def test_modified_ledger_blocks_deferred_accept(case):
    directory, *_ = case
    dispatch(case)
    merge(case)
    path = directory / "supplement-funds" / f"{CODE}.json"
    versioned_save(path, {**read(path), "items": []})
    with pytest.raises(ValueError, match="MERGED_RECEIPT_REQUIRED"):
        commander(case).change("accept", code=CODE)
    assert not commander(case).control["acceptances"]


def test_old_commander_cannot_overwrite_a_handoff_or_accept_without_merge_event(case):
    directory, *_ = case
    dispatch(case)
    stale = commander(case)
    merge(case)
    with pytest.raises(ValueError, match="CONTROL_CHANGED"):
        stale.change("release", code=CODE, reason="过时的退出记录")
    path = directory / "commander.json"
    control = read(path)
    control["events"].pop()
    versioned_save(path, control)
    with pytest.raises(ValueError, match="MERGED_RECEIPT_REQUIRED"):
        commander(case).change("accept", code=CODE)


def test_unfilled_template_and_misbound_ledger_do_not_acknowledge_dispatch(case):
    directory, _, _, receipt = case
    dispatch(case)
    path = directory / "supplement-funds" / f"{CODE}.json"
    ledger = read(path)
    with pytest.raises(ValueError, match="NO_ATTEMPTS"):
        merge(case, {**receipt, "items": ledger["items"]})
    versioned_save(path, {**ledger, "job_id": "other-day"})
    with pytest.raises(ValueError, match="LEDGER_CHANGED"):
        merge(case)
    assert commander(case).control["events"][-1]["action"] == "DISPATCH"


def test_receipt_identity_ignores_wording_but_not_business_observations(case):
    *_, receipt = case
    dispatch(case)
    revised = deepcopy(receipt)
    revised["items"][0].update(summary="同源同因", attempted_at="2026-12-17T00:31:00+08:00")
    revised["items"][0]["observations"].update(checked=4, checked_at="2026-12-17T00:31:00+08:00")
    assert receipt_id(receipt) == receipt_id(revised)
    revised["items"][0]["observations"]["status"] = 200
    assert receipt_id(receipt) != receipt_id(revised)


def test_cli_default_worker_path_and_duplicate_merge(case, monkeypatch, capsys):
    directory, _, _, receipt = case
    dispatch(case)
    versioned_save(directory / "worker-receipts" / f"{CODE}.json", receipt)
    monkeypatch.setattr(sys, "argv", ["cmd", "--action", "merge", "--run-dir", str(directory), "--fund-code", CODE])
    for _ in range(2):
        with pytest.raises(SystemExit) as done:
            command.main()
        assert done.value.code == 2
        result = json.loads(capsys.readouterr().out)
        assert not result["can_finish"]
    assert result["handoff"]["status"] == "ALREADY_ACCEPTED"
    assert [e["action"] for e in commander(case).control["events"]] == ["DISPATCH", "MERGE", "ACCEPT"]
