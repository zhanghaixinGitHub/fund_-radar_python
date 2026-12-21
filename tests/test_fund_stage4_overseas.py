"""T14 跨市时点、旧季末和执行条件的隔离回归。"""

from datetime import datetime

import pytest
from app.services.fund_daily_quality import CROSS_MARKET_FIELDS, HORIZONS
from app.services.fund_f03_us import analyze, sample_input
from app.services.fund_f03_us_market import QUARTER_PLANS, review_quarter_valuations

CUTOFF = datetime.fromisoformat("2026-12-17T07:00:00+08:00")
MARCH = "2024-03-31"


def _result(data):
    return analyze(data, cutoff=CUTOFF)


def _march():
    def fact(name, at="2024-04-02T09:00:00+08:00", **fields):
        return dict(source_ref=name, published_at=at, fund_code="017437", share_class="C", **fields)

    return {
        "contract": fact("contract", "2023-10-01T09:00:00+08:00", version="old-contract", index="NDX.US",
                         effective_from="2023-10-01", effective_to="2024-05-01", fx="USD_CNY_CENTRAL_PARITY"),
        "disclosure": fact("quarter", basis="MANDATORY_DISCLOSURE", valuation_date=MARCH,
                           contract_version="old-contract"),
        "mapping": fact("mapping", status="VERIFIED", contract_version="old-contract", valuation_date=MARCH,
                        trade_date="2024-03-28", fixing_date="2024-03-29", market_rule="已核当期市场日规则",
                        fixing_rule="已核当期汇率条款"),
        "ndx": fact("ndx", "2024-03-28T16:10:00-04:00", symbol="NDX.US", currency="USD",
                    basis="PRICE_INDEX", session="REGULAR_CLOSE", closed_at="2024-03-28T16:00:00-04:00",
                    trade_date="2024-03-28", status="TRADED", close="125"),
        "official_fx": [fact("fx", "2024-03-29T09:15:00+08:00", date="2024-03-29", rate="7.15",
                             basis="CENTRAL_PARITY", issuer="CFETS", pair="USD_CNY")],
    }


def test_three_quarter_sundays_are_separate_and_never_filled_from_the_calendar():
    rows = review_quarter_valuations({}, cutoff=CUTOFF)
    assert [r["nav_record"] for r in rows] == list(QUARTER_PLANS)
    assert all(not r["automatic_fill"] and r["valuation_mapping"] is r["fixing_date"] is None for r in rows)
    assert rows[1]["previous_us_plan"] == "2024-03-28"
    assert rows[1]["previous_cn_plan"] == "2024-03-29"
    data = sample_input()
    data["quarter_valuations"] = {MARCH: _march()}
    result = _result(data)["metrics"]["quarter_valuations"]
    assert [r["status"] for r in result] == ["REVIEW_REQUIRED", "VERIFIED", "REVIEW_REQUIRED"]
    assert result[1]["trade_date"] == "2024-03-28" and result[1]["fixing_date"] == "2024-03-29"
    assert len(result[1]["evidence_refs"]) == 5


@pytest.mark.parametrize("part,change", [
    ("contract", {"effective_from": "2026-12-02"}), ("contract", {"share_class": "T"}),
    ("mapping", {"fixing_date": "2024-03-28"}), ("mapping", {"trade_date": "2024-03-29"}),
    ("mapping", {"fixing_rule": ""}), ("mapping", {"contract_version": "2026"}),
    ("disclosure", {"basis": "NAV_ONLY"}), ("ndx", {"symbol": "QQQ.US"}),
    ("ndx", {"session": "INTRADAY"}), ("ndx", {"received_at": "2026-12-17T07:01:00+08:00"}),
])
def test_another_period_or_proxy_can_never_confirm_the_quarter_end(part, change):
    item = _march()
    item[part].update(change)
    result = review_quarter_valuations({MARCH: item}, cutoff=CUTOFF)[1]
    assert result["status"] == "REVIEW_REQUIRED" and result["valuation_mapping"] is None


@pytest.mark.parametrize("change", [
    {"received_at": "2026-12-17T07:00:01+08:00"},
    {"received_at": "2026-12-17T05:06:00+08:00", "available_at": "2026-12-17T07:00:01+08:00"},
    {"received_at": "2026-12-17T05:01:00+08:00"},
])
def test_early_publication_is_not_early_receipt(change):
    data = sample_input()
    quote = next(r for r in data["closes"] if r["symbol"] == "NDX.US" and r["trade_date"] == "2026-12-16")
    quote.update(change)
    assert "US_CLOSE_UNVERIFIED:NDX.US:2026-12-16" in _result(data)["gaps"]


def test_exchange_observation_cannot_precede_a_claimed_actual_close():
    data = sample_input()
    data["exchange"]["as_of"] = "2026-12-16T15:59:59-05:00"
    assert "US_EXCHANGE_UNVERIFIED" in _result(data)["gaps"]


@pytest.mark.parametrize("change", [
    {"rate": "0.14"}, {"rate": "716"}, {"published_at": "2026-12-16T08:20:00+08:00"},
])
def test_central_parity_rejects_inverse_per_hundred_and_early_values(change):
    data = sample_input()
    data["official_fx"][-1].update(change)
    assert "US_FX_UNVERIFIED" in _result(data)["gaps"]


@pytest.mark.parametrize("change", [
    {"as_of": "2026-12-15"}, {"series": "UST_10Y"}, {"unit": "bps"},
    {"updated_at": "2026-12-17T07:00:01+08:00"},
])
def test_no_nominal_or_stale_substitute_for_actual_real_yield(change):
    data = sample_input()
    data["macro"]["real_yield_pct"].update(change)
    assert "US_MACRO_UNVERIFIED" in _result(data)["gaps"]


@pytest.mark.parametrize("change", [
    {"complete": False}, {"published_at": "2026-12-16T15:00:00-05:00"},
    {"currency": "CNY", "kind": "DIVIDEND", "cash_per_share_usd": "2.5"},
])
def test_unverified_company_action_never_counts_toward_coverage(change):
    data = sample_input()
    data["corporate_actions"]["AAA.US"].update(change)
    result = _result(data)
    assert "US_ACTION:AAA.US" in result["gaps"]
    assert result["metrics"]["contribution_coverage_pct"] == "5"


@pytest.mark.parametrize("period", sorted(HORIZONS))
@pytest.mark.parametrize("field", CROSS_MARKET_FIELDS)
def test_each_execution_item_rejects_a_different_account_or_share_class(period, field):
    data = sample_input()
    item = data["periods"][period]["cross_market"][field]
    item.update(owner_scope="other", share_class="T")
    assert _result(data)["gaps"] == [f"US_CROSS_MARKET:{period}:{field}"]
