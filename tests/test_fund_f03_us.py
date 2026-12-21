"""T14 隔离回放。不读业务数据，也不写原件或业务库。"""

import json
from datetime import datetime, timedelta

import pytest
from app.services.fund_daily_market_clock import NEW_YORK
from app.services.fund_daily_quality import CROSS_MARKET_FIELDS, HORIZONS
from app.services.fund_f03_us import analyze, sample_input, self_check
from app.services.fund_f03_us_market import Review, sessions

AT = datetime.fromisoformat("2026-12-17T07:00:00+08:00")


def run(data):
    return analyze(data, cutoff=AT)


def quote(data, code="AAA.US", day="2026-12-16"):
    return next(row for row in data["closes"] if row["symbol"] == code and row["trade_date"] == day)


def test_verified_sample_separates_price_fx_contract_and_advice():
    result = self_check()
    assert result == run(sample_input()) and result["ready"] and result["gaps"] == []
    metrics = result["metrics"]
    assert metrics["session_close"] == "2026-12-16T16:00:00-05:00"
    assert metrics["previous_session_close"] == "2026-12-15T16:00:00-05:00"
    assert metrics["report_age_days"] == 78 and metrics["technology_pct"] == "10"
    assert metrics["top_three_pct"] == metrics["contribution_coverage_pct"] == "15"
    assert metrics["uncovered_pct"] == "85" and metrics["price_contribution_pp"] == "0.5"
    assert metrics["macro"]["hedged_pct"] is None and metrics["nav"]["dividends"] == {}
    assert metrics["benchmark"]["ndx_cny_pct"] == "3.02"
    assert metrics["benchmark"]["index_contribution_pp"] == "2.718"
    assert metrics["benchmark"]["deposit_contribution_pp"] == "0.0001"
    assert metrics["benchmark"]["benchmark_pct"] == "2.7181"
    assert set(metrics["periods"]) == HORIZONS
    for row in metrics["periods"].values():
        assert row["market_clock"] == metrics["ndx"]["current"]["source_ref"]
        assert row["fx_hedge"] == metrics["official_fx"]["source_ref"]
        assert set(row["cross_market"]) == set(CROSS_MARKET_FIELDS)
    assert len(result["advice_evidence_refs"]) == 24
    assert set(result["evidence_refs"]).isdisjoint(result["advice_evidence_refs"])
    assert "sample-owner" not in json.dumps(result, allow_nan=False)


@pytest.mark.parametrize(("cutoff", "expected", "before"), [
    ("2026-06-18T07:00:00+08:00", "2026-06-17T16:00:00-04:00", "2026-06-16"),
    ("2026-12-25T07:00:00+08:00", "2026-12-24T13:00:00-05:00", "2026-12-23"),
    ("2026-12-26T07:00:00+08:00", "2026-12-24T13:00:00-05:00", "2026-12-23"),
    ("2026-12-16T00:30:00+08:00", "2026-12-14T16:00:00-05:00", "2026-12-11"),
    ("2026-07-07T07:00:00+08:00", "2026-07-06T16:00:00-04:00", "2026-07-02"),
    ("2027-01-02T07:00:00+08:00", "2026-12-31T16:00:00-05:00", "2026-12-30"),
])
def test_exchange_sessions(cutoff, expected, before):
    at = datetime.fromisoformat(cutoff)
    data = sample_input()
    day = at.astimezone(NEW_YORK).date()
    data["exchange"].update(through_date=str(day), from_date=str(day - timedelta(days=10)), published_at=cutoff)
    prior, latest = sessions(Review(at), data)
    assert str(prior.date()) == before and latest.isoformat() == expected


def test_unscheduled_closure_and_early_close_require_exchange_evidence():
    data = sample_input()
    change = dict(trade_date="2026-12-16", status="CLOSED", source_ref="exchange-closure", published_at=AT.isoformat())
    data["exchange"]["exceptions"].append(change)
    assert run(data)["metrics"]["session_close"] == "2026-12-15T16:00:00-05:00"
    change.update(status="EARLY_CLOSE", closed_at="2026-12-16T12:30:00-05:00")
    result = run(data)
    assert result["metrics"]["session_close"] == change["closed_at"]
    assert not result["ready"] and result["metrics"]["ndx"]["current"] is None
    change["published_at"] = "2026-12-17T07:00:01+08:00"
    assert "US_EXCHANGE_UNVERIFIED" in run(data)["gaps"]


@pytest.mark.parametrize("change", [
    {"session": "PREMARKET"}, {"session": "REGULAR_INTRADAY"}, {"session": "AFTER_HOURS"},
    {"status": "HALTED"}, {"basis": "ADJUSTED"}, {"symbol": "QQQ.US"}, {"currency": "CNY"},
    {"published_at": "2026-12-17T07:00:01+08:00"}, {"published_at": "2026-12-16T15:59:59-05:00"},
    {"closed_at": "2026-12-16T15:59:59-05:00"}, {"closed_at": "2026-12-16T16:00:00"},
    {"close": "NaN"}, {"close": 0}, {"source_ref": ""}, {"trade_date": "2026-12-14"},
])
def test_no_older_or_intraday_substitution(change):
    data = sample_input()
    quote(data).update(change)
    result = run(data)
    first = result["metrics"]["holdings"][0]
    assert not result["ready"] and first["current"] is None and first["price_contribution_pp"] is None
    assert first["expected_date"] == "2026-12-16" and first["latest_verified_date"] == "2026-12-15"
    assert result["metrics"]["unpriced_pct"] == "10" and result["metrics"]["price_contribution_pp"] == "-0.5"


def test_index_requires_both_observations_and_a_unique_value():
    data = sample_input()
    data["closes"].append(dict(quote(data, "NDX.US"), source_ref="second", close=103))
    result = run(data)
    assert "US_CLOSE_CONFLICT:NDX.US:2026-12-16" in result["gaps"]
    assert result["metrics"]["benchmark"] is None
    data = sample_input()
    quote(data, "NDX.US", "2026-12-15")["symbol"] = "QQQ.US"
    assert not run(data)["ready"] and run(data)["metrics"]["benchmark"] is None


def test_split_and_cash_are_not_counted_twice():
    data = sample_input()
    quote(data)["close"] = "55"
    data["corporate_actions"]["AAA.US"].update(kind="SPLIT", split_factor=2)
    data["corporate_actions"]["BBB.US"].update(kind="DIVIDEND", cash_per_share_usd=3)
    result = run(data)
    assert result["ready"] and result["metrics"]["price_contribution_pp"] == "0.5"
    assert result["metrics"]["holdings"][1]["cash_contribution_pp"] == "0.15"
    data["corporate_actions"]["AAA.US"]["ex_date"] = "2026-12-15"
    assert "US_ACTION:AAA.US" in run(data)["gaps"]
    data["corporate_actions"]["AAA.US"].update(ex_date="2026-12-16", split_factor=0)
    assert run(data)["metrics"]["contribution_coverage_pct"] == "5"


@pytest.mark.parametrize("change", [
    {"pair": "CNY_USD"}, {"basis": "SPOT"}, {"issuer": "vendor"},
    {"published_at": "2026-12-17T07:01:00+08:00"}, {"date": "2026-12-17"}, {"rate": 0},
])
def test_official_fix_not_substituted_by_market_quote(change):
    data = sample_input()
    data["official_fx"][-1].update(change)
    data["macro"]["market_fx"] = dict(pair="USD_CNY", basis="SPOT", quoted_at=AT.isoformat(),
                                      published_at=AT.isoformat(), source_ref="spot", rate=7)
    result = run(data)
    assert "US_FX_UNVERIFIED" in result["gaps"] and result["metrics"]["official_fx"] is None
    assert result["metrics"]["macro"]["market_fx"]["rate"] == "7"
    assert result["metrics"]["benchmark"] is None


def test_missing_deposit_does_not_fabricate_the_full_benchmark():
    data = sample_input()
    data["deposit"]["through_date"] = "2026-12-15"
    result = run(data)
    assert result["gaps"] == ["US_DEPOSIT_UNVERIFIED"]
    assert result["metrics"]["benchmark"]["index_contribution_pp"] == "2.718"
    assert result["metrics"]["benchmark"]["benchmark_pct"] is None


@pytest.mark.parametrize(("section", "change"), [
    ("contract", {"index": "QQQ.US"}), ("contract", {"effective_from": "2026-12-16"}),
    ("contract", {"day_count": "UNKNOWN"}), ("contract", {"version": "OTHER"}),
    ("contract", {"index_pct": 95}), ("contract", {"share_class": "A"}),
    ("nav", {"share_class": "A"}), ("nav", {"basis": "ESTIMATED"}), ("dividends", {"complete": False}),
    ("report", {"fund_code": "OTHER"}), ("report", {"published_at": "2026-12-17T07:00:01+08:00"}),
])
def test_contract_nav_dividend_and_disclosure_scope(section, change):
    data = sample_input()
    data[section].update(change)
    assert not run(data)["ready"]


def test_valuation_membership_and_company_macro_evidence():
    data = sample_input()
    data["valuations"][1]["status"] = "ESTIMATED"
    data["earnings"]["AAA.US"]["basis"] = "GUIDANCE"
    data["macro"]["real_yield_pct"]["published_at"] = "2026-12-17T07:01:00+08:00"
    assert set(run(data)["gaps"]) == {"US_BENCHMARK_UNVERIFIED", "US_EARNINGS:AAA.US", "US_MACRO_UNVERIFIED"}


@pytest.mark.parametrize("period", sorted(HORIZONS))
@pytest.mark.parametrize("key", [*CROSS_MARKET_FIELDS, "market_clock", "fx_hedge"])
def test_each_period_stands_on_its_own(period, key):
    data = sample_input()
    row = data["periods"][period]
    if key in CROSS_MARKET_FIELDS:
        del row["cross_market"][key]
    else:
        row[key] = "unrelated"
    result = run(data)
    assert not result["ready"] and len(result["gaps"]) == 1 and result["gaps"][0].endswith(f":{period}:{key}")


@pytest.mark.parametrize(("key", "change"), [
    ("subscription", {"channel": ""}), ("subscription", {"limit_cny": -1}), ("redemption", {"suspended": True}),
    ("confirmation", {"roll_rule": ""}), ("settlement", {"arrival_rule": ""}), ("fees", {"share_class": "A"}),
    ("overlap", {"owner_scope": "someone-else"}), ("overlap", {"checked_at": "2026-12-17T07:10:01+08:00"}),
])
def test_execution_details_rechecked_at_actual_time(key, change):
    data = sample_input()
    data["periods"]["T1"]["cross_market"][key].update(change)
    assert run(data)["gaps"] == [f"US_CROSS_MARKET:T1:{key}"]


def test_christmas_is_a_us_only_closure_and_not_a_subscription_day():
    data = sample_input()
    data["advice_as_of"] = "2026-12-25T07:10:00+08:00"
    order = data["periods"]["T1"]["cross_market"]["subscription"]
    order.update(date="2026-12-25", checked_at=data["advice_as_of"])
    assert run(data)["gaps"] == ["US_CROSS_MARKET:T1:subscription"]
    order.update(open=False)
    assert run(data)["ready"]


def test_cannot_change_the_bound_cutoff_or_bypass_the_required_scope():
    data = sample_input()
    assert analyze(data, cutoff=AT + timedelta(minutes=1))["gaps"] == ["US_IDENTITY"]
    with pytest.raises(ValueError, match="TIMEZONE_REQUIRED"):
        analyze(data, cutoff=AT.replace(tzinfo=None))
    assert not run(dict(fund_code="017437", information_cutoff=AT.isoformat()))["ready"]
