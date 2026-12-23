"""模拟本地调度库、轮次日志和结束票据，不派发真实任务。"""

import io
import json
import sqlite3
import sys
from contextlib import closing
from datetime import datetime, timedelta

import pytest
from app.commands import fund_daily_gate as gate
from app.services import fund_daily_execution as execution
from app.services.fund_daily_commander import identity
from app.services.fund_daily_execution_view import markdown
from app.services.fund_daily_run_audit import CODES, TARGET, audit_runs, plan
from app.services.fund_daily_scope import select_single_holding, single_run_name
from app.services.fund_daily_stop_gate import armed_ticket
from app.services.fund_exposure_common import read
from app.services.fund_materials_store import versioned_save

AT = datetime.fromisoformat("2026-12-17T00:30:00+08:00")
CODE = "002112"
THREAD = "agent-0001"


def database(home, runs=(), models=(TARGET,), *, outside=False, begun=True):
    home.mkdir(exist_ok=True)
    (home / "sqlite").mkdir()
    with closing(sqlite3.connect(home / "sqlite/codex.db")) as db:
        db.execute("CREATE TABLE automations (id, status, model, reasoning_effort)")
        db.execute("CREATE TABLE automation_runs (automation_id, thread_id, created_at, status)")
        db.executemany("INSERT INTO automations VALUES (?,?,?,?)", [(c, "ACTIVE", *TARGET) for c in CODES])
        db.executemany("INSERT INTO automation_runs VALUES (?,?,?,?)", [
            (code, thread, int(at.timestamp() * 1000), status) for code, thread, at, status in runs])
        db.commit()
    folder = home / ("other" if outside else "sessions")
    folder.mkdir()
    path = folder / f"rollout-abc-{THREAD}.jsonl"
    with closing(sqlite3.connect(home / "state_5.sqlite")) as db:
        db.execute("CREATE TABLE threads (id,rollout_path,model)")
        db.execute("INSERT INTO threads VALUES (?,?,?)", (THREAD, str(path), TARGET[0]))
        db.commit()
    msgs = [("session_meta", {"id": THREAD})]
    if begun:
        msgs.append(("event_msg", {"type": "task_started", "turn_id": "first"}))
    for model, effort in models:
        msgs.append(("turn_context", {"turn_id": "first", "model": model, "effort": effort}))
    msgs += [("response_item", {"text": "PRIVATE-CONVERSATION"}), ("event_msg", {"type": "task_complete",
             "turn_id": "first"}), ("turn_context", {"turn_id": "human", "model": "manual-model"})]
    path.write_text("".join(json.dumps({"type": kind, "timestamp": (AT + timedelta(seconds=i)).isoformat(),
                                       "payload": payload}) + "\n" for i, (kind, payload) in enumerate(msgs)),
                    encoding="utf-8")
    return path


def one(at=AT):
    return {"day": str(at.date()), "thread_id": THREAD, "fund_code": CODE}


@pytest.fixture
def paused_history(tmp_path, monkeypatch):
    from app.commands.fund_daily_execution import record_pauses

    monkeypatch.setattr("app.services.prediction_trial_v2.storage_check", lambda since: None)
    home, root = tmp_path / "codex", tmp_path / "gate"
    database(home)
    code = "008888"
    start = AT - timedelta(hours=10)
    at = AT + timedelta(days=1, hours=11)

    def sql(query, *params):
        with closing(sqlite3.connect(home / "sqlite/codex.db")) as db, db:
            db.execute(query, params)

    for column in ("created_at", "updated_at", "rrule"):
        sql(f"ALTER TABLE automations ADD COLUMN {column}")
    sql("UPDATE automations SET status='PAUSED',created_at=?,updated_at=?,rrule=? WHERE id=?",
        int((start - timedelta(days=1)).timestamp() * 1000), int(start.timestamp() * 1000),
        "FREQ=DAILY;BYHOUR=0;BYMINUTE=30", code)

    def record():
        return record_pauses(root, home, code, at)

    def check(when=at, **kwargs):
        report = audit_runs(when, home=home, pause_root=root, **kwargs)
        return [r["status"] for r in report["schedule"] if r["fund_code"] == code]

    return record, check, sql, at, root, home


@pytest.mark.parametrize("status", ["ACTIVE", "PAUSED"])
def test_original_pauses_survive_resume_and_repause(paused_history, status):
    from app.services.fund_daily_resource_periods import execution as resource_execution

    record, check, sql, at, root, home = paused_history
    paths = record()
    assert record() == paths and len(paths) == 2
    sql("UPDATE automations SET status=?,updated_at=? WHERE id='008888'", status, int(at.timestamp() * 1000))
    assert check() == ["PAUSED", "PAUSED"]
    assert resource_execution(root, home, at, {})["008888"]["dispatch"] == "PAUSED"
    expected = "PAUSED" if status == "PAUSED" else "LATE_NO_DISPATCH"
    assert check(at + timedelta(days=1)) == ["PAUSED", "PAUSED", expected]
    assert check(ticket=dict(one(at), fund_code="008888"))[-1] == "ARMED_WITHOUT_DISPATCH"
    sql("INSERT INTO automation_runs VALUES (?,?,?,?)", "008888", THREAD, int(AT.timestamp() * 1000), "COMPLETED")
    assert check() == ["DISPATCHED", "PAUSED"]


@pytest.mark.parametrize("issue", ["recreated", "wrong_day", "corrupt", "future", "wrong_count", "no_database"])
def test_pause_receipt_does_not_waive_unrelated_missing_runs(paused_history, issue):
    from pathlib import Path

    from app.services.direction_1d_protocol import digest

    record, check, sql, at, _, home = paused_history
    first, last = map(Path, record())
    sql("UPDATE automations SET status='ACTIVE' WHERE id='008888'")
    if issue == "recreated":
        sql("UPDATE automations SET created_at=created_at+1 WHERE id='008888'")
    elif issue == "no_database":
        (home / "sqlite/codex.db").rename(home / "sqlite/isolated.db")
    else:
        row = read(last)
        if issue == "wrong_day":
            row = read(first)
        if issue == "wrong_count":
            row["dispatch_count"] = 1
        if issue == "future":
            row["checked_at"] = (at + timedelta(days=1)).isoformat()
        last.write_text(json.dumps(dict(payload=row, hash="bad" if issue == "corrupt" else digest(row))),
                        encoding="utf-8")
    assert check()[-1] == ("UNKNOWN" if issue == "no_database" else "LATE_NO_DISPATCH")


def test_pause_capture_uses_only_proven_past_slots(paused_history):
    record, _, sql, at, _, _ = paused_history
    sql("INSERT INTO automation_runs VALUES (?,?,?,?)", "008888", THREAD, int(AT.timestamp() * 1000), "COMPLETED")
    assert len(record()) == 1
    sql("UPDATE automations SET updated_at=? WHERE id='008888'", int(at.timestamp() * 1000))
    assert record() == []
    sql("UPDATE automations SET status='ACTIVE' WHERE id='008888'")
    with pytest.raises(ValueError, match="NOT_PAUSED"):
        record()


def test_times_and_missing_dispatch(tmp_path):
    database(tmp_path)
    assert plan(AT.date(), "017437").hour == 7
    assert plan(AT.date() - timedelta(days=1), "017437").hour == 0
    assert [x["status"] for x in audit_runs(AT, home=tmp_path)["schedule"]] == ["PENDING", "PENDING", "NOT_DUE"]
    late = audit_runs(AT + timedelta(minutes=15), home=tmp_path)
    assert [x["status"] for x in late["schedule"]] == ["LATE_NO_DISPATCH", "LATE_NO_DISPATCH", "NOT_DUE"]
    tomorrow = audit_runs(AT + timedelta(days=1), home=tmp_path)
    assert sum(x["status"] == "POSSIBLE_MISSED" for x in tomorrow["schedule"]) == 3


def test_trading_day_change_keeps_old_weekend_and_other_funds(tmp_path):
    database(tmp_path)
    at = AT + timedelta(days=11, hours=9)
    audit = audit_runs(at, home=tmp_path, start_day=AT.date(), inspect_all=True)
    statuses = {(r["day"], r["fund_code"]): r["status"] for r in audit["schedule"]}
    assert statuses["2026-12-19", "008888"] == "POSSIBLE_MISSED"
    assert statuses["2026-12-22", "008888"] == "POSSIBLE_MISSED"
    assert statuses["2026-12-23", "008888"] == "POSSIBLE_MISSED"
    for day in ("2026-12-26", "2026-12-27"):
        assert statuses[day, "008888"] == "SKIPPED_NON_TRADING_DAY"
        assert all(statuses[day, code] == "POSSIBLE_MISSED" for code in ("002112", "017437"))
        assert not any(i.startswith(day + "/008888/") for i in audit["warnings"])
    assert statuses["2026-12-28", "008888"] == "LATE_NO_DISPATCH"


def test_closed_or_unknown_never_replaces_real_activity_or_missing_scheduler(tmp_path, monkeypatch):
    from app.services import fund_008888_schedule as schedule

    code = "008888"
    at = AT + timedelta(days=8, hours=5)
    day = at.date()
    monkeypatch.setattr(schedule, "day_status", lambda d: "CALENDAR_UNAVAILABLE")
    home = tmp_path / "unavailable"
    def check(**opts):
        data = audit_runs(at, home=home, start_day=day, **opts)
        item, = [r for r in data["schedule"] if r["fund_code"] == code]
        assert f"{day}/{code}/CALENDAR_UNAVAILABLE" in data["warnings"]
        assert not any(f"{code}/LATE_NO_DISPATCH" in w for w in data["warnings"])
        return item
    assert check()["status"] == "UNKNOWN"
    database(home)
    assert check()["status"] == "CALENDAR_UNAVAILABLE"
    assert check(ticket=dict(one(at), fund_code=code))["status"] == "ARMED_WITHOUT_DISPATCH"
    with closing(sqlite3.connect(home / "sqlite/codex.db")) as db, db:
        db.execute("INSERT INTO automation_runs VALUES (?,?,?,?)", (code, THREAD, int(at.timestamp() * 1000), "FAILED"))
    row = check()
    assert row["status"] == "DISPATCHED" and row["scheduler_states"] == ["FAILED"]


def test_pause_recording_uses_same_schedule_and_ignores_closed_days(paused_history, monkeypatch):
    from app.commands.fund_daily_execution import record_pauses
    from app.services import fund_008888_schedule as schedule

    _, _, sql, _, root, home = paused_history
    at = AT + timedelta(days=11, hours=8)
    code = "008888"
    sql("UPDATE automations SET updated_at=?,rrule=? WHERE id=?",
        int((AT + timedelta(days=7)).timestamp() * 1000),
        "FREQ=WEEKLY;BYDAY=MO,TU,WE,TH,FR;BYHOUR=0;BYMINUTE=30", code)
    paths = record_pauses(root, home, code, at)
    assert len(paths) == 3 and all(p.endswith(("24.json", "25.json", "28.json")) for p in paths)
    monkeypatch.setattr(schedule, "day_status", lambda day: "CALENDAR_UNAVAILABLE")
    with pytest.raises(ValueError, match="CALENDAR_UNAVAILABLE"):
        record_pauses(root, home, code, at, day=at.date())


@pytest.mark.parametrize("models,expected", [([TARGET], "MATCH"), ([TARGET, TARGET], "MATCH"),
                                             ([("old", "high"), TARGET], "DIFFERENT"),
                                             ([(TARGET[0], "high")], "DIFFERENT"),
                                             ([(TARGET[0], None)], "UNKNOWN"), ([], "UNKNOWN")])
def test_real_turn_does_not_use_current_settings(tmp_path, models, expected):
    database(tmp_path, [(CODE, THREAD, AT, "IN_PROGRESS")], models=models)
    r = audit_runs(AT + timedelta(minutes=2), ticket=one(), home=tmp_path, inspect_all=True)
    cur = r["current"]
    assert cur["model_check"] == expected and cur["start_delay_seconds"] == 1 and cur["thread_matched"]
    assert cur["model_changed"] == (len(set(models)) > 1)
    assert "PRIVATE-CONVERSATION" not in str(r) and "manual-model" not in str(r)
    assert ("MODEL_DIFFERENT" in r["warnings"]) == (expected == "DIFFERENT")
    if expected == "DIFFERENT":
        assert any("/002112/MODEL_DIFFERENT" in issue for issue in r["warnings"])


@pytest.mark.parametrize("kwargs", [{"outside": True}, {"begun": False}])
def test_uncertain_trace_is_not_proof_of_start(tmp_path, kwargs):
    database(tmp_path, [(CODE, THREAD, AT, "FAILED")], **kwargs)
    result = audit_runs(AT + timedelta(minutes=17), home=tmp_path, inspect_all=True, gate_base=tmp_path)
    assert any("ARM_UNCONFIRMED" in issue for issue in result["warnings"])
    assert any("START_UNKNOWN" in issue for issue in result["warnings"])
    assert any("DISPATCH_FAILED" in issue for issue in result["warnings"])


def test_unavailable_does_not_create_db_or_falsely_report_miss(tmp_path):
    r = audit_runs(AT + timedelta(days=1), home=tmp_path)
    assert "SCHEDULER_UNAVAILABLE" in r["warnings"] and not list(tmp_path.iterdir())
    assert not any("POSSIBLE_MISSED" in issue for issue in r["warnings"])


def test_thread_must_match_and_second_dispatch_is_visible(tmp_path):
    database(tmp_path, [(CODE, t, AT, "IN_PROGRESS") for t in ("different-1", "different-2")])
    r = audit_runs(AT, ticket=one(), home=tmp_path)
    assert not r["current"]["thread_matched"] and r["current"]["dispatched_at"] is None
    assert "DISPATCH_THREAD_UNCONFIRMED" in r["warnings"]
    assert any("MULTIPLE_DISPATCHES" in issue for issue in r["warnings"])


@pytest.fixture
def batch(tmp_path, monkeypatch):
    home = tmp_path / "codex"
    database(home, [(CODE, THREAD, AT, "IN_PROGRESS")])
    monkeypatch.setenv("CODEX_HOME", str(home))
    root = tmp_path / ".local-runs"
    directory = root / single_run_name(AT, CODE)
    folder = root / "daily-recovery" / "funds" / CODE
    state = {"owner_user_id": "private-owner", "supplement_run_id": "job", "checked_at": AT.isoformat(),
             "scope_selection": select_single_holding(CODE, [CODE]), "scope": [CODE], "status": "OPEN",
             "initialization_lock_wait_seconds": 1.25,
             "window": {"window_open_at": AT.replace(minute=0).isoformat(),
                        "deadline_at": (AT + timedelta(hours=1)).isoformat()}}
    versioned_save(directory / "run.json", state)
    binding = identity(state)
    ticket = armed_ticket(directory, state, THREAD, AT, fund_code=CODE)
    gate._save_ticket(folder / "armed.json", ticket)
    common = {"job_id": "job", "window": state["window"]}
    items = [{"fund_code": CODE, "status": s, "field": f} for s, f in (
        ("NOT_ATTEMPTED", "discovery_discussion"), ("REUSED_VERIFIED", "analysis_allocation"),
        ("NOT_PUBLISHED", "NOTICES"), ("NEW_VERIFIED", "advice_conditions"))]
    items[1].update(evidence_sha256="h", observations={"refresh_check": {"status": "UNCHANGED"}})
    tasks = [dict(row) for row in items]
    tasks[1]["refresh_plan"] = {"frequency": "DISCLOSURE", "action": "CHECK_CHANGES",
                                "candidate": {"evidence_sha256": "h"}}
    versioned_save(directory / "supplement-catalog.json", {**common, "tasks": tasks})
    versioned_save(directory / "supplement-funds" / f"{CODE}.json", {**common, "items": items})
    versioned_save(directory / "worker-evidence" / CODE / "observations" / "discovery.json", {
        "identity": binding, "fund_code": CODE, "evidence_eligible": False, "cutoff": AT.isoformat(),
        "shared_cache_hits": 2})
    monkeypatch.setattr(execution, "_history", lambda *args: {"status": "WAITING_HISTORY"})
    return folder, ticket, directory, state


def snap(ticket):
    return {"identity": ticket["identity"], "live_verified": True,
            "funds": [{"fund_code": CODE, "receipt_bound": True, "advice_delivered": True, "missing_horizons": []}],
            "daily_quality": {"fund_code": CODE, "information_cutoff": AT.isoformat(), "passed": True,
                              "ledger": {"critical_pending": ["NOTICES"],
                                         "company_price_checks": {"total": 10, "checked": 9}},
                              "rating": {"kind": "部分分", "as_of": "2026-11-30", "measured_pct": "25",
                                         "carried_pct": "15", "default_pct": "0", "interval_pct": "10",
                                         "missing_pct": "50"},
                              "release": {"release_id": "verified-release", "periods": ["T1", "T5", "T20", "M6"]}}}


def test_report_at_finish_and_closed_stop(batch, monkeypatch):
    folder, ticket, directory, state = batch
    at = AT + timedelta(minutes=8)
    info = execution.save_report(folder, ticket, at, phase="FINISH", snapshot=snap(ticket))
    path = execution.report_path(folder, ticket)
    r = read(path)
    assert info["stop_status"] == "PENDING_STOP" and "等待真实结束回执" in markdown(r)
    assert r["ledger"]["counts"]["NEW_VERIFIED"] == 1 and r["ledger"]["unchanged"] == 1
    assert r["ledger"]["critical_pending"] == ["NOTICES"] and r["ledger"]["total"] == 4
    assert r["shared_cache_hits"] == 2 and r["lock_wait_seconds"] == 1.25
    assert r["deadline_at"] == state["window"]["deadline_at"] and r["elapsed_seconds"] == 480
    assert "25%" in markdown(r) and "9/10 家" in markdown(r) and "4/4" in markdown(r)
    assert "private-owner" not in str(r)
    monkeypatch.setattr(execution, "audit_runs", lambda *a, **k: pytest.fail("结束时不重复读日志"))
    monkeypatch.setattr(execution, "_history", lambda *a: pytest.fail("结束钩子不查询数据库"))
    record = {"accepted": True, "status": "ACCEPTED", "identity": ticket["identity"],
              "thread_id": THREAD, "checked_at": at.isoformat()}
    assert execution._final_status(ticket, record) == "UNCONFIRMED"
    closed = {**ticket, "enabled": False, "accepted_at": at.isoformat()}
    execution.save_report(folder, closed, at, phase="STOP", record=record, snapshot=snap(ticket))
    assert read(path)["stop_status"] == "ACCEPTED" and "已通过" in path.with_suffix(".md").read_text("utf-8")
    assert not execution.save_report(folder, ticket, at, phase="BOUND")
    assert not (directory / "execution-quality.json").exists()


def test_different_owner_and_receipts_cannot_be_combined(batch):
    folder, ticket, directory, state = batch
    versioned_save(directory / "run.json", {**state, "owner_user_id": "wrong"})
    r = execution.build_report(folder, ticket, AT, phase="FINISH", snapshot=snap(ticket))
    assert "BATCH_MISMATCH" in r["warnings"] and "ledger" not in r and "release_id" not in r


def test_waiting_history_retried_once_then_reused(batch, monkeypatch):
    folder, ticket, _, _ = batch
    calls = []
    monkeypatch.setattr(execution, "_history", lambda *a: calls.append(a) or {
        "status": "WAITING_HISTORY" if len(calls) == 1 else "OBSERVED"})
    first = execution.build_report(folder, ticket, AT, phase="BOUND")
    second = execution.build_report(folder, ticket, AT, phase="VERIFY", previous=first)
    third = execution.build_report(folder, ticket, AT, phase="FINISH", previous=second)
    assert len(calls) == 2 and calls[0][-1] == AT
    assert "HISTORY_UNAVAILABLE" in first["warnings"] and "HISTORY_UNAVAILABLE" not in third["warnings"]
    assert first["ledger"]["status"] == "PROVISIONAL" and first["ledger"]["unchanged"] is None


def test_real_stop_command_time_limit_closes_unaccepted(batch, monkeypatch, capsys):
    folder, ticket, _, _ = batch
    at = AT + timedelta(hours=2)
    monkeypatch.setattr(gate, "GATE_ROOT", folder.parents[1])
    monkeypatch.setattr(gate, "now", lambda: at)
    monkeypatch.setattr("app.services.prediction_trial_v2.storage_check", lambda *a: None)
    monkeypatch.setattr(sys, "argv", ["gate", "--action", "hook", "--fund-code", CODE])
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps({"session_id": THREAD, "hook_event_name": "Stop"})))
    gate.main()
    assert json.loads(capsys.readouterr().out)["continue"] is False
    assert not read(folder / "armed.json")["enabled"]
    assert read(execution.report_path(folder, ticket))["stop_status"] == "PAUSED_WINDOW_EXPIRED"


@pytest.mark.parametrize("code", ["008888", "017437"])
def test_portfolio_coverage_does_not_present_weight_as_count(code):
    result = execution._coverage(code, {"release": {"analysis": {"metrics": {
        "top_ten": {"rows": [{"source_ref": "one"}, {}], "priced_weight_pct": "37"},
        "disclosed_pct": "80", "priced_pct": "58", "contribution_coverage_pct": "44"}}}})
    if code == "008888":
        assert result["checked"] == 1 and result["total"] == 2 and result["priced_pct"] == "37"
    else:
        assert result["priced_pct"] == "58" and result["contribution_pct"] == "44"


@pytest.mark.parametrize("offset,expected", [(None, "PENDING"), (-5, "EARLIER"), (1, "CURRENT"), (125, "PENDING")])
def test_success_does_not_substitute_for_dividend_proof(tmp_path, offset, expected):
    from app.services.fund_daily_quality_readback import _check_market_refresh

    item = {"fund_code": CODE, "status": "SUCCEEDED", "read_back_at": (AT + timedelta(minutes=1)).isoformat(),
            "dividends_verified_at": (AT + timedelta(seconds=offset)).isoformat() if offset is not None else None}
    receipt = {"items": [item], "scope": [CODE], "checked_at": AT.isoformat()}
    versioned_save(tmp_path / "simulation-market-refresh.json", receipt)
    state = {"scheduled_market_refresh": receipt, "checked_at": AT.isoformat()}
    assert _check_market_refresh(tmp_path, state, CODE)["dividend_check"] == expected


def test_skip_closed_and_no_history_or_advice(batch, monkeypatch, capsys):
    folder, ticket, directory, state = batch
    state.update(scope=[], scope_selection=select_single_holding(CODE, []), status="NO_POSITIVE_POSITION")
    versioned_save(directory / "run.json", state)
    ticket["identity"] = identity(state)
    gate._save_ticket(folder / "armed.json", ticket)
    monkeypatch.setattr(gate, "GATE_ROOT", folder.parents[1])
    monkeypatch.setattr(gate, "now", lambda: AT + timedelta(minutes=2))
    monkeypatch.setattr("app.services.prediction_trial_v2.storage_check", lambda *a: None)
    monkeypatch.setattr(sys, "argv", ["gate", "--action", "hook", "--fund-code", CODE])
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps({"session_id": THREAD, "hook_event_name": "Stop"})))
    gate.main()
    assert json.loads(capsys.readouterr().out) == {}
    report = read(execution.report_path(folder, ticket))
    assert report["stop_status"] == "SKIPPED_NO_POSITIVE_POSITION" and report["no_position"]
    assert "factor_history" not in report and "advice_saved" not in report


def test_unbound_arm_does_not_create_business_directory(tmp_path, monkeypatch):
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "empty"))
    root = tmp_path / ".local-runs"
    directory = root / single_run_name(AT, CODE)
    folder = root / "daily-recovery" / "funds" / CODE
    ticket = armed_ticket(directory, {}, THREAD, AT, fund_code=CODE)
    info = execution.save_report(folder, ticket, AT, phase="ARM")
    assert "NOT_BOUND" in info["warnings"] and "SCHEDULER_UNAVAILABLE" in info["warnings"]
    assert not directory.exists()


def test_damaged_ledger_cannot_claim_zero_or_be_merged(batch):
    folder, ticket, directory, state = batch
    file = directory / "supplement-funds" / f"{CODE}.json"
    versioned_save(file, {**read(file), "job_id": "wrong"})
    report = execution.build_report(folder, ticket, AT, phase="VERIFY", snapshot=snap(ticket))
    assert report["ledger"]["status"] == "BATCH_MISMATCH"
    assert "无法统计" in markdown(report)


def test_original_and_authorized_rerun_have_separate_reports(batch):
    folder, ticket, _, _ = batch
    rerun = {**ticket, "independent_rerun": True, "run_dir": ticket["run_dir"] + "-rerun"}
    assert execution.report_path(folder, rerun) != execution.report_path(folder, ticket)


def test_verify_reloads_when_month_dates_arrive_after_binding(batch, monkeypatch):
    folder, ticket, directory, state = batch
    calls = []
    monkeypatch.setattr(execution, "_history", lambda *a: calls.append(a[2]) or {"status": "OBSERVED"})
    first = execution.build_report(folder, ticket, AT, phase="BOUND")
    state["one_day_outcomes"] = {"natural_month_endpoints": {"items": [{"fund_code": CODE, "release_id": "r"}]}}
    versioned_save(directory / "run.json", state)
    second = execution.build_report(folder, ticket, AT, phase="VERIFY", previous=first)
    assert first["endpoint_hash"] != second["endpoint_hash"] and len(calls) == 2
    assert "one_day_outcomes" in calls[-1]
