"""只写隔离的模拟批次，检查按日、月、版本和到期复查。"""

from copy import deepcopy
from datetime import datetime, timedelta
from hashlib import sha256

import pytest
from app.services import fund_daily_commander as commander
from app.services import fund_daily_profiles as profiles
from app.services import fund_daily_refresh as refresh
from app.services import fund_exposure_common
from app.services.fund_daily_quality import check_ledger
from app.services.fund_daily_scope import single_run_name
from app.services.fund_materials_store import versioned_save
from app.services.prediction_daily_guidance import scheduled_information_cutoff
from tests.test_daily_fund_cutoff_schedule import AT, _state

CODE = "002112"
TODAY = datetime.fromisoformat("2026-12-18T00:30:00+08:00")
URL = "https://example.org/fund/002112/announcement"


@pytest.mark.parametrize(("field", "expected"), [
    ("NAV", "DAILY"), ("FX", "DAILY"), ("CLOSE:NDX.US", "DAILY"), ("discovery_flows", "DAILY"),
    ("NOTICES", "DAILY_CHANGES"), ("discovery_research", "DAILY_CHANGES"),
    ("discovery_discussion", "DAILY_CHANGES"), ("discovery_policy", "DAILY_CHANGES"),
    ("rating_cost", "ON_CHANGE"), ("rating_management", "ON_CHANGE"),
    ("MATERIALS", "DISCLOSURE"), ("TARGET:159995", "DISCLOSURE"), ("VALUATION_CALENDAR", "CONTRACT"),
    ("analysis_earnings", "FILING"), ("analysis_operations", "FILING"), ("analysis_peers", "MONTHLY"),
    ("rating_risk", "MONTHLY"), ("advice_funding", "LIVE"), ("outcome_nav", "DUE"),
    ("换股及终止上市证券的流动性证据", "FOLLOW_UP"), ("aux_us_intraday", "OPTIONAL"),
])
def test_cadence(field, expected):
    assert refresh.cadence(field, {}, {})[0] == expected


def test_retired_still_trades_before_effective_day():
    profile = {"retired_market_references": {"X.SH": {"effective_date": "2026-12-20"}}}
    assert refresh.cadence("CLOSE:X.SH", profile, {"base_nav_date": "2026-12-19"})[0] == "DAILY"
    assert refresh.cadence("CLOSE:X.SH", profile, {"base_nav_date": "2026-12-20"})[0] == "FOLLOW_UP"


@pytest.mark.parametrize("code", [CODE, "008888", "017437"])
def test_first_day_has_plan_but_no_status_or_reuse(tmp_path, monkeypatch, code):
    state = _state(code)
    monkeypatch.setattr(profiles, "now", lambda: AT)
    monkeypatch.setattr("app.services.fund_daily_checklist_dates.calendar", lambda: ([], "mock"))
    records = {code: profiles.holding_checklist_profile(profiles.profiles()[code])}
    records[code].setdefault("name", code)
    directory = tmp_path / "run"
    directory.mkdir()
    rows = profiles.save_pending(directory, state, records=records, inventory=True)
    assert all("refresh_plan" in row and "status" not in row for row in rows)
    assert not any("candidate" in row["refresh_plan"] for row in rows)
    assert next(t for t in rows if t["field"] == "rating_return")["refresh_plan"]["action"] == "FULL_REVIEW"
    profiles.save_pending(directory, state, records=records)
    text = (tmp_path / "fund-supplements" / f"{code}.md").read_text(encoding="utf-8")
    assert "复查频率" in text and "每天核实际交易日" in text
    state["window"]["window_open_at"] = "2026-12-16T00:00:00+08:00"
    assert not any("refresh_plan" in row for row in profiles.save_pending(directory, state, records=records))


def _batch(at):
    state = _state(CODE)
    state["window"].update(window_open_at=at.replace(minute=0).isoformat(), base_nav_date=at.date().isoformat())
    state.update(checked_at=(at + timedelta(minutes=4)).isoformat(), supplement_run_id=f"job-{at.day}")
    return state


def _previous(tmp_path, monkeypatch, *, today=TODAY, field="MATERIALS", modify=None):
    monkeypatch.setattr(refresh, "PROJECT", tmp_path)
    monkeypatch.setattr(fund_exposure_common, "PROJECT", tmp_path)
    yesterday = today - timedelta(days=1)
    old_dir = tmp_path / single_run_name(yesterday, CODE)
    current_dir = tmp_path / "current"
    current_dir.mkdir()
    old, state = _batch(yesterday), _batch(today)
    source = tmp_path / "report.txt"
    source.write_bytes(b"verified original v1")
    task = {"fund_code": CODE, "field": field, "required_date": "2026-11-30"}
    if field == "MATERIALS":
        task.update(information_cutoff=yesterday.isoformat(), required_date=yesterday.date().isoformat())
    refresh.plan_tasks(old_dir, old, CODE, {}, [task])
    row = {"field": field, "fund_code": CODE, "status": "NEW_VERIFIED", "required_date": task["required_date"],
           "observations": {"report": "original"}, "attempted_at": old["checked_at"], "summary": "核原件",
           "attempted_source": "原始报告", "next_source": "管理人披露", "evidence_ref": str(source),
           "evidence_sha256": sha256(source.read_bytes()).hexdigest(),
           "public_sources": [{"published_at": "2026-12-01T06:00:00+08:00", "url": URL}]}
    if modify:
        modify(old, row, source)
    versioned_save(old_dir / "run.json", old)
    header = {"job_id": old["supplement_run_id"], "window": old["window"]}
    versioned_save(old_dir / "supplement-catalog.json", {**header, "tasks": [task]})
    versioned_save(old_dir / "supplement-funds" / f"{CODE}.json", {
        **header, "fund_code": CODE, "day": yesterday.date().isoformat(), "items": [row],
    })
    if field == "MATERIALS":
        task.update(information_cutoff=today.isoformat(), required_date=today.date().isoformat())
    refresh.plan_tasks(current_dir, state, CODE, {}, [task])
    row.update(required_date=task["required_date"], attempted_at=state["checked_at"], status="REUSED_VERIFIED")
    return current_dir, state, task, row


@pytest.mark.parametrize("modify", [
    lambda s, r, p: s.update(owner_user_id="other"),
    lambda s, r, p: s.update(scope=["008888"]),
    lambda s, r, p: r.update(status="REVIEW_REQUIRED"),
    lambda s, r, p: r.update(public_sources=[]),
    lambda s, r, p: r["observations"].update(valid_until="2026-12-17"),
    lambda s, r, p: r["public_sources"][0].update(published_at=TODAY.isoformat()),
    lambda s, r, p: r.update(attempted_at=TODAY.isoformat()),
    lambda s, r, p: p.write_bytes(b"changed"),
    lambda s, r, p: r.update(evidence_ref=str(p.with_name("missing.txt"))),
    lambda s, r, p: r.update(evidence_sha256="0" * 64),
])
def test_wrong_stale_or_missing_evidence_does_not_become_a_candidate(tmp_path, monkeypatch, modify):
    _, _, task, _ = _previous(tmp_path, monkeypatch, modify=modify)
    assert task["refresh_plan"]["action"] == "FULL_REVIEW"
    assert "candidate" not in task["refresh_plan"]


def test_monthly_comparison_and_revision(tmp_path, monkeypatch):
    directory, state, task, _ = _previous(tmp_path, monkeypatch, field="rating_return")
    assert task["refresh_plan"]["action"] == "CHECK_CHANGES"
    task["material_change"] = True
    refresh.plan_tasks(directory, state, CODE, {}, [task])
    assert "candidate" not in task["refresh_plan"]
    task.pop("material_change")
    refresh.plan_tasks(directory, state, CODE, {"benchmark": "revision"}, [task])
    assert "candidate" not in task["refresh_plan"]
    refresh.plan_tasks(directory, state, CODE, {}, [task])
    assert task["refresh_plan"]["action"] == "CHECK_CHANGES"
    task["required_date"] = "2026-12-31"
    refresh.plan_tasks(directory, state, CODE, {}, [task])
    assert "candidate" not in task["refresh_plan"]


def test_month_changed_even_if_old_rating_date_is_retained(tmp_path, monkeypatch):
    _, _, task, _ = _previous(tmp_path, monkeypatch, today=TODAY.replace(year=2027, month=1, day=1),
                              field="analysis_peers")
    assert task["refresh_plan"]["action"] == "FULL_REVIEW"


def test_daily_peer_observation_still_checks_for_monthly_group_changes(tmp_path, monkeypatch):
    directory, state, task, _ = _previous(tmp_path, monkeypatch, field="analysis_peers")
    task["required_date"] = TODAY.date().isoformat()
    refresh.plan_tasks(directory, state, CODE, {}, [task])
    assert task["refresh_plan"]["action"] == "CHECK_CHANGES"


def test_wrapping_yesterdays_raw_file_does_not_create_new_evidence(tmp_path, monkeypatch):
    directory, _, task, row = _previous(tmp_path, monkeypatch)
    row["public_sources"][0]["raw_sha256"] = row["evidence_sha256"]
    row.update(evidence_sha256="1" * 64, status="NEW_VERIFIED")
    with pytest.raises(ValueError, match="REFRESH_CHECK_REQUIRED"):
        refresh.validate_reuse(directory, task, row, TODAY)
    row["observations"]["refresh_check"] = _check(directory)
    with pytest.raises(ValueError, match="REFRESH_CHECK_INVALID"):
        refresh.validate_reuse(directory, task, row, TODAY)
    row["status"] = "REUSED_VERIFIED"
    refresh.validate_reuse(directory, task, row, TODAY)


def _check(directory):
    proof = directory / "worker-evidence" / CODE / "observations" / "revision.json"
    proof.parent.mkdir(parents=True)
    proof.write_bytes(b'{"versions":["v1"]}')
    return {"status": "UNCHANGED", "check_ref": str(proof), "check_sha256": sha256(proof.read_bytes()).hexdigest(),
            "url": URL, "through": TODAY.isoformat(), "checked_at": (TODAY + timedelta(minutes=2)).isoformat()}


@pytest.mark.parametrize("update", [
    {"status": "CHANGED"}, {"url": "file:///raw"}, {"check_ref": "../report.txt"},
    {"checked_at": "2026-12-18T00:21:00+08:00"}, {"checked_at": "2026-12-18T00:48:00+08:00"},
    {"through": "2026-12-18T00:31:00+08:00"}, {"through": "2026-12-18T00:30:00"}, {"check_sha256": "0" * 64},
])
def test_must_check_current_version_at_the_original_cutoff(tmp_path, monkeypatch, update):
    directory, state, task, row = _previous(tmp_path, monkeypatch)
    assert task["refresh_plan"]["action"] == "CHECK_CHANGES"
    row["observations"]["refresh_check"] = {**_check(directory), **update}
    with pytest.raises(ValueError, match="REFRESH_CHECK_INVALID"):
        refresh.validate_reuse(directory, task, row, scheduled_information_cutoff(state["window"], CODE))


def test_merge_and_readback_check_unchanged_evidence_and_raw_response(tmp_path, monkeypatch):
    from app.services import fund_daily_budget
    from app.services.fund_daily_handoff import template_order
    from tests.test_fund_daily_commander import audit

    directory, state, task, row = _previous(tmp_path, monkeypatch)
    # 样例借用了前一日的窗口。为当天建立隔离的有效票据、派工和待办，走实际交回检查。
    state["window"]["deadline_at"] = (TODAY + timedelta(days=1)).replace(minute=0).isoformat()
    monkeypatch.setattr(fund_daily_budget, "GATE_ROOT", tmp_path / "gate")
    monkeypatch.setenv("CODEX_THREAD_ID", "test-owner")
    monkeypatch.setattr(fund_exposure_common, "now", lambda: datetime.fromisoformat(state["checked_at"]))
    header = {"job_id": state["supplement_run_id"], "window": state["window"]}
    tasks, rows = [task], [row]
    for field in ("advice_conditions", "advice_ledger", "prediction_exposure"):
        tasks.append({"fund_code": CODE, "field": field, "required_date": task["required_date"]})
        rows.append({**deepcopy(row), "field": field, "status": "REVIEW_REQUIRED"})
    versioned_save(directory / "supplement-catalog.json", {**header, "tasks": tasks})
    versioned_save(directory / "source-rechecks.json", {"job_id": header["job_id"], "items": []})
    receipt = {"identity": commander.identity(state), "fund_code": CODE, "reviewed_by": "test", "items": rows}
    binding = receipt["identity"]
    ticket = dict(run_dir=str(directory), fund_code=CODE, enabled=True, day=binding["day"],
                  armed_at=TODAY.isoformat(), thread_id="test-owner", identity=binding)
    versioned_save(fund_daily_budget.GATE_ROOT / "funds" / CODE / "armed.json", ticket)
    ledger = directory / "supplement-funds" / f"{CODE}.json"
    versioned_save(ledger, dict(header, day=binding["day"], fund_code=CODE,
                                items=[dict(t, status="NOT_ATTEMPTED") for t in tasks]))
    commander.Commander(directory, state, TODAY, audit=audit(state)).change("dispatch", code=CODE, worker="test-worker")
    receipt.update(template_order(directory, binding, CODE))
    row.update(refresh_plan={}, status="NEW_VERIFIED")
    with pytest.raises(ValueError, match="REFRESH_CHECK_REQUIRED"):
        commander.merge_worker_receipt(directory, state, receipt, project=tmp_path)
    check = row["observations"]["refresh_check"] = _check(directory)
    row["status"] = "REUSED_VERIFIED"
    assert commander.merge_worker_receipt(directory, state, receipt, project=tmp_path)["item_count"] == len(rows)
    assert check_ledger(directory, state, CODE, TODAY, {})["items"] == len(rows)
    assert "refresh_plan" not in fund_exposure_common.read(ledger)["items"][0]
    (directory / check["check_ref"]).write_bytes(b"changed")
    with pytest.raises(ValueError, match="REFRESH_CHECK_INVALID"):
        check_ledger(directory, state, CODE, TODAY, {})
