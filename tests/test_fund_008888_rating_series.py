from datetime import date, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace

import pytest
from app.services import fund_008888_rating_series as series
from app.services.fund_f03_rating import plan_rating

AT = datetime.fromisoformat("2026-12-18T18:00:00+08:00")
DAYS = ["2026-06-30", "2026-07-01", "2026-11-30"]
CONTROL = dict(day=DAYS[1], symbol="008164.OF", cash="0.00300000")
EVENT = dict(ts_code="008164.OF", div_proc="实施", ex_date="20260701", div_cash=0.003)


def _fixture(monkeypatch, *, second=None):
    lines = {DAYS[1]: [EVENT], DAYS[2]: [dict(EVENT, ex_date="20261130")] if second is None else second}
    monkeypatch.setattr(series, "now", lambda: AT)
    monkeypatch.setattr(series, "_days", lambda: DAYS[1:])
    monkeypatch.setattr(series, "_one_day", lambda binding, grant, day, checked: (lines[day], day))
    stamps = {d: dict(count=len(rows), version=d) for d, rows in lines.items()}
    binding = dict(purpose="RATING", fund_code=series.CODE)
    group = dict(binding=binding, control=CONTROL, count=2, dates=series.digest(stamps), checked_at=AT.isoformat())
    return binding, group


def _available(code):
    suffix = "" if code == series.CODE else ":" + code
    key = "dividend" + suffix
    held = dict(dates=DAYS[:1], event_coverage=False, kind="REPORT_CORROBORATION", originals=["report"],
                reason="REPORT_CORROBORATION_RIGHTS_AND_EVENT_REVIEW")
    return key, {"nav" + suffix: DAYS.copy(), "_observations": {key: held}, "_rating_checks": {}}


def _share(monkeypatch, code, *, second=None, change=None):
    binding, group = _fixture(monkeypatch, second=second)
    checked = series._catalogue(binding, None, AT, CONTROL, group)
    key, items = _available(code)
    if change == "NAV_REVIEW":
        items[key.replace("dividend", "nav")] = DAYS[1:]
    if change == "ACCEPTED":
        items[key] = DAYS.copy()
        items["_rating_checks"][key] = dict(status="CHECKED", old="kept")
    session = SimpleNamespace(scalar=lambda stmt: code if change == "REGISTERED_EVENT_REVIEW" else None)
    monkeypatch.setattr(series, "_crosscheck", lambda *args: dict(nav="v", dividend="d", public_curve="c"))
    series._check_share(session, {}, None, AT, DAYS.copy(), checked, items, code)
    return key, items, items["_rating_checks"][key]


@pytest.mark.parametrize("code", series.FUNDS)
def test_research_catalogue_is_non_authorizing_observation(monkeypatch, code):
    key, items, check = _share(monkeypatch, code)
    assert key not in items
    assert check["eligible_days"] == 0 and check["observed_unapproved_days"] == 3
    assert check["report_days"] == 1 and check["directory_days"] == 2
    assert not check["zero_inferred"] and not check["accepted"]
    held = items["_observations"][key]
    assert held["segments"][0]["originals"] == ["report"] and not held["event_coverage"]
    assert held["segments"][1]["first"] == DAYS[1] and held["dates"] == DAYS
    plan = plan_rating(series.CODE, AT.date(), sessions=DAYS, month_end=DAYS[-1],
                       peers=series.history.PEERS, available=items)
    assert key in plan["missing"] and key not in plan["missing_dates"] and not plan["ready"]
    assert plan["maintenance"]["held"][key]["reason"] == check["status"]


@pytest.mark.parametrize("code", series.FUNDS)
def test_no_clobbering_prior_formal_coverage(monkeypatch, code):
    key, items, check = _share(monkeypatch, code, change="ACCEPTED")
    assert items[key] == DAYS and check == dict(status="CHECKED", old="kept")


@pytest.mark.parametrize("change", ["NAV_REVIEW", "REGISTERED_EVENT_REVIEW"])
def test_share_needs_independent_price_and_event_checks(monkeypatch, change):
    key, items, check = _share(monkeypatch, series.CODE, change=change)
    assert check["status"] == change and items["_observations"][key]["dates"] == DAYS[:1]


@pytest.mark.parametrize("second,expected", [
    ([], "EX_DATE_UNVERIFIED"),
    ([dict(ts_code="008888.OF")], "DIVIDEND_EVENT_FOUND"),
    ([dict(ts_code="008888.SZ")], "DIVIDEND_EVENT_FOUND"),
])
def test_missing_or_hit_never_means_no_dividend(monkeypatch, second, expected):
    key, items, check = _share(monkeypatch, series.CODE, second=second)
    assert check["status"] == expected
    assert items["_observations"][key]["dates"] == DAYS[:1] and not check["accepted"]


@pytest.mark.parametrize("change", [
    dict(div_cash=0.002), dict(div_proc="预案"), dict(ts_code="008164.SH"), dict(ex_date="20260702")
])
def test_positive_control_requires_exact_event(change):
    assert series._positive([EVENT], CONTROL)
    assert not series._positive([{**EVENT, **change}], CONTROL)


@pytest.mark.parametrize("change,reason", [
    (dict(count=1), "GROUP_CHANGED"),
    (dict(dates="tampered"), "GROUP_CHANGED"),
    (dict(binding={"purpose": "SIMULATION"}), "GROUP_SCOPE_OR_TIME"),
    (dict(checked_at=(AT + timedelta(seconds=1)).isoformat()), "GROUP_SCOPE_OR_TIME"),
    (dict(control={}), "GROUP_SCOPE_OR_TIME"),
])
def test_group_cannot_be_reassigned_backdated_or_partially_read(monkeypatch, change, reason):
    binding, group = _fixture(monkeypatch)
    with pytest.raises(series.SourceIssue, match=reason):
        series._catalogue(binding, None, AT, CONTROL, {**group, **change})


def test_readback_never_fetches_missing_pages(monkeypatch, tmp_path):
    monkeypatch.setattr(series, "HOME", tmp_path)
    with pytest.raises(series.SourceIssue, match="NOT_COLLECTED"):
        series._one_day({}, None, DAYS[1], AT)
    with pytest.raises(series.SourceIssue, match="MISSING_PAGE"):
        series._no_network()


def test_rates_and_composite_held_separately_from_eligible_dates():
    checks = {f: dict(status="NO_PERMISSION") for f in ("cash_rate", "official_benchmark")}
    pending = dict(dates=DAYS[:2], originals=["old"])
    available = {"_rating_checks": checks, "_observations": {"official_benchmark": pending}}
    inputs = dict(performance=dict(cash_rate_ref="table", cash_rate_directory_ref="directory"))
    series._other_series(available, inputs, DAYS)
    assert "cash_rate" not in available and "official_benchmark" not in available
    assert checks["cash_rate"]["status"] == "NO_PERMISSION"
    assert checks["cash_rate"]["series"]["unobserved_days"] == 3
    assert "AFTER_TAX_BASIS" in checks["cash_rate"]["series"]["needs"]
    official = checks["official_benchmark"]["series"]
    assert official["eligible_days"] == 0 and official["observed_unapproved_days"] == 2
    assert official["unobserved_days"] == 1 and official["first_gap"] == DAYS[-1]


@pytest.mark.parametrize("change,reason", [
    ("note", "ACTION_REVIEW"), ("split", "ACTION_REVIEW"), ("wrong", "NAV_SCOPE_OR_TIME"),
    ("event", "DISTRIBUTION_EVENT_REVIEW"), ("missing", "NAV_COVERAGE"), ("extra", "EXTRA_NAV_REVIEW"),
    ("wrong_date", "NAV_SCOPE_OR_TIME"), ("ok", None)
])
def test_crosscheck_uses_actual_announcements_and_whole_coverage(monkeypatch, change, reason):
    code = series.CODE
    unit = Decimal("1.1250")
    values = {d: unit for d in DAYS}
    notes = dict.fromkeys(DAYS)
    notes[DAYS[-1]] = "分红" if change == "note" else None
    table = {d: SimpleNamespace(nav_date=date.fromisoformat(d), unit_nav=unit, accumulated_nav=unit,
                                adjusted_nav=unit, ts_code=code + ".OF",
                                accumulated_dividend=None) for d in DAYS}
    if change == "wrong":
        table[DAYS[0]].ts_code = "008888.SH"
    if change == "split":
        table[DAYS[1]].adjusted_nav = unit * 2
    if change == "missing":
        table.pop(DAYS[0])
    if change == "extra":
        table["2026-07-02"] = table[DAYS[0]]
    if change == "wrong_date":
        table[DAYS[1]].nav_date = date.fromisoformat(DAYS[0])
    archive = SimpleNamespace(original=lambda key: dict(url=f"https://fund.eastmoney.com/pingzhongdata/{code}.js"))
    monkeypatch.setattr(series.history, "_archive", lambda *args: archive)
    monkeypatch.setattr(series.history, "_visible", lambda *args: True)
    monkeypatch.setattr(series, "curve", lambda *args: (values, values, notes))
    monkeypatch.setattr(series.history, "_read_back", lambda g, c, api, at: (
        ((), int(change == "event")) if api == "fund_div" else table, {"receipt": api}))
    inputs = dict(performance=dict(funds={code: dict(public_curve_ref="curve")}))
    if reason:
        with pytest.raises(series.SourceIssue, match=reason):
            series._crosscheck(code, inputs, None, series.PERIOD_REVIEW_FROM, DAYS)
    else:
        result = series._crosscheck(code, inputs, None, AT, DAYS)
        assert result["curve_days"] == 3 and result["source_rows"] == 0
        assert "adjusted_curve" not in result
        current = series._crosscheck(code, inputs, None, series.PERIOD_REVIEW_FROM, DAYS)
        assert current["adjusted_curve"] == series.digest([[d, str(unit)] for d in DAYS])


@pytest.mark.parametrize("limit", [0, -1, False, 104])
def test_acquisition_is_bounded(limit):
    with pytest.raises(series.SourceIssue, match="LIMIT"):
        series.acquire(limit=limit)


@pytest.mark.parametrize("mode", ["wrong_owner", "wrong_month", "wrong_fund", "after_cutoff", "next_month"])
def test_historical_scope_is_untouched(monkeypatch, mode):
    monkeypatch.setattr(series.history, "owner_id", lambda: "research-owner")
    monkeypatch.setattr(series, "now", lambda: series.history.NEXT_MONTH + timedelta(hours=2))
    at = series.history.NEXT_MONTH if mode == "next_month" else AT
    scope = SimpleNamespace(owner_hash=series.digest("someone" if mode == "wrong_owner" else "research-owner"),
                            cutoff=at.isoformat(), fund_code="002112" if mode == "wrong_fund" else series.CODE)
    calendar = ["2023-11-30", *DAYS]
    monkeypatch.setattr(series.history, "_calendar", lambda: calendar)
    monkeypatch.setattr(series, "_scope", lambda *a: (None, {"owner_hash": scope.owner_hash}))
    monkeypatch.setattr(series, "_seal_path", lambda *a: SimpleNamespace(is_file=lambda: True))
    monkeypatch.setattr(series, "read", lambda p: {"checked_at": (AT + timedelta(minutes=2)).isoformat()})
    result = {}
    series.apply_existing(None, scope, at, DAYS[:1] if mode == "wrong_month" else calendar, result)
    assert result == {}


def test_missing_grant_does_not_promote_archived_observations(monkeypatch):
    monkeypatch.setattr(series, "now", lambda: AT)
    monkeypatch.setattr(series.history, "owner_id", lambda: "research-owner")
    monkeypatch.setattr(series.history, "_calendar", lambda: DAYS)
    monkeypatch.setattr(series.history, "_grant_info", lambda session: None)
    scope = SimpleNamespace(owner_hash=series.digest("research-owner"), cutoff=AT.isoformat(), fund_code=series.CODE)
    key, available = _available(series.CODE)
    series.apply_existing(None, scope, AT, DAYS, available)
    assert available["_rating_checks"]["distribution_directories"]["status"] == "NO_PERMISSION"
    assert key not in available and available["_observations"][key]["dates"] == DAYS[:1]


def _period_case(monkeypatch, code, change=None):
    binding, group = _fixture(monkeypatch)
    catalog = series._catalogue(binding, None, AT, CONTROL, group)
    key, available = _available(code)
    held = available["_observations"][key]
    receipt = dict(report="report", receipt="div", source_version=series.history.MONTHLY)
    checks = available["_rating_checks"]
    checks["fund_history"] = dict(grant="current", empty_dividends={key: receipt})
    if change == "authorized":
        held["reason"] = "REPORT_CORROBORATION_EVENT_REVIEW"
    if change == "report":
        held["originals"] = ["other-period"]
    if change == "share":
        receipt["receipt"] = "other-share"
    if change == "grant":
        checks["fund_history"]["grant"] = "stale-grant"
    if change == "calendar":
        catalog["days"] = DAYS[2:]
    if change == "observed_nav":
        available["_observations"][key.replace("dividend", "nav")] = dict(dates=DAYS[:1])
    proof = dict(nav="nav", adjusted_curve="adjusted", dividend="div", public_curve="public", source_rows=0)
    monkeypatch.setattr(series, "_crosscheck", lambda *args: proof)
    session = SimpleNamespace(scalar=lambda stmt: None)
    series._check_share(session, {}, SimpleNamespace(fingerprint="current"), series.PERIOD_REVIEW_FROM,
                        DAYS, catalog, available, code)
    assert key not in available and checks[key]["eligible_days"] == 0
    assert not checks[key]["accepted"] and not checks[key]["zero_inferred"]
    return checks[key], held


@pytest.mark.parametrize("code", series.FUNDS)
def test_separate_report_and_event_gaps_never_authorize_cash_history(monkeypatch, code):
    check, held = _period_case(monkeypatch, code)
    period = check["period_evidence"]
    assert period["report_through"] == DAYS[0] and not period["report_replay_permitted"]
    assert period["first_unconfirmed"] == DAYS[1] and period["last_unconfirmed"] == DAYS[2]
    assert period["unconfirmed_days"] == 2 and not period["event_coverage"]
    assert held["dates"] == DAYS and held["event_coverage"] is False
    result = check["local_verification"]
    assert result["status"] == "EVENT_PROOF_REQUIRED" and "报告缺评分复用许可" in result["remaining"]
    renewed, _ = _period_case(monkeypatch, code, "authorized")
    assert renewed["period_evidence"]["report_replay_permitted"]
    assert renewed["local_verification"]["version"] != result["version"]
    assert "报告缺评分复用许可" not in renewed["local_verification"]["remaining"]
    assert renewed["local_verification"]["status"] == "EVENT_PROOF_REQUIRED"


@pytest.mark.parametrize("change", ["grant", "share", "report", "calendar", "observed_nav"])
def test_rejects_mixed_period_or_stale_grant(monkeypatch, change):
    check, held = _period_case(monkeypatch, series.CODE, change)
    assert check["status"] == ("NAV_REVIEW" if change == "observed_nav" else "PERIOD_BINDING_REVIEW")
    assert held["dates"] == DAYS[:1] and "local_verification" not in check
