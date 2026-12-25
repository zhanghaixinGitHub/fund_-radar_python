"""008888 本机建议取证不调用生成接口，不用试算代签正式结果。"""

import json
from contextlib import nullcontext
from copy import deepcopy
from datetime import datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace

import pytest
from app.services import fund_008888_auto_account as auto
from app.services import fund_008888_local_rating as monthly
from app.services import fund_daily_quality_readback as quality
from app.services.direction_1d_protocol import digest
from app.services.fund_daily_analysis import PERIODS
from app.services.fund_daily_commander import identity
from app.services.fund_daily_scope import select_single_holding
from app.services.fund_exposure_common import save
from app.services.fund_f03_preparation import scope_of
from app.services.prediction_window_v2 import window

CODE = "008888"
NOW = datetime.fromisoformat("2026-12-22T00:35:00+08:00")
OWNER = "private-owner"
DAY = "2026-12-22"


def _task(key):
    due = key == "outcome_nav"
    return dict(fund_code=CODE, field=key, required_date=None if due else DAY,
                refresh_plan=dict(action="DUE" if due else "LIVE"))


def _run(path, state, fields=auto.FIELDS, guard=lambda: None):
    results = auto.collect(path, state, [_task(k) for k in fields], guard=guard)
    return {k[1]: v for k, v in results.items()}


@pytest.fixture
def setup(tmp_path, monkeypatch):
    state = dict(owner_user_id=OWNER, scope=[CODE], scope_hash=digest([CODE]), checked_at=NOW.isoformat(),
                 scope_selection=select_single_holding(CODE, [CODE]), supplement_run_id="job", window=window(NOW))
    save(tmp_path / "run.json", state, share_materials=False)
    snap = dict(fundCode=CODE, shares="100", availableShares="70", unitNav="1.75", navDate=[2026, 12, 21],
                cost="187.65", marketValue="175", holdingGain="-12.65")
    funding = dict(status="ACTIVE", confirmed_at=(NOW - timedelta(days=2)).isoformat(),
                   payload=dict(requiredAmount="0", reviewIntervalDays=30, affordableLossAmount="889.00"))
    raw = dict(snapshot=snap, updated_at=NOW, preference="BALANCED", funding=funding, issue=None, rule=None,
               orders=[dict(side="SELL", shares="10", status="PENDING", fund_code=CODE)],
               plans=[dict(status="ACTIVE", fund_code=CODE, amount="533.33")], fees=[
                   dict(fee_type=kind, min_days=low, max_days=high, rate=rate) for kind, low, high, rate in
                   [("PURCHASE", 0, None, "0"), ("REDEEM", 0, 6, "0.015"), ("REDEEM", 7, None, "0")]])
    portfolio = {CODE: dict(snapshot=snap, updated_at=NOW, issue=None)}
    for code in ("123456", "654321"):
        portfolio[code] = dict(snapshot=dict(snap, fundCode=code), updated_at=NOW, issue=None)
    proof = dict(status="REUSED_VERIFIED",
                 observations=dict(confirmed_at=funding["confirmed_at"], funding_version=digest(funding["payload"]),
                                   review_due="2027-01-19"))
    watch = [dict(security="600000.SH", combined_pct="20")]
    own = dict(basis="DISCLOSED_ONLY", reports={k: dict(endDate="2026-09-30", id=digest(k)) for k in
                                               (CODE, auto.TARGET)}, target_fund_pct=90, watch=watch, weight_missing=[])
    books = {CODE: own}
    for code, period in [("123456", "2026-09-30"), ("654321", "2026-06-30")]:
        books[code] = dict(reports={code: dict(endDate=period)}, watch=deepcopy(watch), weight_missing=[])
    frozen = dict(own, share="C", target=auto.TARGET, fund_code=CODE)
    save(tmp_path / "fund-profiles.json", {CODE: dict(market_portfolio=frozen)}, share_materials=False)
    monkeypatch.setattr(auto, "now", lambda: NOW)
    monkeypatch.setattr(auto, "_owner", lambda scope: OWNER)
    monkeypatch.setattr(auto, "_load", lambda *a, **kw: (raw, portfolio, None))
    monkeypatch.setattr(auto, "_nav", lambda *a: "accepted-version")
    monkeypatch.setattr(auto, "funding_evidence", lambda *a: proof)
    monkeypatch.setattr(auto, "exposure", lambda code, at: books[code])
    monkeypatch.setattr(monthly, "fees", lambda *a: dict(sources=dict(version="published"),
                                                        brief=dict(as_of="2026-11-30")))
    return tmp_path, state, raw, portfolio, proof, books


@pytest.mark.parametrize("issue", [
    "分红核验日期早于最新净值，等待后台更新后结算。", "分红资料尚未核验，暂不确认交易和收益。",
])
def test_dividend_hold_does_not_verify_position_or_disclose_raw_issue(setup, issue):
    path, state, raw, portfolio, *_ = setup
    raw["issue"] = portfolio[CODE]["issue"] = issue
    row = _run(path, state, {"advice_ledger"})["advice_ledger"]
    assert row["status"] == "REVIEW_REQUIRED"
    assert row["observations"]["position_issue"] == "POSITION_DIVIDEND_PENDING"
    assert not row["observations"]["checks"]["position_checked"]
    assert not row["observations"]["execution_approved"]
    assert issue not in json.dumps(row, ensure_ascii=False)
    raw["issue"] = portfolio[CODE]["issue"] = "unrelated-private-error"
    row = _run(path, state, {"advice_ledger"})["advice_ledger"]
    assert "position_issue" not in row["observations"] and "unrelated-private-error" not in str(row)
    assert row["status"] == "REVIEW_REQUIRED"


def test_only_verified_items_no_private_data_or_query_clock(setup, monkeypatch):
    path, state, *_ = setup
    first = _run(path, state)
    assert set(first) == auto.FIELDS - auto.DEFERRED
    assert {key for key in first if first[key]["status"] == "NEW_VERIFIED"} == {"advice_ledger", "advice_funding"}
    assert all(first["advice_ledger"]["observations"]["checks"].values())
    assert first["advice_ledger"]["observations"]["unavailable_lots"]
    assert first["advice_conditions"]["observations"]["execution_approved"] is False
    overlap = first["advice_overlap"]["observations"]
    assert (overlap["missing"], overlap["comparable"], overlap["known_matches"]) == (1, 1, 1)
    assert not overlap["complete_industry_coverage"]
    data = json.dumps(first)
    assert all(secret not in data for secret in (OWNER, "187.65", "533.33", "889.00", NOW.isoformat(), "BALANCED"))
    monkeypatch.setattr(auto, "now", lambda: NOW + timedelta(minutes=1))
    assert _run(path, state) == first
    assert _run(path, state, {"advice_ledger"}) == {"advice_ledger": first["advice_ledger"]}


@pytest.mark.parametrize("problem", ["gain", "weight", "nav", "available", "plan", "order", "date"])
def test_ledger_fails_closed(setup, monkeypatch, problem):
    path, state, raw, portfolio, *_ = setup
    if problem == "gain":
        raw["snapshot"]["holdingGain"] = "0"
    if problem == "weight":
        portfolio["123456"]["snapshot"]["marketValue"] = None
    if problem == "nav":
        monkeypatch.setattr(auto, "_nav", lambda *a: None)
    if problem == "available":
        raw["snapshot"]["availableShares"] = "1"
    if problem == "plan":
        raw["plans"][0]["status"] = "PAUSED"
    if problem == "order":
        raw["orders"][0]["status"] = "CANCELLED"
    if problem == "date":
        raw["snapshot"]["navDate"] = "2026-12-23"
    assert _run(path, state, {"advice_ledger"})["advice_ledger"]["status"] == "REVIEW_REQUIRED"


def test_funding_cannot_replace_personal_confirmation_or_cash_checks(setup):
    path, state, raw, _, proof, _ = setup
    proof["status"] = "ACCESS_REQUIRED"
    assert _run(path, state)["advice_funding"]["status"] == "ACCESS_REQUIRED"
    proof["status"] = "REUSED_VERIFIED"
    raw["funding"]["payload"]["requiredAmount"] = "10"
    assert _run(path, state)["advice_funding"]["status"] == "REVIEW_REQUIRED"
    proof["observations"]["funding_version"] = digest(raw["funding"]["payload"])
    cash = _run(path, state)["advice_funding"]
    assert cash["status"] == "REVIEW_REQUIRED" and cash["observations"]["cash_coverage_required"]
    raw["funding"]["status"] = "CANCELLED"
    assert not _run(path, state)["advice_funding"]["observations"]["active_confirmation"]


def test_order_and_report_change_invalidate_proof(setup):
    path, state, raw, _, _, books = setup
    original = _run(path, state)
    raw["orders"][0]["shares"] = "11"
    changed = _run(path, state)
    assert all(changed[k] != original[k] for k in original)
    books[CODE]["reports"][CODE]["id"] = "revision"
    row = _run(path, state)["advice_overlap"]["observations"]
    assert row["two_layers_match"] is False and row["known_matches"] is None
    assert row["disclosure_version"] != changed["advice_overlap"]["observations"]["disclosure_version"]


def test_nav_grant_and_original_must_remain_current(monkeypatch):
    day = NOW.date() - timedelta(days=1)
    row = SimpleNamespace(nav_date=day, ann_date=day, content_hash="original", unit_nav=Decimal("1.25"),
                          source_published_at=None, updated_at=NOW, created_at=NOW)
    grant = SimpleNamespace(verified=NOW, fingerprint="grant")
    snapshot = SimpleNamespace(symbol=CODE + ".OF", last=day, grants={"source": grant}, navs=[(row, "source")])
    monkeypatch.setattr(auto, "_session", nullcontext)
    monkeypatch.setattr(auto, "_snapshot", lambda *a: snapshot)
    monkeypatch.setattr(auto, "_usable", lambda s: ({day: "source"}, set()))
    position = dict(navDate=str(day), unitNav="1.25")
    first = auto._nav(position, NOW)
    assert first and auto._nav(position, NOW + timedelta(minutes=1)) == first
    grant.fingerprint = "changed"
    changed = auto._nav(position, NOW)
    assert changed and first != changed
    row.content_hash = "revised"
    assert auto._nav(position, NOW) != changed
    grant.verified = NOW + timedelta(minutes=5)
    assert auto._nav(position, NOW) is None
    grant.verified = NOW
    snapshot.last = NOW.date()
    assert auto._nav(position, NOW) is None
    snapshot.last = day
    monkeypatch.setattr(auto, "_usable", lambda s: ({}, {day}))
    assert auto._nav(position, NOW) is None


def test_binding_task_and_budget(setup, monkeypatch):
    path, state, *_ = setup
    monkeypatch.setattr(auto, "_load", lambda *a, **kw: pytest.fail("unexpected account read"))
    assert auto.collect(path, state, [dict(fund_code="002112", field="advice_ledger")], guard=lambda: None) == {}
    with pytest.raises(ValueError, match="BINDING"):
        _run(path, dict(state, supplement_run_id="another"))
    with pytest.raises(ValueError, match="TASK"):
        auto.collect(path, state, [dict(_task("advice_ledger"), required_date="2026-12-21")], guard=lambda: None)
    with pytest.raises(ValueError, match="TASK"):
        auto.collect(path, state, [_task("advice_ledger")] * 2, guard=lambda: None)
    with pytest.raises(RuntimeError, match="STOP"):
        _run(path, state, guard=lambda: (_ for _ in ()).throw(RuntimeError("STOP")))
    monkeypatch.setattr(auto, "_owner", lambda *a: "someone-else")
    with pytest.raises(ValueError, match="BINDING"):
        _run(path, state)


def test_does_not_sign_deferred_or_out_of_scope_outcomes(setup):
    path, state, *_ = setup
    assert not _run(path, state, auto.DEFERRED)
    one = dict(status="DEFERRED_OWNER_WIDE", scope=[CODE])
    save(path / "one-day-outcomes.json", one, share_materials=False)
    state["one_day_outcomes"] = one
    assert _run(path, state, auto.DEFERRED)["outcome_nav"]["status"] == "REVIEW_REQUIRED"
    counts = dict(checked=1, completed=1, pending=0, failed=0, remaining=0, total=1)
    items = [dict(fundCode=CODE, forecastId="real-id", status="SUCCEEDED")]
    one = dict(scope=[CODE], owner_user_id=OWNER, dueBefore=DAY, status="SUCCEEDED", summary=counts,
               checked_at=NOW.isoformat(), readback=counts, items=items)
    previous = dict(scope=[CODE], status="SUCCEEDED", summary=dict(counts, dueBefore=DAY))
    state.update(one_day_outcomes=one, prediction_outcomes=previous)
    save(path / "one-day-outcomes.json", one, share_materials=False, replace=True)
    save(path / "prediction-outcomes.json", previous, share_materials=False)
    assert _run(path, state, auto.DEFERRED)["outcome_nav"]["status"] == "REVIEW_REQUIRED"
    page = path / "one-day-outcome-batches" / f"{DAY}-000.json"
    save(page, dict(counts, dueBefore=DAY, items=items, nextCursor=None), share_materials=False)
    assert _run(path, state, auto.DEFERRED)["outcome_nav"]["status"] == "NEW_VERIFIED"
    state["one_day_outcomes"] = dict(one, owner_user_id="someone-else")
    assert not _run(path, state, auto.DEFERRED)


def test_predictions_wait_for_same_published_version_and_real_dates(setup, monkeypatch):
    path, state, raw, portfolio, *_ = setup
    cutoff = scope_of(state).cutoff
    periods = [dict(horizon=k, review_complete=True, direction_available=True, record_ids=[f"release:{CODE}:{k}"])
               for k in PERIODS]
    item = dict(checklist_current_predictions=True)
    business = dict(identity=identity(state), fund_code=CODE, periods=periods,
                    advice=dict(items=[item], f03_execution=dict(version="v")))
    file = path / "fund-business" / CODE / "business-status.json"
    save(file, business, share_materials=False)
    view = dict(fundCode=CODE, adoptedAt=cutoff, releaseId="release", periods=[
        dict(horizonId=k, kind="DATED_ANALYSIS", endDate="2026-12-28") for k in PERIODS])
    report = dict(generatedAt=NOW.isoformat(), predictionSnapshot=deepcopy(view), periodAssessments=view["periods"])
    monkeypatch.setattr(auto, "_load", lambda *a, **kw: (raw, portfolio, report))
    fields = {"advice_predictions"}
    assert not _run(path, state, fields)
    monkeypatch.setattr(auto, "_report_matches", lambda *a: True)
    monkeypatch.setattr(quality, "_check_release", lambda *a: True)
    monkeypatch.setattr(quality, "_read_release", lambda *a: (dict(published_view=view), [], datetime.fromisoformat(
        cutoff)))
    assert _run(path, state, fields)["advice_predictions"]["status"] == "NEW_VERIFIED"
    view["periods"][-1].update(kind="ESTIMATED_OUTLOOK", endDate=None)
    assert not _run(path, state, fields)
    report["predictionSnapshot"] = deepcopy(view)
    assert _run(path, state, fields)["advice_predictions"]["status"] == "REVIEW_REQUIRED"
    periods[-1]["record_ids"] = [f"another:{CODE}:M6_V1"]
    save(file, business, share_materials=False, replace=True)
    assert not _run(path, state, fields)


@pytest.mark.parametrize("change", [None, "wrong_hash", "wrong_job", "no_missing", "stale", "report_id"])
def test_pending_account_can_only_record_real_linked_readbacks(setup, monkeypatch, change):
    from app.commands.verify_holding_advice import VERSION
    from app.services import fund_daily_quality, fund_rating

    path, state, raw, portfolio, *_ = setup
    scope = scope_of(state)
    periods = [dict(horizon=k, review_complete=True, direction_available=True, record_ids=[f"release:{CODE}:{k}"])
               for k in PERIODS]
    item = dict(checklist_current_predictions=True, checklist_verified=["advice_rating"], fund_code=CODE,
                report_id="same", decision="HOLD", advice_state="QUALIFIED", inputs_current=True, read_back=True)
    execution = dict(status="PENDING", code=CODE, binding="wrong" if change == "wrong_job" else digest(scope.keys()),
                     missing=[] if change == "no_missing" else ["POSITION_REVIEW"])
    execution["receipt_hash"] = "wrong" if change == "wrong_hash" else digest(execution)
    rating = dict(fundCode=CODE, status="SCORED", ratingRef="version")
    business = dict(identity=identity(state), fund_code=CODE, periods=periods,
                    ratings=dict(scope=[CODE], readback=[rating], checklist_month_covered=[CODE]),
                    advice=dict(items=[item], f03_execution=execution))
    save(path / "fund-business" / CODE / "business-status.json", business, share_materials=False)
    view = dict(fundCode=CODE, adoptedAt=scope.cutoff, releaseId="release", periods=[
        dict(horizonId=k, kind="DATED_ANALYSIS", endDate="2026-12-28") for k in PERIODS])
    report = dict(reportId="other" if change == "report_id" else "same", strategyVersion=VERSION,
                  decision="HOLD", adviceState="QUALIFIED", fundCode=CODE, generatedAt=NOW.isoformat(),
                  validUntil=(NOW if change == "stale" else NOW + timedelta(days=1)).isoformat(),
                  predictionSnapshot=view, periodAssessments=view["periods"], ratingSnapshot=rating,
                  diagnosisSnapshot=dict(fundCode=CODE, items=[{}] * 7))
    monkeypatch.setattr(auto, "_load", lambda *a, **kw: (raw, portfolio, report))
    monkeypatch.setattr(fund_daily_quality, "rating_breakdown", lambda *a, **kw: dict(kind="估算评分"))
    monkeypatch.setattr(fund_rating, "read", lambda *a, **kw: rating)
    monkeypatch.setattr(quality, "_check_release", lambda *a: True)
    monkeypatch.setattr(quality, "_read_release", lambda *a: (
        dict(published_view=view), [], datetime.fromisoformat(scope.cutoff)))
    fields = {"advice_rating", "advice_predictions"}
    checked = _run(path, state, fields)
    if change:
        assert checked == {}
    else:
        assert set(checked) == fields
        assert all(r["status"] == "REVIEW_REQUIRED" and r["observations"]["pending"] == ["ACCOUNT_EXECUTION"]
                   and r["observations"]["execution_approved"] is False for r in checked.values())
