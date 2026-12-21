"""017437 专项。只消费已按版本核实的独立资料包，不能据此替代正式发布或投资建议。"""

import re
from datetime import date, datetime

from app.services.direction_1d_protocol import ZONE, calendar
from app.services.fund_daily_market_clock import NEW_YORK, us_close
from app.services.fund_daily_quality import CROSS_MARKET_FIELDS, HORIZONS, _instant
from app.services.fund_daily_us_analysis import _fmt
from app.services.fund_f03_us_market import (
    ERRORS,
    NDX,
    ZERO,
    Review,
    benchmark,
    latest_fx,
    number,
    prices,
    published,
    require,
    review_quarter_valuations,
    sessions,
    text,
)


def _report(review, data):
    report = data["report"]
    stamp = review.use(report)
    end = date.fromisoformat(report["endDate"])
    require(report["fund_code"] == "017437" and report["basis"] == "DISCLOSED_NAV_WEIGHT"
            and end <= date.fromisoformat(report["publishedDate"]) == stamp.astimezone(ZONE).date())
    weights, tech, classified = {}, ZERO, True
    for item in report["companies"]:
        symbol = item["code"]
        require(re.fullmatch(r"[A-Z]{1,6}(?:[.-][A-Z])?\.US", symbol)
                and symbol not in weights and symbol not in {NDX, "QQQ.US"})
        weight = weights[symbol] = number(item["weight_pct"], positive=True)
        if item["sector"] is None:
            classified = False
            review.gaps.add("US_SECTOR_UNVERIFIED")
        elif text(item["sector"]) == "TECHNOLOGY":
            tech += weight
    total = sum(weights.values(), ZERO)
    require(0 < total <= 100)
    return weights, {"holding_as_of": str(end), "report_age_days": (review.today - end).days,
                     "top_three_pct": _fmt(sum(sorted(weights.values(), reverse=True)[:3])),
                     "technology_pct": _fmt(tech) if classified else None, "disclosed_pct": _fmt(total),
                     "uncovered_pct": _fmt(100 - total)}


def _contribution(review, data, symbol, weight, row):
    before = number(row["previous"]["close"], positive=True)
    after = number(row["current"]["close"], positive=True)
    action = data["corporate_actions"][symbol]
    disclosed = review.use(action)
    require(action["symbol"] == symbol and action["ex_date"] == row["expected_date"])
    kind = action["kind"]
    require(kind in {"NONE", "SPLIT", "DIVIDEND"})
    require(action.get("complete", True) is True and action.get("currency", "USD") == "USD")
    if kind == "NONE":
        require(disclosed >= _instant(row["current"]["closed_at"]))
    factor = number(action.get("split_factor", 1), positive=True)
    cash = number(action.get("cash_per_share_usd", 0))
    require((kind == "SPLIT") == (factor != 1) and (kind == "DIVIDEND") == (cash != 0) and cash >= 0)
    # 拆股比例是每一旧股换得的新股数。现金另列，不能把分红和价格重复计入。
    move = after * factor / before - 1
    contribution = weight * move
    row.update(corporate_action=kind, action_ref=action["source_ref"], split_factor=_fmt(factor),
               price_change_pct=_fmt(move * 100), price_contribution_pp=_fmt(contribution),
               cash_per_share_usd=_fmt(cash), cash_contribution_pp=_fmt(cash / before * weight))
    return contribution


def _earnings(review, data, symbol, pair):
    item = data["earnings"][symbol]
    stamp = review.use(item)
    require(item["symbol"] == symbol and item["basis"] == "ACTUAL" and item["currency"] == "USD"
            and date.fromisoformat(item["period_end"]) <= stamp.astimezone(NEW_YORK).date())
    result = {key: _fmt(number(item[key])) for key in ("revenue", "net_income", "free_cash_flow", "capex")}
    valuation = item["valuation"]
    require(valuation["symbol"] == symbol and valuation["trade_date"] == str(pair[-1].date())
            and review.use(valuation) >= pair[-1])
    result.update(period_end=item["period_end"], source_ref=item["source_ref"],
                  valuation_basis=text(valuation["basis"]), multiple=_fmt(number(valuation["multiple"])),
                  valuation_ref=valuation["source_ref"])
    return result


def _portfolio(review, data, pair, metrics):
    weights, summary = _report(review, data)
    metrics.update(summary)
    rows = []
    total = covered = priced = ZERO
    for symbol, weight in sorted(weights.items()):
        quotes = prices(review, data, symbol, pair)
        row = dict(code=symbol, weight_pct=_fmt(weight), **quotes, price_contribution_pp=None)
        row["earnings"] = review.check(f"US_EARNINGS:{symbol}", _earnings, review, data, symbol, pair)
        if row["current"]:
            priced += weight
            if row["previous"]:
                contribution = review.check(f"US_ACTION:{symbol}", _contribution, review, data, symbol, weight, row)
                if contribution is not None:
                    total += contribution
                    covered += weight
        rows.append(row)
    metrics.update(holdings=rows, priced_pct=_fmt(priced), contribution_coverage_pct=_fmt(covered),
                   unpriced_pct=_fmt(sum(weights.values()) - priced), uncalculated_pct=_fmt(100 - covered),
                   price_contribution_pp=_fmt(total) if covered else None,
                   basis="按披露净资产权重估计美元价格贡献。未披露和缺价部分不估算，现金分红另列。")


def _macro(review, data, pair):
    macro = data["macro"]
    result = {}
    for key in ("nominal_yield_pct", "real_yield_pct", "economic_release"):
        item = macro[key]
        stamp = review.use(item)
        require(item["basis"] == "ACTUAL" and date.fromisoformat(item["as_of"]) <= stamp.astimezone(NEW_YORK).date())
        if key in {"nominal_yield_pct", "real_yield_pct"}:
            expected = "TIPS_10Y" if key == "real_yield_pct" else "UST_10Y"
            require(item["series"] == expected and item.get("unit", "percent") == "percent"
                    and (not pair or item["as_of"] == str(pair[-1].date())))
            if "updated_at" in item:
                require(_instant(item["updated_at"]) <= stamp)
        result[key] = dict(series=text(item["series"]), as_of=item["as_of"], value=_fmt(number(item["value"])),
                           source_ref=item["source_ref"])
    risk = macro["cross_market"]
    review.use(risk)
    hedge = risk["hedged_pct"]
    if hedge is not None:
        require(0 <= number(hedge) <= 100)
    result.update(hedged_pct=_fmt(number(hedge)) if hedge is not None else None,
                  trading_mismatch=text(risk["trading_mismatch"]), nav_delay=text(risk["nav_delay"]))
    # 市场价只作对照。预期、盘中报价、未来合同估值汇率均不能填进已发生的观测。
    if quote := macro.get("market_fx"):
        require(quote["pair"] == "USD_CNY" and quote["basis"] == "SPOT"
                and _instant(quote["quoted_at"]) <= review.use(quote))
        result["market_fx"] = dict(quoted_at=quote["quoted_at"], rate=_fmt(number(quote["rate"], positive=True)),
                                   source_ref=quote["source_ref"])
    return result


def _nav(review, data):
    nav, dividends = data["nav"], data["dividends"]
    stamp = review.use(nav)
    through = review.use(dividends)
    day = date.fromisoformat(nav["valuation_date"])
    require(nav["fund_code"] == dividends["fund_code"] == "017437"
            and nav["share_class"] == dividends["share_class"] == "C" and nav["currency"] == "CNY"
            and nav["basis"] == "OFFICIAL_UNIT_NAV" and day <= stamp.astimezone(ZONE).date()
            and dividends["complete"] is True and date.fromisoformat(dividends["from_date"]) <= day
            <= date.fromisoformat(dividends["through_date"]) <= through.astimezone(ZONE).date())
    events = {}
    for event in dividends["events"]:
        ex_date = date.fromisoformat(event["ex_date"])
        require(event["fund_code"] == "017437" and event["share_class"] == "C"
                and date.fromisoformat(dividends["from_date"]) <= ex_date
                and ex_date <= date.fromisoformat(dividends["through_date"])
                and review.use(event) <= through and str(ex_date) not in events)
        events[str(ex_date)] = _fmt(number(event["cash_per_unit_cny"], positive=True))
    return dict(valuation_date=str(day), unit_nav=_fmt(number(nav["value"], positive=True)), dividends=events,
                source_ref=nav["source_ref"], dividend_ref=dividends["source_ref"],
                dividend_through=dividends["through_date"])


def _execution(data, period, field, through, cutoff):
    item = data["periods"][period]["cross_market"][field]
    checked = _instant(item["checked_at"])
    require(cutoff <= checked <= through and published(item, checked) <= checked
            and item["status"] == "VERIFIED" and item["fund_code"] == "017437" and item["period"] == period)
    require(item.get("field", field) == field and item.get("share_class", "C") == "C"
            and ("owner_scope" not in item or item["owner_scope"] == text(data["owner_scope"])))
    if field in {"subscription", "redemption"}:
        day = checked.astimezone(ZONE).date()
        domestic, _ = calendar()
        require(domestic[0] <= day <= domestic[-1] and item["date"] == str(day))
        require(type(item["open"]) is bool and type(item["suspended"]) is bool)
        both = day in domestic and us_close(day) is not None and not item["suspended"]
        require(item["open"] == both)
        fields = ["date", "open", "suspended"]
        if field == "subscription":
            text(item["channel"])
            require(item["limit_cny"] == "UNLIMITED" or number(item["limit_cny"]) >= 0)
            fields.extend(["channel", "limit_cny"])
    elif field == "confirmation":
        text(item["confirmation_rule"])
        text(item["roll_rule"])
        fields = ["confirmation_rule", "roll_rule"]
    elif field == "settlement":
        text(item["arrival_rule"])
        fields = ["arrival_rule"]
    elif field == "fees":
        require(item["share_class"] == "C" and 0 <= number(item["fee_pct"]) <= 100
                and type(item["holding_days"]) is int and item["holding_days"] >= 0)
        fields = ["share_class", "holding_days", "fee_pct"]
    else:
        require(item["owner_scope"] == text(data["owner_scope"]) and 0 <= number(item["overlap_pct"]) <= 100)
        fields = ["overlap_pct"]
    return dict(status=item["status"], result=text(item["result"]), source_ref=item["source_ref"],
                checked_at=item["checked_at"], details={key: item[key] for key in fields})


def _periods(review, data, metrics, advice_refs):
    result = {}
    for period in sorted(HORIZONS):
        row = result[period] = {"cross_market": {}}
        for key, expected in (("market_clock", (metrics.get("ndx") or {}).get("current")),
                              ("fx_hedge", metrics.get("official_fx"))):
            try:
                require(expected and data["periods"][period][key] == expected["source_ref"])
                row[key] = expected["source_ref"]
            except ERRORS:
                review.gaps.add(f"US_PERIOD:{period}:{key}")
        for field in CROSS_MARKET_FIELDS:
            try:
                checked = _execution(data, period, field, _instant(data["advice_as_of"]), review.cutoff)
                advice_refs.add(checked["source_ref"])
                row["cross_market"][field] = checked
            except ERRORS:
                review.gaps.add(f"US_CROSS_MARKET:{period}:{field}")
    return result


def analyze(data, *, cutoff):
    """不联网、不查业务库。调用方提供 F02 已核事实和原轮截点，后核建议的引用单独返回。"""
    if not isinstance(cutoff, datetime) or cutoff.tzinfo is None:
        raise ValueError("DAILY_CUTOFF_TIMEZONE_REQUIRED")
    review = Review(cutoff)
    metrics, advice_refs = {}, set()
    try:
        require(data["fund_code"] == "017437" and _instant(data["information_cutoff"]) == cutoff)
    except ERRORS:
        review.gaps.add("US_IDENTITY")
    else:
        pair = review.check("US_EXCHANGE_UNVERIFIED", sessions, review, data)
        if pair:
            metrics.update(previous_session_close=pair[0].isoformat(), session_close=pair[-1].isoformat())
            metrics["ndx"] = review.check("US_NDX_UNVERIFIED", prices, review, data, NDX, pair)
            review.check("US_PORTFOLIO_UNVERIFIED", _portfolio, review, data, pair, metrics)
            metrics["benchmark"] = review.check(
                "US_BENCHMARK_UNVERIFIED", benchmark, review, data, pair, metrics["ndx"])
        metrics["official_fx"] = review.check("US_FX_UNVERIFIED", latest_fx, review, data)
        metrics["macro"] = review.check("US_MACRO_UNVERIFIED", _macro, review, data, pair)
        # 历史季末映射单列，不能用当日预测替代月评，也不把历史缺口算成当日收盘缺失。
        metrics["quarter_valuations"] = review_quarter_valuations(data.get("quarter_valuations", {}), cutoff=cutoff)
        metrics["nav"] = review.check("US_NAV_DIVIDENDS_UNVERIFIED", _nav, review, data)
        metrics["periods"] = _periods(review, data, metrics, advice_refs)
    return dict(ready=not review.gaps, gaps=sorted(review.gaps), metrics=metrics,
                evidence_refs=sorted(review.refs), advice_evidence_refs=sorted(advice_refs))


def sample_input():
    from app.services.fund_f03_us_sample import sample_input as build

    return build()


def self_check():
    data = sample_input()
    return analyze(data, cutoff=_instant(data["information_cutoff"]))
