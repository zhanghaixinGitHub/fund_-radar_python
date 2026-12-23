"""F04 仅用临时调度库、合成日志和临时票据验证跨日、跨批和结束边界。"""

import json
import os
import sqlite3
from contextlib import closing
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
from app.services import fund_daily_execution as execution
from app.services.direction_1d_protocol import digest
from app.services.fund_daily_analysis import PERIODS, VERSION
from app.services.fund_daily_commander import identity
from app.services.fund_daily_run_audit import _session_path
from app.services.fund_daily_scope import single_run_name
from app.services.fund_f04_execution import audit_day

from test_fund_daily_execution import AT, CODE, THREAD, database

DAY = AT.date()
END = AT + timedelta(minutes=30)


def put(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(dict(payload=data, hash=digest(data))), encoding="utf8")


def change(path, **values):
    put(path, {**json.loads(path.read_bytes())["payload"], **values})


def minute(n):
    return (AT + timedelta(minutes=n)).isoformat()


@pytest.mark.parametrize("difference,elapsed,valid", [(1, 2750, True), (-1, 2750, False), (1, 500, False),
                                                      (61, 62000, False)])
def test_stop_entry_and_later_check_need_same_validated_wrapper(batch, difference, elapsed, valid):
    from app.services.fund_f04_execution import _stop

    checked = AT + timedelta(minutes=10)
    gate = batch.gate
    change(gate / "last-hook-invocation.json", received_at=(checked - timedelta(seconds=difference)).isoformat())
    change(gate / "last-stop-check.json", status="PAUSED_TIME_LIMIT", accepted=False)
    put(gate / "last-hook-response.json", dict(invocation_id="stop", status="PAUSED_TIME_LIMIT", elapsed_ms=400))
    wrapper = dict(fund_code=CODE, stage="RESPONSE_VALIDATED", invocation_id="stop", elapsed_ms=elapsed,
                   completed_at=(checked + timedelta(milliseconds=250)).isoformat())
    (gate / "last-hook-wrapper.json").write_text(json.dumps(wrapper), encoding="utf-8")
    ticket = dict(batch.ticket, stop_protocol="R05_V1", paused_at=minute(10), pause_status="PAUSED_TIME_LIMIT",
                  enabled=False)
    row = dict(issues=[])
    if valid:
        _stop(row, gate, ticket, END)
        assert row["stop_status"] == "PAUSED_TIME_LIMIT" and row["ended_at"] == minute(10)
        wrapper["invocation_id"] = "different"
        (gate / "last-hook-wrapper.json").write_text(json.dumps(wrapper), encoding="utf-8")
    with pytest.raises(ValueError):
        _stop(row, gate, ticket, END)


@pytest.fixture
def batch(tmp_path, monkeypatch):
    root, home = tmp_path / "runs/gate", tmp_path / "home"
    directory = root.parent / single_run_name(AT, CODE)
    gate = root / "funds" / CODE
    database(home, [(CODE, THREAD, AT, "SUCCEEDED")])
    monkeypatch.setenv("CODEX_HOME", str(home))
    state = dict(owner_user_id="hidden-account", scope=[CODE], supplement_run_id="job", checked_at=minute(2),
                 scope_selection=dict(policy="SINGLE_HOLDING", fund_code=CODE),
                 status="CLOSED", commander_status="SUCCEEDED",
                 window=dict(window_open_at=minute(-30), deadline_at=minute(60)))
    binding = identity(state)
    put(directory / "run.json", state)
    ticket = dict(fund_code=CODE, enabled=False, day=str(DAY), thread_id=THREAD, armed_at=minute(1),
                  run_dir=str(directory), identity=binding, accepted_at=minute(10))
    put(gate / "armed.json", ticket)
    analysis = dict(fund_code=CODE, version=VERSION, cutoff=minute(0), periods={h: {} for h in PERIODS},
                    basis_hash=digest("evidence"), metrics={"gaps": []})
    quality = dict(passed=True, issues=[], fund_code=CODE, information_cutoff=minute(0),
                   rating=dict(kind="完整分", measured_pct="100", interval_pct="0", missing_pct="0",
                               carried_pct="0", default_pct="0", as_of="2026-11-30"),
                   ledger={"proof": True}, refresh={"status": "SUCCEEDED"},
                   release=dict(analysis=analysis, release_id="release", periods=sorted(PERIODS)))
    put(directory / "commander-live-check.json", dict(commander_identity=binding, commander_fingerprint="fp",
                                                       daily_quality=quality, holdings_results_verified=True,
                                                       checked_at=minute(7)))
    put(directory / "commander.json", dict(identity=binding, status="SUCCEEDED",
                                            events=[dict(action="FINISH", at=minute(8))]))
    snapshot = dict(identity=binding, status="SUCCEEDED", live_verified=True, verification_fingerprint="fp",
                    checked_at=minute(8), daily_quality=quality, can_finish=True,
                    funds=[dict(fund_code=CODE, receipt_bound=True, advice_delivered=True, missing_horizons=[])])
    put(directory / "commander-next.json", snapshot)
    business = directory / "fund-business" / CODE / "business-status.json"
    put(business, dict(identity=binding, fund_code=CODE, periods=[
        dict(record_ids=[f"release:{CODE}:{h}"], horizon=h, direction_available=True, review_complete=True)
        for h in PERIODS]))
    put(gate / "last-hook-invocation.json", dict(event_name="Stop", applicable=True, ticket_enabled=True,
                                                 session_id=THREAD, ticket_thread_id=THREAD, expected_thread_id=THREAD,
                                                 turn_id="turn", invocation_id="stop", received_at=minute(10)))
    record = dict(thread_id=THREAD, turn_id="turn", invocation_id="stop", checked_at=minute(10), accepted=True,
                  identity=binding, status="ACCEPTED", daily_quality=quality)
    put(gate / "last-stop-check.json", record)
    execution.save_report(gate, ticket, AT + timedelta(minutes=10), phase="STOP", snapshot=snapshot, record=record)
    report = execution.report_path(gate, ticket)
    releases = {CODE: dict(binding_hash=digest(binding), release_id="release", adopted_at=minute(6))}

    def check(**kwargs):
        params = dict(root=root, home=home, at=END, releases=releases)
        return audit_day(DAY, **(params | kwargs))["items"][CODE]

    return SimpleNamespace(check=check, report=report, gate=gate, directory=directory, binding=binding, state=state,
                           releases=releases, root=root, home=home, ticket=ticket, business=business)


def test_live_chain_rechecks_saved_model_and_records_real_stop(batch):
    before = batch.report.read_bytes()
    row = batch.check()
    assert row["status"] == "CONFIRMED" and not row["issues"]
    assert row["started_at"] == (AT + timedelta(seconds=1)).isoformat()
    assert row["armed_at"] == minute(1) and row["published_at"] == minute(6)
    assert row["verified_at"] == minute(7) and row["finished_at"] == minute(8)
    assert row["ended_at"] == minute(10) and row["stop_delay_seconds"] == 120 and row["business_seconds"] == 420
    assert row["report"] == str(batch.report.with_suffix(".md")) and row["analysis_hash"]
    assert not any(key in str(row) for key in ("hidden-account", THREAD, "PRIVATE-CONVERSATION"))
    assert before == batch.report.read_bytes()


@pytest.mark.parametrize("bad", ["release_id", "binding_hash", "adopted_at"])
def test_foreign_publication_or_bad_time_is_not_a_release(batch, bad):
    batch.releases[CODE][bad] = minute(8) if bad == "adopted_at" else "foreign"
    assert batch.check()["status"] == "UNCONFIRMED"


def test_release_timestamp_never_inferred_from_verification_or_finish(batch):
    row = batch.check(releases={})
    assert row["published_at"] is None and row["status"] == "INCOMPLETE" and row["finished_at"]


def imported(batch, period="T1", **overrides):
    basis = dict(fund_code=CODE, horizon=period, owner_hash=batch.binding["owner_hash"],
                 window=batch.binding["window"], policy_hash="policy", materials_input_hash="input",
                 materials_hash="materials", nav_input_hash="nav")
    folder = batch.directory / "funds" / CODE / period / "v2" / digest(basis)
    put(folder / "analysis-request.json", {**basis, "requested_at": minute(4)})
    proof = dict(status="ADOPTED", releaseId="release", adoptedAt=minute(6), reused=False, policyHash="policy",
                 contentHash="version", version="COMPREHENSIVE_REVIEW_V2", summary=dict(funds=1, records=4))
    put(folder / "v2-import-receipt.json", proof | overrides)
    return folder


def test_original_publication_receipt_proves_adoption_time_and_all_periods(batch):
    folder = imported(batch)
    row = batch.check(releases={})
    assert row["status"] == "CONFIRMED" and row["published_at"] == minute(6)
    assert row["publication_receipt"] == str(folder / "v2-import-receipt.json")
    change(folder / "analysis-request.json", owner_hash="other")
    assert batch.check(releases={})["status"] == "UNCONFIRMED"


@pytest.mark.parametrize("overrides", [dict(status="DRAFT"), dict(policyHash="other"), dict(adoptedAt=minute(1)),
                                       dict(summary=dict(funds=1, records=3)), dict(adoptedAt=minute(7))])
def test_invalid_import_or_disagreement_cannot_be_overruled_by_latest(batch, overrides):
    imported(batch, **overrides)
    assert batch.check()["status"] == "UNCONFIRMED"


def test_mixed_publication_receipts_cannot_be_silently_selected(batch):
    imported(batch)
    imported(batch, "M6_V1", contentHash="different")
    assert batch.check(releases={})["status"] == "UNCONFIRMED"


@pytest.mark.parametrize("file,attr", [("commander.json", "identity"), ("commander-next.json", "identity"),
                                       ("commander-live-check.json", "commander_identity"),
                                       ("commander-live-check.json", "commander_fingerprint"),
                                       ("commander-live-check.json", "daily_quality")])
def test_mismatched_verify_finish_or_owner(batch, file, attr):
    change(batch.directory / file, **{attr: {"bad": "foreign"}})
    assert batch.check()["status"] == "UNCONFIRMED"


@pytest.mark.parametrize("file,attr", [("armed.json", "thread_id"), ("armed.json", "accepted_at"),
                                       ("last-stop-check.json", "identity"), ("last-stop-check.json", "invocation_id"),
                                       ("last-hook-invocation.json", "turn_id"),
                                       ("last-hook-invocation.json", "event_name"),
                                       ("last-hook-invocation.json", "received_at")])
def test_wrong_or_missing_stop_does_not_grant_success(batch, file, attr):
    change(batch.gate / file, **{attr: "other"})
    assert batch.check()["status"] != "CONFIRMED"


@pytest.mark.parametrize("name", ["last-stop-check.json", "last-hook-invocation.json"])
def test_finish_without_a_real_hook_is_still_pending(batch, name):
    put(batch.gate / name, {})
    row = batch.check()
    assert row["status"] != "CONFIRMED" and row["ended_at"] is None and row["finished_at"]


@pytest.mark.parametrize("field", ["key", "binding_hash", "planned_at", "release_id", "stop_status", "phase"])
def test_no_foreign_or_stale_report_can_pass(batch, field):
    change(batch.report, **{field: "other"})
    assert batch.check()["status"] == "UNCONFIRMED"


def test_reviewed_abstention_is_diagnosed_without_granting_a_release(batch):
    periods = json.loads(batch.business.read_bytes())["payload"]["periods"]
    for period in periods:
        period["direction_available"] = False
    change(batch.business, periods=periods)
    row = batch.check()
    assert row["status"] != "CONFIRMED" and row["release_id"] is row["published_at"] is None
    assert row["reviewed_release_id"] == "release" and row["reviewed_published_at"] == minute(6)
    assert row["missing_directions"] == list(PERIODS)
    assert "DAILY_RELEASE_DIRECTION_UNAVAILABLE" in row["issues"]
    assert not {"FOUR_PERIODS_UNVERIFIED", "PUBLICATION"}.intersection(row["issues"])
    periods[0]["record_ids"][0] = "other" + periods[0]["record_ids"][0]
    change(batch.business, periods=periods)
    wrong = batch.check()
    assert "DAILY_RELEASE_MIXED" in wrong["issues"] and "reviewed_release_id" not in wrong


def test_report_alone_cannot_confirm_without_valid_state_or_four_periods(batch):
    change(batch.business, periods=[])
    assert batch.check()["status"] == "UNCONFIRMED"
    (batch.directory / "run.json").write_text("{}", encoding="utf-8")
    row = batch.check()
    assert row["report"] is None and row["status"] == "UNCONFIRMED"


def test_delayed_first_turn_and_old_model_are_separate_from_current_target(batch):
    saved = json.loads(batch.report.read_bytes())["payload"]
    cur = saved["dispatch_audit"]["current"]
    cur["models"][0]["model"] = "old-model"
    put(batch.report, saved)
    row = batch.check()
    assert row["model_check"] == "DIFFERENT" and row["config_matches_target"] and row["status"] == "INCOMPLETE"


def test_first_turn_after_arming_is_rejected(batch):
    saved = json.loads(batch.report.read_bytes())["payload"]
    saved["dispatch_audit"]["current"]["task_started_at"] = minute(3)
    put(batch.report, saved)
    assert batch.check()["status"] == "UNCONFIRMED"


def test_window_deadline_cannot_be_extended_by_late_stop(batch):
    t = minute(65)
    change(batch.directory / "commander.json", events=[dict(action="FINISH", at=t)])
    change(batch.directory / "commander-next.json", checked_at=t)
    change(batch.gate / "last-stop-check.json", checked_at=t)
    change(batch.gate / "last-hook-invocation.json", received_at=t)
    change(batch.gate / "armed.json", accepted_at=t)
    change(batch.report, checked_at=t)
    assert batch.check(at=AT + timedelta(hours=2))["status"] == "UNCONFIRMED"


def test_missing_usage_is_unknown_and_wrong_thread_usage_not_included(batch):
    assert batch.check()["usage"] is None
    path = batch.root / "reports" / str(DAY) / "resource-usage.json"
    t = dict(thread=THREAD, code=CODE, root=THREAD, day=str(DAY), role="scheduled", identified=True, issues=[],
             models=dict(old=dict(input_tokens=120, output_tokens=30, total_tokens=150, cached_input_tokens=100)))
    child = {**t, "role": "child", "thread": "child"}
    other = {**t, "role": "child", "thread": "foreign", "root": "another"}
    usage = dict(day=str(DAY), issues=[], threads={THREAD: t, "child": child, "foreign": other})
    put(path, dict(checked_at=minute(11), usage=usage))
    result = batch.check()["usage"]
    assert result["children"] == 1 and result["total_tokens"] == 300 and result["uncached_input"] == 40
    child["code"] = "017437"
    put(path, dict(checked_at=minute(11), usage=usage))
    row = batch.check()
    assert row["usage"] is None and "USAGE_UNVERIFIED" in row["issues"]


def test_no_positions_skip_requires_matching_stop_and_ignores_business_data(batch):
    state = {**batch.state, "scope": [], "status": "NO_POSITIVE_POSITION"}
    binding = identity(state)
    put(batch.directory / "run.json", state)
    change(batch.gate / "armed.json", identity=binding, skipped_at=minute(10))
    change(batch.gate / "last-stop-check.json", identity=binding, skipped=True, accepted=False,
           status="SKIPPED_NO_POSITIVE_POSITION")
    change(batch.report, binding_hash=digest(binding), stop_status="SKIPPED_NO_POSITIVE_POSITION")
    batch.business.write_bytes(b"not readable")
    row = batch.check()
    assert row["status"] == "SKIPPED_NO_POSITIVE_POSITION" and row["release_id"] is None


def test_no_dispatch_distinguishes_pause_late_previous_day_and_no_database(tmp_path):
    home = tmp_path / "home"
    root = tmp_path / "root"
    database(home)
    with closing(sqlite3.connect(home / "sqlite/codex.db")) as db:
        db.execute("ALTER TABLE automations ADD COLUMN updated_at")
        db.execute("ALTER TABLE automations ADD COLUMN rrule")
        db.execute("UPDATE automations SET rrule='FREQ=DAILY;BYHOUR=7;BYMINUTE=0' WHERE id='017437'")
        db.execute("UPDATE automations SET rrule='FREQ=DAILY;BYHOUR=7;BYMINUTE=0' WHERE id='008888'")
        db.execute("UPDATE automations SET status='PAUSED',updated_at=? WHERE id=?", (int(AT.timestamp() * 1000), CODE))
        db.commit()
    result = audit_day(DAY, root=root, home=home, at=END)["items"]
    assert result[CODE]["status"] == "PAUSED" and result["008888"]["status"] == "LATE_NO_DISPATCH"
    assert result["017437"]["status"] == "NOT_DUE" and result["017437"]["planned_at"][11:16] == "07:00"
    assert result["008888"]["schedule_matches_target"] is False
    assert result["017437"]["schedule_matches_target"] is True
    old = audit_day(DAY - timedelta(days=1), root=root, home=home, at=END)["items"]
    assert {r["status"] for r in old.values()} == {"POSSIBLE_MISSED"}
    assert old["017437"]["planned_at"][11:16] == "00:30"
    assert old["017437"]["schedule_matches_target"] is True
    unknown = audit_day(DAY, root=root, home=tmp_path / "missing", at=END)["items"]
    assert {r["status"] for r in unknown.values()} == {"UNKNOWN"}
    assert not root.exists()


@pytest.mark.parametrize(("rule", "valid"), [
    ("FREQ=WEEKLY;BYDAY=MO,TU,WE,TH,FR;BYHOUR=0;BYMINUTE=30", True),
    ("RRULE:FREQ=WEEKLY;INTERVAL=1;WKST=MO;BYHOUR=0;BYMINUTE=30;BYSECOND=0;BYDAY=FR,MO,TU,WE,TH", True),
    ("FREQ=WEEKLY;BYDAY=MO,TU,WE,TH,FR,SA;BYHOUR=0;BYMINUTE=30", False),
    ("FREQ=WEEKLY;BYDAY=MO,TU,WE,TH,FR;BYHOUR=7;BYMINUTE=30", False),
    ("FREQ=WEEKLY;BYDAY=MO,TU,WE,TH,FR;BYHOUR=0;BYMINUTE=30;INTERVAL=2", False),
    ("FREQ=WEEKLY;BYDAY=MO,TU,WE,TH,FR;BYHOUR=0;BYMINUTE=30;BYHOUR=0", False),
    ("FREQ=DAILY;BYHOUR=0;BYMINUTE=30", False),
])
def test_weekly_frequency_only_applies_to_new_chip_schedule(tmp_path, rule, valid):
    home, root = tmp_path / "home", tmp_path / "gate"
    database(home)
    with closing(sqlite3.connect(home / "sqlite/codex.db")) as db, db:
        db.execute("ALTER TABLE automations ADD COLUMN rrule")
        db.execute("UPDATE automations SET rrule=?", (rule,))
    at = END + timedelta(days=9)
    current = audit_day(at.date(), root=root, at=at, home=home)["items"]
    assert current["008888"]["schedule_matches_target"] is valid
    assert current["008888"]["status"] == "SKIPPED_NON_TRADING_DAY"
    assert current["008888"]["usage"] is None and current["008888"]["model_check"] == "UNKNOWN"
    assert current["002112"]["schedule_matches_target"] == rule.startswith("FREQ=DAILY")
    assert not current["017437"]["schedule_matches_target"]
    old = audit_day(DAY, root=root, at=END, home=home)["items"]["008888"]
    assert old["schedule_matches_target"] == rule.startswith("FREQ=DAILY")
    evening = END + timedelta(days=5, hours=18)
    changeover = audit_day(evening.date(), root=root, at=evening, home=home)["items"]["008888"]
    assert changeover["schedule_matches_target"] == (valid or rule.startswith("FREQ=DAILY"))
    assert changeover["status"] == "LATE_NO_DISPATCH" and "calendar_status" not in changeover


@pytest.mark.parametrize(("cause", "block"), [
    ("unknown", "VERIFIED"), ("calendar", "INVALID"), ("thread", "INVALID"),
    ("trace", "RECEIPT_ONLY"), ("ticket", "BUSINESS_PRESENT"), ("output", "BUSINESS_PRESENT"),
    ("configured", "VERIFIED"), ("token", "MODEL_ACTIVITY"), ("count", "MODEL_ACTIVITY"),
    ("noop_ledger", "VERIFIED"), ("before_turn", "VERIFIED"), ("bad_ledger", "RECEIPT_ONLY"),
    ("pending", "RECEIPT_ONLY"), ("request_error", "TURN_ERROR"), ("submitted", "RECEIPT_ONLY"),
    ("aborted", "TURN_ERROR"), ("reply_at_end", "MODEL_ACTIVITY"), ("late_counter", "MODEL_ACTIVITY"),
    ("reply", "MODEL_ACTIVITY"), ("missing", None), ("duplicate", None),
])
def test_calendar_receipt_never_hides_business_or_model_calls(tmp_path, monkeypatch, cause, block):
    from app.services import fund_008888_schedule as schedule
    from app.services.trading_calendar import load_prediction_calendar

    home, root, code = tmp_path / "home", tmp_path / "runs/gate", "008888"
    due = AT + timedelta(days=9)
    day = str(due.date())
    sent = due - timedelta(minutes=2)
    runs = [(code, THREAD, sent, "COMPLETED")]
    if cause == "duplicate":
        runs.append((code, "other-thread", sent, "COMPLETED"))
    log = database(home, runs)
    status = "CALENDAR_UNAVAILABLE" if cause == "unknown" else "NON_TRADING_DAY"
    version = load_prediction_calendar(due.date()).content_hash
    if cause == "unknown":
        monkeypatch.setattr(schedule, "day_status", lambda day: "CALENDAR_UNAVAILABLE")
        version = None
    gate = root / "funds" / code
    if cause != "missing":
        put(gate / "calendar" / f"{day}.json", dict(
            fund_code=code, day=day, status=status, decision="BLOCK", session_hash=digest(THREAD if cause != "thread"
                                                                                        else "other-thread"),
            checked_at=(sent + timedelta(seconds=1 if cause == "before_turn" else 3)).isoformat(),
            calendar_hash="bad" if cause == "calendar" else version))
    if cause == "ticket":
        put(gate / "armed.json", dict(fund_code=code, day=day, thread_id=THREAD, armed_at=due.isoformat()))
    if cause == "output":
        (root.parent / single_run_name(due, code)).mkdir(parents=True)
    if cause == "count":
        put(root / "reports" / day / "resource-usage.json", dict(
            usage=dict(day=day, threads={THREAD: dict(root=THREAD, models={"example": {"total_tokens": 123}})})))
    # 来自隔离计数器的启动顺序。拦截成功和请求失败均有配置上下文，只有后者提交了用户消息。
    lines = [("session_meta", dict(id=THREAD)), ("event_msg", dict(type="task_started", turn_id="one")),
             ("response_item", dict(type="message", role="developer")),
             ("response_item", dict(type="message", role="user")), ("world_state", {}),
             ("turn_context", dict(turn_id="one", model="counter")),
             ("event_msg", dict(type="thread_settings_applied", thread_id=THREAD))]
    if cause in {"submitted", "request_error"}:
        lines.extend([("response_item", dict(type="message", role="user")),
                      ("event_msg", dict(type="item_completed", turn_id="one", item={"type": "UserMessage"}))])
    if cause == "token":
        lines.append(("event_msg", dict(type="token_count", info={"total_token_usage": {"total_tokens": 123}})))
    if cause == "reply":
        lines.append(("response_item", dict(type="message", role="assistant")))
    if cause == "aborted":
        lines.append(("event_msg", dict(type="turn_aborted", turn_id="one")))
    elif cause != "trace":
        ended = dict(type="task_complete", turn_id="one",
                     last_agent_message="text" if cause == "reply_at_end" else None)
        if cause == "request_error":
            ended["error"] = {"message": "", "codex_error_info": "other"}
        lines.append(("event_msg", ended))
    if cause == "late_counter":
        lines.append(("event_msg", dict(type="token_count", info={"total_token_usage": {"total_tokens": 123}})))
    log.write_text("".join(json.dumps(dict(type=k, timestamp=(sent + timedelta(seconds=2*i)).isoformat(),
                                             payload=v)) + "\n" for i, (k, v) in enumerate(lines)), encoding="utf8")
    if cause in {"noop_ledger", "bad_ledger", "pending"}:
        from app.services.fund_daily_usage import scan_trace

        cursor, _ = scan_trace(log, THREAD, due.date(), None, 65536)
        assert cursor["model"] == "counter" and not cursor["models"] and cursor["issues"] == ["NO_MEASURED_USAGE"]
        if cause == "bad_ledger":
            cursor["issues"].append("INVALID_COUNTER")
        if cause == "pending":
            cursor["pending"] = 1
        put(root / "reports" / day / "resource-usage.json", dict(
            usage=dict(day=day, threads={THREAD: dict(cursor, root=THREAD)})))
    result = audit_day(due.date(), at=due + timedelta(hours=1), root=root, home=home, inspect_models=True)
    row = result["items"][code]
    assert row["dispatch_count"] == len(runs) and row.get("calendar_block") == block
    assert row["usage"] is None and row["status"] not in {"CONFIRMED", "LEGACY_ACCEPTED"}
    if block == "VERIFIED":
        assert row["actual_models"] == [] and row["model_check"] == "UNKNOWN" and "executions" not in row
        assert row["status"] == ("CALENDAR_UNAVAILABLE" if cause == "unknown" else "SKIPPED_NON_TRADING_DAY")
        assert "ARM_UNCONFIRMED" not in row["issues"]
        assert not any(w.endswith("/008888/ARM_UNCONFIRMED") for w in result["warnings"])
    else:
        assert "CALENDAR_BLOCK_UNCONFIRMED" in row["issues"]
        assert row["status"] not in {"SKIPPED_NON_TRADING_DAY", "CALENDAR_UNAVAILABLE"}


def test_late_start_after_restart_preserves_planned_time(tmp_path):
    home, root = tmp_path / "home", tmp_path / "runs/gate"
    log = database(home, [(CODE, THREAD, AT + timedelta(minutes=20), "IN_PROGRESS")])
    lines = [json.loads(line) for line in log.read_text("utf-8").splitlines()]
    for line in lines:
        line["timestamp"] = minute(21)
    log.write_text("".join(json.dumps(line) + "\n" for line in lines), encoding="utf-8")
    state = dict(owner_user_id="account", scope=[CODE], supplement_run_id="job", checked_at=minute(23),
                 scope_selection=dict(policy="SINGLE_HOLDING", fund_code=CODE), status="OPEN",
                 window=dict(window_open_at=minute(-30), deadline_at=minute(50)))
    directory = root.parent / single_run_name(AT, CODE)
    put(directory / "run.json", state)
    put(root / "funds" / CODE / "armed.json", dict(fund_code=CODE, enabled=True, day=str(DAY), thread_id=THREAD,
                                                   armed_at=minute(22), run_dir=str(directory),
                                                   identity=identity(state)))
    r = audit_day(DAY, root=root, home=home, at=END, inspect_models=True)["items"][CODE]
    assert r["start_delay_seconds"] == 1260 and r["planned_at"] == minute(0) and "START_DELAY" in r["issues"]
    assert r["deadline_at"] == minute(50) and r["ended_at"] is None and r["status"] == "INCOMPLETE"


@pytest.mark.parametrize("outside", [True, False])
def test_session_must_resolve_inside_the_registered_folder(tmp_path, outside):
    p = database(tmp_path, outside=outside)
    paths = [str(p)]
    if os.name == "nt":
        paths.append("\\\\?\\" + str(p))
    for path in paths:
        assert _session_path(tmp_path, path, THREAD) == (None if outside else p.resolve())
        assert _session_path(tmp_path, path, "other-thread") is None
    assert _session_path(tmp_path, Path(p.name), THREAD) is None


def test_bad_account_prevents_reading_other_records(batch):
    change(batch.directory / "run.json", owner_user_id="other")
    row = batch.check()
    assert row["status"] == "UNCONFIRMED" and row["issues"] == ["BINDING"] and row["usage"] is None
