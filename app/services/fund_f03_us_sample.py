"""T14 隔离样本。公司、金额、利率、条款和回执均为模拟值，不登记为正式来源。"""

from datetime import datetime, timedelta

from app.services.direction_1d_protocol import ZONE
from app.services.fund_daily_market_clock import latest_us_close
from app.services.fund_daily_quality import HORIZONS


def sample_input():
    cutoff = datetime(2026, 12, 17, 7, tzinfo=ZONE)
    now = cutoff.isoformat()
    checked = (cutoff + timedelta(minutes=10)).isoformat()
    current = latest_us_close(cutoff)
    prior = latest_us_close(current - timedelta(seconds=1))
    first, last = str(prior.date()), str(current.date())
    companies = [
        dict(code="AAA.US", weight_pct="10", sector="TECHNOLOGY"),
        dict(code="BBB.US", weight_pct="5", sector="INDUSTRIALS"),
    ]

    def fact(ref, at=now, **fields):
        return dict(source_ref="sample:" + ref, published_at=at, **fields)

    data = dict(
        fund_code="017437", information_cutoff=now, advice_as_of=checked, owner_scope="sample-owner",
        exchange=fact("exchange", market="US_CASH", timezone="America/New_York", from_date="2026-12-10",
                      through_date=last, exceptions=[]),
        report=fact("report", "2026-10-30T15:00:00+08:00", endDate="2026-09-30", publishedDate="2026-10-30",
                    fund_code="017437", basis="DISCLOSED_NAV_WEIGHT", companies=companies),
        closes=[], corporate_actions={}, earnings={}, official_fx=[], valuations=[], periods={},
        contract=fact("contract", "2026-01-01T00:00:00+08:00", version="example-v1", fund_code="017437",
                      share_class="C", effective_from="2026-01-01", index="NDX.US", currency="CNY",
                      fx="USD_CNY_CENTRAL_PARITY", index_pct=90, deposit_pct=10, deposit="CNY_DEMAND_AFTER_TAX",
                      interest="SIMPLE", day_count="ACT/365F"),
        deposit=fact("deposit", basis="CNY_DEMAND_AFTER_TAX", contract_version="example-v1",
                     from_date=first, through_date=last, annual_pct="0.365"),
        nav=fact("nav", fund_code="017437", share_class="C", currency="CNY", valuation_date=first,
                 basis="OFFICIAL_UNIT_NAV", value="1.1"),
        dividends=fact("dividends", fund_code="017437", share_class="C", complete=True, events=[],
                       from_date=first, through_date=last),
        macro={
            "nominal_yield_pct": fact("yield", as_of=last, basis="ACTUAL", series="UST_10Y", value="4.1"),
            "real_yield_pct": fact("real", as_of=last, basis="ACTUAL", series="TIPS_10Y", value="2.1"),
            "economic_release": fact("release", as_of=first, basis="ACTUAL", series="CPI_YOY_PCT", value="2.4"),
            "cross_market": fact("risks", hedged_pct=None, trading_mismatch="两地可能错市", nav_delay="跨时区延迟"),
        },
    )
    for at, rate in ((prior, "7"), (current, "7.07")):
        day = str(at.date())
        data["official_fx"].append(fact("fx-" + day, day + "T09:15:00+08:00", date=day, rate=rate,
                                        pair="USD_CNY", issuer="CFETS", basis="CENTRAL_PARITY"))
        data["valuations"].append(fact("valuation-" + day, fund_code="017437", status="VERIFIED",
                                       contract_version="example-v1", trade_date=day, valuation_date=day))
        for code, price in (("AAA.US", 110), ("BBB.US", 90), ("NDX.US", 102)):
            data["closes"].append(fact(code + day, (at + timedelta(minutes=5)).isoformat(),
                                       symbol=code, trade_date=day, currency="USD", closed_at=at.isoformat(),
                                       session="REGULAR_CLOSE", close=price if at == current else 100, status="TRADED",
                                       basis="PRICE_INDEX" if code == "NDX.US" else "UNADJUSTED"))
    for company in companies:
        code = company["code"]
        data["corporate_actions"][code] = fact("action-" + code, symbol=code, kind="NONE", ex_date=last)
        data["earnings"][code] = fact(
            "earnings-" + code, symbol=code, basis="ACTUAL", currency="USD", period_end="2026-09-30",
            revenue=500, net_income=50, free_cash_flow=45, capex=30,
            valuation=fact("multiple-" + code, symbol=code, trade_date=last, basis="TRAILING_PE", multiple=22))
    checks = {
        "subscription": dict(channel="模拟渠道", limit_cny=500, date=str(cutoff.date()), open=True, suspended=False),
        "redemption": dict(date=str(cutoff.date()), open=True, suspended=False),
        "confirmation": dict(confirmation_rule="按样本确认日", roll_rule="休市顺延"),
        "settlement": dict(arrival_rule="样本确认后到账"),
        "fees": dict(share_class="C", holding_days=90, fee_pct=0),
        "overlap": dict(owner_scope="sample-owner", overlap_pct="5"),
    }
    for period in sorted(HORIZONS):
        data["periods"][period] = {
            "market_clock": "sample:NDX.US" + last, "fx_hedge": "sample:fx-" + last,
            "cross_market": {key: fact(period + "-" + key, checked, period=period, checked_at=checked,
                                       status="VERIFIED", result="隔离样本已核", fund_code="017437", **value)
                             for key, value in checks.items()},
        }
    return data
