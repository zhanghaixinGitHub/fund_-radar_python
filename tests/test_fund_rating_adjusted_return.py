"""收益排名与分红、披露、持仓、权限独立验证。"""

from datetime import date, timedelta
from decimal import Decimal
from types import SimpleNamespace

import pytest
from app.services import fund_rating_adjusted_return as returns
from app.services import fund_rating_disclosure as disclosure
from app.services import fund_ready_account_rating as reader
from app.services.direction_1d_protocol import digest
from app.services.fund_daily_supplements import DailySupplements
from app.services.fund_evidence_index import Scope
from app.services.fund_f03_nav_source import SourceIssue
from app.services.fund_f03_rating import plan_rating, rating_gaps

AT = returns.SINCE + timedelta(minutes=1)
CODE = returns.history.CODE
AS_OF = returns.history.AS_OF
SCOPE = Scope(digest("test"), CODE, "test", AT.isoformat())


def sample():
    days = returns.history._calendar()
    peers = list(returns.history.PEERS)
    cohort = dict(status="CHECKED", grant=digest("grant"), members=list(returns.GROUP))
    summary = dict(status="CHECKED", method=returns.METHOD, calendar=digest(days), revision=returns.REVISION,
                   days=len(days), as_of=days[-1], grant=cohort["grant"], cohort=digest(cohort),
                   scope=digest(SCOPE.keys()),
                   receipts={c: {} for c in returns.GROUP}, event_coverage=False, zero_inferred=False, published=False)
    checks = dict(peer_eligibility=cohort, adjusted_return=summary, cash_rate=dict(status="NO_PERMISSION"),
                  purchase_fee=dict(status="NO_PERMISSION"))
    av = dict(_rating_checks=checks, peer_eligibility=True, _disclosure=disclosure.VERSION, nav=days,
              **{"nav:" + c: days for c in peers})
    return dict(sessions=days, peers=peers, available=av, month_end=days[-1])


def point(day="2026-11-30"):
    return SimpleNamespace(nav_date=date.fromisoformat(day), ts_code="008888.OF", unit_nav=Decimal("1.2"),
                           accumulated_nav=Decimal("1.2"), adjusted_nav=Decimal("1.2"),
                           accumulated_dividend=None, ann_date=date.fromisoformat(day))


@pytest.mark.parametrize("key,value", [
    ("unit_nav", Decimal("1.1")), ("adjusted_nav", None), ("accumulated_dividend", Decimal("0.15")),
    ("adjusted_nav", Decimal("NaN")), ("ts_code", "008887.OF"), ("ann_date", AT.date()),
    ("nav_date", date(2026, 11, 29)), ("accumulated_nav", None),
])
def test_wrong_basis_date_or_missing_adjustment_fails(key, value):
    row = point()
    assert returns._series(CODE, [AS_OF], {AS_OF: row}, AT) == {AS_OF: Decimal("1.2")}
    setattr(row, key, value)
    with pytest.raises(SourceIssue):
        returns._series(CODE, [AS_OF], {AS_OF: row}, AT)


def test_exact_calendar_and_drawdown():
    days = returns.history._calendar()
    tables = {c: dict.fromkeys(days, Decimal("1")) for c in returns.GROUP}
    tables[CODE][days[-2]] = Decimal("0.6")
    score = returns._calculate(tables, days)
    assert Decimal(score["score"]) == 50 and score["ranks"] == ["2/3", "2/3"]
    assert Decimal(score["windows"]["one_year"]["max_drawdown_pct"]) == 40
    with pytest.raises(SourceIssue):
        returns._series(CODE, days, {AS_OF: point()}, AT)
    with pytest.raises(SourceIssue):
        returns._calculate({CODE: tables[CODE]}, days)


def plan(options):
    return plan_rating(CODE, AT.date(), **options)


def test_return_route_is_independent_of_event_ledger_and_full_rating():
    item = plan(sample())
    assert not item["ready"]
    assert item["maintenance"]["return_basis"] == "REPLAY_ADJUSTED_NAV"
    assert set(item["maintenance"]["independent_checks"]) == {"dividend", "dividend:012630", "dividend:012970"}
    assert "dividend" in item["dependencies"]["rating_execution"]
    assert "dividend" in item["dependencies"]["rating_risk"]
    assert not rating_gaps({"plan": item}, "rating_return", AS_OF)["missing"]
    assert "cash_rate" in rating_gaps({"plan": item}, "rating_risk", AS_OF)["restricted"]
    assert item["maintenance"]["worklist"]["cash_rate"]["input"] == "DAILY_ACCRUAL"
    assert not item["maintenance"]["worklist"]["dividend"]["retry_daily"]


@pytest.mark.parametrize("defect", ["old", "withdrawn", "stale", "cohort", "calendar", "pending", "no_adjustment"])
def test_no_replacement_on_incomplete_or_prior_context(defect):
    options = sample()
    av = options["available"]
    proof = av["_rating_checks"]["adjusted_return"]
    if defect == "old":
        av.pop("_disclosure")
    elif defect == "withdrawn":
        proof["grant"] = digest("revoked")
    elif defect == "cohort":
        options["peers"] = ["012630"]
    elif defect == "stale":
        proof["calendar"] = digest("other")
    elif defect == "calendar":
        options["sessions"] = options["sessions"][:-1]
    elif defect == "pending":
        av["_observations"] = {"nav": {"dates": [AS_OF]}}
    else:
        proof["status"] = "REVIEW_REQUIRED"
    item = plan(options)
    assert "return_basis" not in item["maintenance"]
    assert "dividend" in item["dependencies"]["rating_return"]


def supplement(monkeypatch, options, field, replay):
    runner = DailySupplements.__new__(DailySupplements)
    runner.window = {"base_nav_date": AS_OF}
    runner.preparation = SimpleNamespace(scope=SCOPE)
    runner.discovery_state = {"f03_rating": {CODE: options}}
    runner._indexed_quote = lambda k: False
    monkeypatch.setattr(returns, "replay", replay)
    task = dict(field=field, fund_code=CODE, required_date=AS_OF)
    prepared = dict(required_date=AS_OF, plan=plan(options))
    return runner.acquire(task, {}, {}, {}, {}, dict(rating_inputs={CODE: prepared}))


def test_supplement_does_not_trust_verification_flags(monkeypatch):
    def revoked(*_):
        raise SourceIssue("NO_PERMISSION")

    options = sample()
    assert supplement(monkeypatch, options, "rating_return", revoked)["status"] == "REVIEW_REQUIRED"
    cost = supplement(monkeypatch, options, "rating_cost", lambda *_: pytest.fail())
    assert cost["status"] == "ACCESS_REQUIRED" and cost["observations"]["restricted"] == ["purchase_fee"]
    proof = options["available"]["_rating_checks"]["adjusted_return"]
    row = supplement(monkeypatch, options, "rating_return", lambda scope, opts, expected: expected)
    assert row["status"] == "REUSED_VERIFIED" and row["observations"] == proof


def test_other_batch_cannot_reuse_same_month_return():
    options = sample()
    proof = options["available"]["_rating_checks"]["adjusted_return"]
    with pytest.raises(SourceIssue, match="INPUT_CHANGED"):
        returns.replay(Scope(SCOPE.owner_hash, CODE, "other", AT.isoformat()), options, proof)


def test_foreign_sync_watermark_cannot_prove_dividends(monkeypatch):
    monkeypatch.setattr(reader, "_usable", lambda *_: ({}, None))
    snapshot = SimpleNamespace(symbol="017437.OF", grants={reader.TS: SimpleNamespace(
        verified=AT - timedelta(days=10), apis=["fund_div"])}, navs=[])
    monkeypatch.setattr(reader, "replace", lambda s, **_: s)
    mark = SimpleNamespace(status="SUCCEEDED", dividends_verified_at=AT - timedelta(days=1))
    _, available = reader._coverage(snapshot, mark, AT, date.fromisoformat(AS_OF), [date.fromisoformat(AS_OF)])
    assert "dividend" not in available


@pytest.mark.parametrize("created,eligible", [(-10, False), (-5, True), (-2, True)])
def test_registered_grant_does_not_retroactively_cover_old_observations(monkeypatch, created, eligible):
    from app.services.fund_f03_nav import Snapshot

    grant = SimpleNamespace(verified=AT - timedelta(days=5), apis=["fund_nav"], retention=365)
    row = point()
    row.content_hash = digest("original")
    row.created_at = row.updated_at = AT + timedelta(days=created)
    row.source_published_at = None
    snap = Snapshot("008888.OF", {reader.TS: grant}, {}, [(row, reader.TS)], (), row.nav_date)
    monkeypatch.setattr(reader, "now", lambda: AT)
    monkeypatch.setattr(reader, "_usable", lambda s: ({r.nav_date: k for r, k in s.navs}, set()))
    _, av = reader._coverage(snap, None, AT, row.nav_date, [row.nav_date])
    assert (av["nav"] == [AS_OF]) == eligible
    if not eligible:
        assert av["_observations"]["nav"]["reason"] == "HISTORICAL_GRANT_PENDING"
        assert av["_observations"]["nav"]["dates"] == [AS_OF]


def test_no_permission_or_existing_dividend_check_never_creates_download(monkeypatch, tmp_path):
    from app.services import fund_stage4_rating as stage
    from app.services import fund_stage4_rating_pages as pages

    options = sample()
    checks = options["available"]["_rating_checks"]
    checks["dividend:012630"] = dict(status="NO_PERMISSION")
    checks["dividend:012970"] = dict(status="EX_DATE_CHECKED_NOTICE_AND_RIGHTS_REQUIRED")
    monkeypatch.setattr(pages, "collect", lambda *a: pytest.fail("unexpected collection"))
    item = stage.maintain(SCOPE, options=options, directory=tmp_path, budget=lambda: None, clock=lambda: AT)
    assert not item["rating_published"] and item["status"] == "REVIEW_REQUIRED"
    assert item["worklist"]["dividend:012630"]["trigger"] == "AUTHORIZATION_OR_SOURCE_CHANGE"
    assert not item["worklist"]["dividend:012970"]["retry_daily"]


@pytest.mark.parametrize("field,expected", [
    ("dividend:012630", "EVENT_OR_PERIOD_CONFIRMATION"), ("purchase_fee", "EFFECTIVE_VERSION"),
    ("holdings", "REPORT_OR_CORRECTION"), ("cash_rate", "RATE_OR_CALCULATION_RULE_CHANGE"),
    ("nav:001728", "SHARE_DISCLOSURE_CALENDAR"), ("peer_benchmarks", "PROVIDER_SERIES_OR_RULE_CHANGE"),
])
def test_disclosure_cadence_is_not_metric_sampling(field, expected):
    assert disclosure.cadence(field)[0] == expected


def test_rated_status_does_not_label_estimated_rating_complete():
    from app.services.fund_market_workflow import rating_message

    result = {"rated": 1, "newRule": {"items": [{"status": "SCORED", "ratingCoverage": {"kind": "估算分"}}]}}
    message = rating_message(result, [])
    assert "估算分 1 只" in message and "完整分 0 只" in message and "资料待补充" not in message


def test_seen_unlicensed_dates_do_not_generate_daily_retries():
    work = disclosure.worklist({"checks": {}, "held": {"nav": {"reason": "HISTORICAL_GRANT_PENDING"}}},
                               ["nav"], {})
    assert not work["nav"]["retry_daily"] and work["nav"]["trigger"] == "AUTHORIZATION_OR_SOURCE_CHANGE"
