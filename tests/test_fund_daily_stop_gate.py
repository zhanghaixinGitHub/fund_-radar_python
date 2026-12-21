from copy import deepcopy
from datetime import datetime, timedelta

import pytest
from app.services.fund_daily_commander import identity
from app.services.fund_daily_stop_gate import allow_current_window_rerun, armed_ticket, evaluate_stop

AT = datetime.fromisoformat("2026-11-24T10:00:00+08:00")
THREAD = "daily-commander"


def inputs(tmp_path):
    state = {"owner_user_id": "owner", "scope": ["000001"], "supplement_run_id": "original-run",
             "checked_at": AT.isoformat(), "window": {"target_nav_date": "2026-11-24",
             "base_nav_date": "2026-11-23", "deadline_at": "2026-11-24T15:00:00+08:00"}}
    ticket = armed_ticket(tmp_path / "daily-prediction-20261124", state, THREAD, AT)
    event = {"hook_event_name": "Stop", "session_id": THREAD, "turn_id": "original-turn",
             "stop_hook_active": False, "last_assistant_message": "所有任务已经完成"}
    snapshot = {"status": "CONTINUE", "can_finish": False, "live_verified": False,
                "next_action": "CONTINUE", "counts": {"RETURN_TO_WORKER": 1},
                "funds": [{"fund_code": "000001", "action": "RETURN_TO_WORKER"}]}
    control = {"identity": identity(state), "status": "OPEN"}
    return state, ticket, event, snapshot, control


@pytest.mark.parametrize("already_continued", [False, True])
def test_unfinished_business_blocks_stop_repeatedly_despite_claimed_success(tmp_path, already_continued):
    state, ticket, event, snapshot, control = inputs(tmp_path)
    event["stop_hook_active"] = already_continued
    decision, record = evaluate_stop(event, ticket, AT, snapshot=snapshot, state=state, control=control)
    assert decision["decision"] == "block" and "000001" in decision["reason"]
    assert not record["accepted"]


def test_final_live_acceptance_and_formal_finish_are_both_required(tmp_path):
    state, ticket, event, snapshot, control = inputs(tmp_path)
    snapshot.update(status="SUCCEEDED", can_finish=True, live_verified=True)
    assert evaluate_stop(event, ticket, AT, snapshot=snapshot, state=state, control=control)[0]["decision"] == "block"
    control["status"] = "SUCCEEDED"
    decision, record = evaluate_stop(event, ticket, AT, snapshot=snapshot, state=state, control=control)
    assert decision == {} and record["status"] == "ACCEPTED"
    snapshot["live_verified"] = False
    assert evaluate_stop(event, ticket, AT, snapshot=snapshot, state=state, control=control)[0]["decision"] == "block"


def test_single_fund_stop_ignores_other_chats_and_rejects_widened_scope(tmp_path):
    from app.services.fund_daily_scope import select_single_holding, single_run_name

    state, _, event, snapshot, _ = inputs(tmp_path)
    code = "008888"
    scoped = {**state, "scope": [code], "status": "READY_FOR_DISPATCH",
              "scope_selection": select_single_holding(code, [code, "000001"])}
    directory = tmp_path / single_run_name(AT, code)
    ticket = armed_ticket(directory, scoped, THREAD, AT, fund_code=code)
    assert evaluate_stop({**event, "session_id": "other"}, ticket, AT)[0] == {}
    changed = {**scoped, "scope": [code, "000001"]}
    assert evaluate_stop(event, ticket, AT, state=changed)[1]["status"] == "BLOCKED_IDENTITY_CHANGED"
    snapshot.update(status="SUCCEEDED", can_finish=True, live_verified=True)
    control = {"status": "SUCCEEDED", "identity": identity(scoped)}
    assert evaluate_stop(event, ticket, AT, state=scoped, snapshot=snapshot, control=control)[1]["accepted"]
    skipped = {**scoped, "scope": [], "status": "NO_POSITIVE_POSITION",
               "scope_selection": select_single_holding(code, ["000001"])}
    skip_ticket = armed_ticket(directory, skipped, THREAD, AT, fund_code=code)
    assert evaluate_stop(event, skip_ticket, AT, state=skipped)[1]["status"] == "SKIPPED_NO_POSITIVE_POSITION"


def test_008888_stop_pauses_at_two_hours(tmp_path):
    from app.services.fund_daily_scope import single_run_name

    _, _, event, _, _ = inputs(tmp_path)
    at = AT.replace(hour=0, minute=30)
    ticket = armed_ticket(tmp_path / single_run_name(at, "008888"), {}, THREAD, at, fund_code="008888")
    cutoff = AT.replace(hour=2, minute=30)
    assert evaluate_stop(event, ticket, cutoff - timedelta(microseconds=1), state={})[0]["decision"] == "block"
    decision, record = evaluate_stop(event, ticket, cutoff, state={})
    assert decision["continue"] is False and "120 分钟" in decision["stopReason"]
    assert record["status"] == "PAUSED_TIME_LIMIT" and record["budget"]["deadline_at"] == cutoff.isoformat()


@pytest.mark.parametrize("status", ["WAITING", "DONE_WITH_GAPS"])
def test_waiting_and_abstention_do_not_meet_full_acceptance_threshold(tmp_path, status):
    state, ticket, event, snapshot, control = inputs(tmp_path)
    snapshot.update(status=status, can_finish=True, live_verified=True)
    control["status"] = status
    assert evaluate_stop(event, ticket, AT, snapshot=snapshot, state=state, control=control)[0]["decision"] == "block"


def test_different_chat_unarmed_task_and_user_interrupt_are_unaffected(tmp_path):
    state, ticket, event, _, _ = inputs(tmp_path)
    for key, value in [("session_id", "another-chat"), ("hook_event_name", "SubagentStop"),
                       ("hook_event_name", "Interrupt")]:
        changed = {**event, key: value}
        assert evaluate_stop(changed, ticket, AT)[0] == {}
    assert evaluate_stop(event, {**ticket, "enabled": False}, AT)[0] == {}


def test_missing_initialization_and_changed_scope_cannot_pass(tmp_path):
    state, ticket, event, snapshot, control = inputs(tmp_path)
    assert evaluate_stop(event, ticket, AT, state={})[1]["status"] == "BLOCKED_NOT_STARTED"
    changed = deepcopy(state)
    changed["scope"] = []
    assert evaluate_stop(event, ticket, AT, state=changed)[1]["status"] == "BLOCKED_IDENTITY_CHANGED"


def test_expired_real_window_pauses_without_claiming_acceptance(tmp_path):
    state, ticket, event, _, _ = inputs(tmp_path)
    ticket["armed_at"] = AT.replace(hour=14).isoformat()
    decision, record = evaluate_stop(event, ticket, AT.replace(hour=16), state=state)
    assert decision["continue"] is False
    assert record == {"status": "PAUSED_WINDOW_EXPIRED", "accepted": False}
    _, record = evaluate_stop(event, ticket, AT.replace(day=25), state=state)
    assert record["status"] == "PAUSED_DATE_CHANGED" and not record["accepted"]


def test_current_window_rerun_preserves_expired_binding_and_still_blocks_stop(tmp_path):
    state, previous, event, snapshot, control = inputs(tmp_path)
    at = AT.replace(hour=16)
    rerun = {**state, "supplement_run_id": "another-period",
             "checked_at": at.isoformat(),
             "window": {"target_nav_date": "2026-11-25", "base_nav_date": "2026-11-24",
                        "deadline_at": "2026-11-25T00:00:00+08:00"}}
    current = armed_ticket(tmp_path / "daily-prediction-20261124-target-20261125", rerun, THREAD, at, rerun=True)
    with pytest.raises(ValueError, match="STOP_GATE_RERUN_REQUIRES_EXPIRED_ORIGINAL"):
        allow_current_window_rerun(previous, current, AT)
    allow_current_window_rerun(previous, current, at)
    assert previous["identity"] == identity(state) and current["identity"] == identity(rerun)
    assert evaluate_stop(event, current, at, snapshot=snapshot, state=rerun, control=control)[0]["decision"] == "block"


@pytest.mark.parametrize("offset, status", [
    (timedelta(microseconds=-1), "BLOCKED_INCOMPLETE"),
    (timedelta(), "PAUSED_TIME_LIMIT"),
    (timedelta(hours=8), "PAUSED_TIME_LIMIT"),
])
def test_stop_pauses_at_five_hours_even_with_old_limits(tmp_path, offset, status):
    state, ticket, event, snapshot, control = inputs(tmp_path)
    started = AT.replace(hour=3)
    ticket.update(armed_at=started.isoformat(), completed_rounds=6,
                  limits={"max_runtime_minutes": 540, "max_rounds": 5})
    event["stop_hook_active"] = True
    at = started + timedelta(hours=5) + offset
    decision, record = evaluate_stop(event, ticket, at, snapshot=snapshot, state=state, control=control)
    assert record["status"] == status and not record["accepted"]
    if status == "PAUSED_TIME_LIMIT":
        assert decision["continue"] is False and record["budget"]["max_runtime_minutes"] == 300
    else:
        assert decision["decision"] == "block"


@pytest.mark.parametrize("finish_offset, accepted", [(timedelta(seconds=-1), True), (timedelta(), False)])
def test_stop_at_limit_checks_when_formal_finish_happened(tmp_path, finish_offset, accepted):
    state, ticket, event, snapshot, control = inputs(tmp_path)
    cutoff = AT.replace(hour=14)
    ticket["armed_at"] = (cutoff - timedelta(hours=5)).isoformat()
    snapshot.update(status="SUCCEEDED", can_finish=True, live_verified=True)
    control.update(status="SUCCEEDED", events=[{"action": "FINISH", "at": (cutoff + finish_offset).isoformat()}])
    decision, record = evaluate_stop(event, ticket, cutoff, snapshot=snapshot, state=state, control=control)
    assert record["accepted"] is accepted
    assert decision == {} if accepted else decision["continue"] is False


def hook_command(tmp_path, monkeypatch, *, session=THREAD):
    import io
    import json
    import sys

    from app.commands import fund_daily_gate as command
    from app.services.fund_materials_store import versioned_save

    _, ticket, event, _, _ = inputs(tmp_path)
    versioned_save(tmp_path / "armed.json", ticket)
    event.update(session_id=session, last_assistant_message="不应保存的对话正文")
    monkeypatch.setattr(command, "GATE_ROOT", tmp_path)
    monkeypatch.setattr(command, "now", lambda: AT.replace(hour=14))
    monkeypatch.setattr(sys, "argv", ["gate", "--action", "hook", "--thread-id", THREAD])
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(event)))
    monkeypatch.setattr("app.services.prediction_trial_v2.storage_check", lambda _: None)
    return command


@pytest.mark.parametrize("elapsed, pause", [(timedelta(hours=4), False), (timedelta(hours=5), True)])
def test_real_entry_records_safe_identity_and_reports_time_limit(tmp_path, monkeypatch, capsys, elapsed, pause):
    import json

    from app.services.fund_exposure_common import read

    command = hook_command(tmp_path, monkeypatch)
    monkeypatch.setattr(command, "now", lambda: AT + elapsed)
    command.main()
    decision = json.loads(capsys.readouterr().out)
    entry = read(tmp_path / "last-hook-invocation.json")
    assert entry["applicable"] and entry["session_id"] == THREAD and entry["turn_id"] == "original-turn"
    assert "不应保存的对话正文" not in json.dumps(entry, ensure_ascii=False)
    ticket = read(tmp_path / "armed.json")
    assert ticket["enabled"] is not pause
    if pause:
        assert decision["continue"] is False and ticket["pause_status"] == "PAUSED_TIME_LIMIT"
    else:
        assert decision["decision"] == "block" and "pause_status" not in ticket
    assert not read(tmp_path / "last-stop-check.json")["accepted"]


def test_unrelated_real_entry_is_visible_but_never_runs_business_acceptance(tmp_path, monkeypatch, capsys):
    import json

    from app.services.fund_exposure_common import read

    command = hook_command(tmp_path, monkeypatch, session="another-chat")
    monkeypatch.setattr("app.services.fund_daily_stop_gate.evaluate_stop",
                        lambda *a, **kw: pytest.fail("不能验收另一条聊天"))
    command.main()
    assert json.loads(capsys.readouterr().out) == {}
    assert not read(tmp_path / "last-hook-invocation.json")["applicable"]
    assert not (tmp_path / "last-stop-check.json").exists()
    assert read(tmp_path / "armed.json")["enabled"]


@pytest.mark.parametrize("session", [THREAD, "another-chat"])
def test_entry_storage_failure_never_writes_receipts_or_blocks_unrelated_chat(tmp_path, monkeypatch, capsys, session):
    import json

    command = hook_command(tmp_path, monkeypatch, session=session)

    def fail(_):
        raise OSError("storage unavailable")

    monkeypatch.setattr("app.services.prediction_trial_v2.storage_check", fail)
    command.main()
    response = json.loads(capsys.readouterr().out)
    assert response.get("continue") is False if session == THREAD else response == {}
    assert not (tmp_path / "last-hook-invocation.json").exists()
    assert not (tmp_path / "last-stop-check.json").exists()


def test_single_fund_independent_rerun_preserves_source_and_gets_fresh_budget(tmp_path):
    from app.services.fund_daily_budget import INDEPENDENT_RERUN_TICKET, round_progress
    from app.services.fund_daily_scope import select_single_holding, single_run_name
    from app.services.fund_daily_stop_gate import allow_independent_rerun
    from app.services.fund_materials_store import versioned_save

    source_state, previous, event, snapshot, _ = inputs(tmp_path)
    source_state.update(scope=["002112"], scope_selection=select_single_holding("002112", ["002112"]))
    source = tmp_path / single_run_name(AT, "002112")
    previous = armed_ticket(source, source_state, THREAD, AT, fund_code="002112")
    previous.update(enabled=False, pause_status="PAUSED_TIME_LIMIT")
    versioned_save(source / "run.json", source_state)
    directory = tmp_path / "independent-rerun-002112"
    versioned_save(directory / INDEPENDENT_RERUN_TICKET, {
        "mode": "AUTHORIZED_INDEPENDENT_RERUN", "run_dir": str(directory),
        "armed_at": AT.isoformat(), "window_deadline_at": source_state["window"]["deadline_at"],
        "fund_code": "002112", "source_run_dir": str(source),
    })
    rerun_state = {**source_state, "supplement_run_id": "independent-rerun-job", "status": "READY_FOR_DISPATCH"}
    bound_at = AT + timedelta(minutes=2)
    current = armed_ticket(directory, rerun_state, THREAD, bound_at, fund_code="002112")
    current = allow_independent_rerun(previous, current, bound_at)
    assert current["armed_at"] == AT.isoformat() == current["round_started_at"]
    assert current["previous_run_dir"] == str(source)
    assert current["source_run_dir"] == str(source)
    assert round_progress(current, AT)["deadline_at"] == AT.replace(hour=12).isoformat()
    control = {"identity": identity(rerun_state), "status": "OPEN"}
    decision, _ = evaluate_stop(event, current, AT, snapshot=snapshot, state=rerun_state, control=control)
    assert decision["decision"] == "block"
    _, record = evaluate_stop(event, current, AT + timedelta(hours=2), state=rerun_state)
    assert record["status"] == "PAUSED_TIME_LIMIT"
