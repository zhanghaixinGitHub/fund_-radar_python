from datetime import timedelta

import pytest
from app.services.fund_daily_budget import (
    INDEPENDENT_RERUN_TICKET,
    DailyBudgetReached,
    assert_daily_budget,
    complete_round,
    round_progress,
)
from app.services.fund_daily_commander import Commander
from app.services.fund_daily_stop_gate import armed_ticket
from app.services.fund_materials_store import versioned_save
from tests.test_fund_daily_commander import AT, audit, state


def prepare(tmp_path):
    s = state()
    ticket = armed_ticket(tmp_path / "daily-prediction-20261124", s, "original-commander", AT)
    for code in s["scope"]:
        versioned_save(tmp_path / "supplement-funds" / (code + ".json"), {"items": [{
            "fund_code": code, "field": "NAV", "required_date": "2026-11-23", "status": "REVIEW_REQUIRED",
            "attempted_at": AT.isoformat(), "summary": "实际核实但仍缺合格原件，已记录下一来源"}]})
    return s, ticket


def test_old_limits_in_existing_ticket_are_ignored(tmp_path):
    _, ticket = prepare(tmp_path)
    ticket.update(limits={"max_runtime_minutes": 540, "max_rounds": 5}, completed_rounds=6)
    progress = round_progress(ticket, AT + timedelta(hours=10))
    assert progress["elapsed_minutes"] == 600 and progress["current_round"] == 7
    assert progress["max_runtime_minutes"] == 300 and progress["limit_reached"]
    assert progress["deadline_at"] == (AT + timedelta(hours=5)).isoformat()


def test_budget_blocks_new_work_for_paused_batch_only(tmp_path, monkeypatch):
    _, ticket = prepare(tmp_path)
    ticket["enabled"] = False
    versioned_save(tmp_path / "armed.json", ticket)
    monkeypatch.setattr("app.services.fund_daily_budget.GATE_ROOT", tmp_path)
    cutoff = AT + timedelta(hours=5)
    assert_daily_budget(ticket["run_dir"], cutoff - timedelta(microseconds=1))
    assert_daily_budget(tmp_path / "unrelated-run", cutoff)
    with pytest.raises(DailyBudgetReached, match="DAILY_TIME_LIMIT"):
        assert_daily_budget(ticket["run_dir"], cutoff)


def test_independent_rerun_keeps_old_budget_and_stops_at_earlier_cutoff(tmp_path, monkeypatch):
    from app.services.fund_daily_profiles import fund_checklist_directory

    _, original = prepare(tmp_path)
    original["enabled"] = False
    versioned_save(tmp_path / "armed.json", original)
    monkeypatch.setattr("app.services.fund_daily_budget.GATE_ROOT", tmp_path)
    start = AT + timedelta(hours=6)
    replay = tmp_path / "independent-rerun"
    window_end = start + timedelta(hours=3)
    versioned_save(replay / INDEPENDENT_RERUN_TICKET, {
        "mode": "AUTHORIZED_INDEPENDENT_RERUN", "run_dir": str(replay),
        "armed_at": start.isoformat(), "window_deadline_at": window_end.isoformat(),
    })
    assert_daily_budget(replay, start)
    assert fund_checklist_directory(replay) == replay / "fund-supplements"
    with pytest.raises(DailyBudgetReached, match="DAILY_TIME_LIMIT"):
        assert_daily_budget(original["run_dir"], start)
    with pytest.raises(DailyBudgetReached, match="DAILY_RERUN_WINDOW_EXPIRED"):
        assert_daily_budget(replay, window_end)


@pytest.mark.parametrize("code", ["008888", "002112", "017437"])
def test_single_fund_requires_its_own_ticket_and_obeys_original_window(tmp_path, monkeypatch, code):
    from app.services.fund_daily_scope import single_run_name

    directory = tmp_path / single_run_name(AT, code)
    monkeypatch.setenv("CODEX_THREAD_ID", "single-fund-thread")
    monkeypatch.setattr("app.services.fund_daily_budget.GATE_ROOT", tmp_path)
    _, original = prepare(tmp_path)
    versioned_save(tmp_path / "armed.json", original)
    with pytest.raises(ValueError, match="SINGLE_HOLDING_GATE_NOT_ACTIVE"):
        assert_daily_budget(directory, AT)
    ticket_path = tmp_path / "funds" / code / "armed.json"
    ticket = armed_ticket(directory, {}, "single-fund-thread", AT, fund_code=code)
    versioned_save(ticket_path, ticket)
    cutoff = AT + timedelta(hours=2)
    assert round_progress(ticket, AT)["max_runtime_minutes"] == 120
    assert_daily_budget(original["run_dir"], cutoff)
    assert_daily_budget(directory, cutoff - timedelta(microseconds=1))
    with pytest.raises(DailyBudgetReached, match="本轮已达 120 分钟"):
        assert_daily_budget(directory, cutoff)
    end = AT + timedelta(hours=1)
    versioned_save(directory / "run.json", {"window": {"deadline_at": end.isoformat()}})
    with pytest.raises(DailyBudgetReached, match="SINGLE_HOLDING_WINDOW_EXPIRED"):
        assert_daily_budget(directory, end)


def test_rounds_can_continue_past_five_and_duplicate_record_does_not_increment(tmp_path):
    s, ticket = prepare(tmp_path)
    for number in range(1, 7):
        checked = AT + timedelta(minutes=number)
        c = Commander(tmp_path, s, checked, audit=audit(s))
        for code in s["scope"]:
            c.change("accept", code=code)
        ticket, outcome = complete_round(ticket, c, checked)
        assert outcome == "RECORDED" and ticket["completed_rounds"] == number
        same, outcome = complete_round(ticket, c, checked)
        assert outcome == "ALREADY_RECORDED" and same["completed_rounds"] == number
    assert len(ticket["round_history"]) == 6
    assert all(row["scope"] == s["scope"] for row in ticket["round_history"])


def test_one_fund_and_unattempted_rows_cannot_be_claimed_as_full_round(tmp_path):
    s, ticket = prepare(tmp_path)
    checked = AT + timedelta(minutes=1)
    c = Commander(tmp_path, s, checked, audit=audit(s))
    c.change("accept", code=s["scope"][0])
    with pytest.raises(ValueError, match="NOT_REVIEWED"):
        complete_round(ticket, c, checked)
    for code in s["scope"]:
        versioned_save(tmp_path / "supplement-funds" / (code + ".json"), {"items": [{"status": "NOT_ATTEMPTED"}]})
        c.change("accept", code=code)
    with pytest.raises(ValueError, match="NOT_REVIEWED"):
        complete_round(ticket, c, checked)


@pytest.mark.parametrize("pause_status, elapsed, resumes", [
    ("PAUSED_ROUND_LIMIT", 30, True), ("PAUSED_TIME_LIMIT", 30, True),
    ("PAUSED_TIME_LIMIT", 300, False), ("PAUSED_WINDOW_EXPIRED", 30, False),
])
def test_rearming_keeps_history_and_respects_time_limit(tmp_path, monkeypatch, pause_status, elapsed, resumes):
    from app.commands import fund_daily_gate
    from app.services import prediction_trial_v2
    from app.services.fund_exposure_common import read

    root = tmp_path / ".local-runs"
    root.mkdir()
    directory = root / "daily-prediction-20261124"
    s = state()
    versioned_save(directory / "run.json", s)
    ticket = armed_ticket(directory, s, "original-commander", AT)
    ticket.update(completed_rounds=5, round_started_at=(AT + timedelta(minutes=5)).isoformat(), enabled=False,
                  pause_status=pause_status, paused_at=(AT + timedelta(minutes=5)).isoformat(),
                  limits={"max_runtime_minutes": 540, "max_rounds": 5})
    gate_root = root / "daily-recovery"
    versioned_save(gate_root / "armed.json", ticket)
    monkeypatch.setattr(fund_daily_gate, "PROJECT", tmp_path)
    monkeypatch.setattr(fund_daily_gate, "GATE_ROOT", gate_root)
    monkeypatch.setattr(fund_daily_gate, "now", lambda: AT + timedelta(minutes=elapsed))
    monkeypatch.setattr(prediction_trial_v2, "storage_check", lambda since: {})
    monkeypatch.setattr("sys.argv", ["gate", "--action", "arm", "--thread-id", "original-commander"])
    fund_daily_gate.main()
    saved = read(gate_root / "armed.json")
    assert saved["armed_at"] == ticket["armed_at"] and saved["completed_rounds"] == 5
    assert saved["round_started_at"] == ticket["round_started_at"] and saved["enabled"] is resumes
    assert "limits" not in saved
    if resumes:
        assert saved["previous_pause"] == {"status": pause_status, "at": ticket["paused_at"]}
