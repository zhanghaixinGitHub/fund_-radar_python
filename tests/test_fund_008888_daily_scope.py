from copy import deepcopy
from datetime import datetime, timedelta

import pytest
from app.services import fund_008888_daily_scope as scope
from app.services import fund_daily_profiles as profiles
from app.services import fund_daily_supplements as worker
from app.services.direction_1d_protocol import digest
from app.services.fund_exposure_common import read
from app.services.fund_materials_store import versioned_save
from app.services.prediction_window_v2 import window

CODE, TARGET = scope.CODE, scope.TARGET
AT = datetime(2026, 12, 20, 0, 36, tzinfo=scope.ZONE)
ROW = {"fund_code": CODE, "fund_name": "华夏国证半导体芯片ETF联接-C", "fund_type": "STOCK"}
WATCH = scope.quotes.SYMBOLS[1:]
PRIOR = [f"600{i:03}.SH" for i in range(65)]
REQUIRED = {*scope.INDICES, *scope.quotes.SYMBOLS}


@pytest.fixture
def batch(tmp_path, monkeypatch):
    d = tmp_path / "run"
    d.mkdir()
    reports = {k: dict(id=digest(k), endDate="2026-09-30", publishedDate="2026-10-27",
                       sourceUrl=f"https://issuer.invalid/{k}") for k in (CODE, TARGET)}
    roster = dict(as_of="2026-09-30", symbols=list(scope.quotes.SYMBOLS),
                  reports={k: dict(version=r["id"], received_at="2026-10-28T12:00:00+08:00",
                                   published_on=r["publishedDate"]) for k, r in reports.items()})
    portfolio = dict(basis="DISCLOSED_ONLY", weight_missing=[], target_fund_pct=92.3, reports=reports,
                     watch=[dict(security=k, direct_pct=0.1, etf_pct=4) for k in WATCH])
    monkeypatch.setattr(scope.quotes, "_roster", lambda at: deepcopy(roster))
    monkeypatch.setattr(scope, "exposure", lambda code, at: deepcopy(portfolio))
    monkeypatch.setattr(profiles, "now", lambda: AT)
    monkeypatch.setattr(worker, "now", lambda: AT)
    monkeypatch.setattr(profiles, "plan_tasks", lambda *args: None)
    win = window(AT)
    configured = profiles.save_profiles(d, [ROW], window=win)
    old = dict(endDate="2026-06-30", publishedDate="2026-08-31", sourceUrl="https://issuer.invalid/old")
    monkeypatch.setattr(scope, "HISTORICAL", digest([old, sorted([*WATCH, *PRIOR])]))
    entries = {k: dict(source_ref=k, report=dict(reports[k], holdings=[
        dict(stockCode=s, weightPct=0.1 if k == CODE else 4) for s in WATCH])) for k in reports}
    direct = dict(entries[CODE], periods_not_merged=True, latest_partial_weights_only=True,
                  undisclosed_positions_unknown=True, previous_full_report=deepcopy(old))
    material = dict(fund_code=CODE, exposure_chain=[CODE, TARGET], report=old,
                    source_manifest=dict(latest_partial_report=direct,
                                         target_partial_reports={TARGET: entries[TARGET]}),
                    documents=[dict(id=k, codes=[k], kind="REPORT", raw_sha256=r["id"],
                                    available_at="2026-10-28T12:00:00+08:00",
                                    published_date=r["publishedDate"]) for k, r in reports.items()],
                    companies=[dict(code=s) for s in [*WATCH, *PRIOR]], market={})
    path = d / "materials.json"
    versioned_save(path, material)
    item = dict(fund_code=CODE, latest_report=deepcopy(direct["report"]), materials_path=str(path),
                materials_checklist_day=AT.date().isoformat())
    state = dict(scope=[CODE], checked_at=AT.isoformat(), funds={CODE: item}, window=win, batch={"job_id": "scope"})
    return d, state, configured, material, roster


def closes(tasks):
    return [row["field"][6:] for row in tasks if row["field"].startswith("CLOSE:")]


def test_initial_inventory_worker_and_checklist_share_scope(batch):
    d, state, configured, material, _ = batch
    profile = configured[CODE]
    original = deepcopy(material)
    assert scope.assess(profile, state["window"], material, state["funds"][CODE]) == (set(PRIOR), False)
    assert material == original
    assert set(profile["market_references"]) == REQUIRED
    profiles.reset_fund_checklists(d, configured, state["window"], AT.date().isoformat())
    path = d.parent / "fund-supplements" / f"{CODE}.md"
    for inventory in (False, True):
        tasks = profiles.save_pending(d, state, records=configured, inventory=inventory)
        assert len(closes(tasks)) == 14 and set(closes(tasks)) == REQUIRED
        assert "analysis_breadth" in {r["field"] for r in tasks}
    text = path.read_text(encoding="utf-8")
    assert "历史观察" in text and "指数涨跌广度" in text and all(s in text for s in WATCH)
    assert not any(s in text for s in PRIOR)
    assert read(d / "materials.json") == original


def test_direct_generation_and_explicit_reference_are_preserved(batch):
    d, state, configured, material, _ = batch
    profile = configured[CODE]
    profile["market_references"][PRIOR[0]] = scope.quotes.URL
    material["market"][PRIOR[1]] = {}
    versioned_save(d / "materials.json", material)
    tasks = profiles.save_pending(d, state, records=configured, inventory=True)
    assert set(closes(tasks)) == REQUIRED | set(PRIOR[:2])
    fallback = {CODE: {k: v for k, v in profile.items() if k not in {"market_portfolio", "market_cutoff"}}}
    assert set(closes(profiles.save_pending(d, state, records=fallback, inventory=True))) == set(closes(tasks))
    assert worker.DailySupplements(d, state, fallback).profiles[CODE] == profile


def test_bulk_recovery_keeps_all_when_original_profile_missing_or_new_target(batch):
    d, state, _, material, _ = batch
    direct = state["funds"][CODE]["latest_report"]
    etf = material["source_manifest"]["target_partial_reports"][TARGET]["report"]
    row = dict(report=etf, report_id=etf["id"], target_fund_code=TARGET,
               owner_fund_code=CODE, status="ORIGINAL_REUSED")
    historical, audit = scope.recovery(d, state["window"], material, direct, [row])
    assert historical == set(PRIOR) and not audit["disclosure_scope_review"]
    assert audit["historical_observation_only"] == sorted(PRIOR)
    for path, evidence in ((d.parent, row), (d, dict(row, report_id=digest("revision"))),
                           (d, dict(row, status="PARTIAL"))):
        historical, audit = scope.recovery(path, state["window"], material, direct, [evidence])
        assert historical == set() and audit["disclosure_scope_review"]


@pytest.mark.parametrize("reason", [
    "wrong_class", "wrong_fund", "target", "source", "late", "cutoff", "missing", "extra", "same_period_revision",
    "url", "weight", "target_changed", "latest", "version", "fallback_source", "historical_source", "merged",
])
def test_unbound_or_revised_disclosure_cannot_suppress_old_symbols(batch, reason):
    _, state, configured, material, roster = batch
    profile, item = configured[CODE], state["funds"][CODE]
    direct = material["source_manifest"]["latest_partial_report"]
    etf = material["source_manifest"]["target_partial_reports"][TARGET]["report"]
    if reason == "wrong_class":
        profile["name"] = profile["name"][:-1] + "A"
    elif reason == "wrong_fund":
        item["fund_code"] = "002112"
    elif reason == "target":
        profile["target_funds"] = ["159801"]
    elif reason == "source":
        material["documents"][1]["raw_sha256"] = digest("different")
    elif reason == "late":
        material["documents"][0]["available_at"] = AT.isoformat()
    elif reason == "cutoff":
        profile["market_cutoff"] = AT.isoformat()
    elif reason == "missing":
        direct["report"]["holdings"].pop()
    elif reason == "extra":
        material["companies"].append(dict(code="600999.SH"))
    elif reason == "same_period_revision":
        etf["id"] = digest("revision")
    elif reason == "url":
        etf["sourceUrl"] += "/other"
    elif reason == "weight":
        etf["holdings"][0]["weightPct"] += 1
    elif reason == "target_changed":
        item["target_reports"] = [dict(owner_fund_code=CODE, target_fund_code=TARGET,
                                       report=dict(etf, endDate="2026-12-31"))]
    elif reason == "latest":
        item["latest_report"]["endDate"] = "2026-12-31"
    elif reason == "version":
        roster["reports"][TARGET]["received_at"] = AT.isoformat()
    elif reason == "fallback_source":
        profile["market_references"][WATCH[0]] += "/wrong"
    elif reason == "historical_source":
        material["report"]["sourceUrl"] += "/wrong"
    else:
        direct["periods_not_merged"] = False
    assert scope.assess(profile, state["window"], material, item) == (set(), True)


def test_conflict_reopens_both_reports_and_overrides_previous_success(batch, monkeypatch):
    d, state, configured, material, _ = batch
    state["funds"][CODE]["latest_report"]["id"] = digest("new")
    tasks = profiles.save_pending(d, state, records=configured, inventory=True)
    assert set(closes(tasks)) == REQUIRED | set(PRIOR)
    checks = [r for r in tasks if r.get("disclosure_scope_review")]
    assert {r["field"] for r in checks} == {"MATERIALS", "TARGET:159995"}
    monkeypatch.setattr(worker, "save_pending", lambda *args, **kwargs: checks)
    monkeypatch.setattr(worker.DailySupplements, "check_storage", lambda self: None)
    monkeypatch.setattr(worker.DailySupplements, "material_for_check", lambda *args: (None, material))
    monkeypatch.setattr(worker.DailySupplements, "previous_proof",
                        lambda *args: worker.verified("旧版本", "昨日已核", {}))
    result = worker.DailySupplements(d, state, configured).process(state)
    assert result["counts"] == {"REVIEW_REQUIRED": 2}
    assert scope.REVIEW in (d.parent / "fund-supplements" / f"{CODE}.md").read_text(encoding="utf-8")
    assert all(r["observations"]["gap_effect"] == "BLOCK"
               for r in read(d / "supplement-funds" / f"{CODE}.json")["items"])


def test_new_version_found_while_processing_cannot_be_marked_verified(batch, monkeypatch):
    d, state, configured, material, _ = batch
    requests = [dict(fund_code=CODE, field=key, required_date=state["window"]["base_nav_date"])
                for key in ("MATERIALS", "TARGET:159995")]
    monkeypatch.setattr(worker, "save_pending", lambda *args, **kwargs: requests)
    monkeypatch.setattr(worker.DailySupplements, "check_storage", lambda self: None)
    monkeypatch.setattr(worker.DailySupplements, "material_for_check", lambda *args: (None, material))
    monkeypatch.setattr(worker.DailySupplements, "acquire",
                        lambda *args: worker.verified("同日新报告", "原件已核", {"report_id": digest("new")}))
    result = worker.DailySupplements(d, state, configured).process(state)
    assert result["counts"] == {"REVIEW_REQUIRED": 2}
    row = read(d / "supplement-funds" / f"{CODE}.json")["items"][0]
    assert row["observations"]["observed_report"] == digest("new")
    assert row["observations"]["frozen_report"] == digest(CODE)


def test_earlier_windows_and_other_funds_unchanged_and_same_batch_frozen(batch):
    d, state, configured, material, roster = batch
    old = window(AT - timedelta(days=1))
    assert not scope.active(CODE, old) and not scope.active("002112", state["window"])
    roster["reports"][CODE]["version"] = digest("new")
    resumed = profiles.save_profiles(d, [ROW], window=state["window"])
    assert resumed == configured and scope.assess(resumed[CODE], state["window"], material, {}) == (set(), True)
    old_profiles = profiles.save_profiles(d, [ROW], window=old)
    assert "market_portfolio" not in old_profiles[CODE]
    tasks = profiles.save_pending(d, dict(state, window=old), records=old_profiles, inventory=True)
    assert set(PRIOR) <= set(closes(tasks))
