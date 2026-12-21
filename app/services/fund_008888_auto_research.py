"""按实际核过的行情、财报和目录登记查证范围。局部样本不作整项通过。"""

from datetime import datetime
from decimal import Decimal

from app.services import fund_008888_local as local
from app.services.direction_1d_protocol import digest
from app.services.fund_008888_daily_scope import CODE, trading_day
from app.services.fund_daily_commander import identity
from app.services.fund_daily_discovery import review_hints
from app.services.fund_daily_profiles import VERIFIED_SOURCE_RESULTS
from app.services.fund_daily_supplements import task_key
from app.services.fund_exposure_common import read
from app.services.fund_f03_preparation import scope_of

SOURCES = {
    "analysis_risk": ("nav",),
    "analysis_breadth": ("close", "rolling"),
    "analysis_operations": ("fundamentals", "companies"),
    "analysis_flows": ("rolling", "fundamentals"),
    "prediction_t1": ("close", "rolling"),
    "prediction_t5_v1": ("rolling",),
    "prediction_t20_v1": ("companies", "fundamentals"),
    "prediction_m6_v1": ("companies", "fundamentals"),
    "discovery_flows": ("rolling", "fundamentals"),
}
LIMITS = {
    "analysis_risk": "缺同日合同基准峰谷和下跌日偏离，不用裸指数代替。",
    "analysis_breadth": "披露前十不能代替全板块涨跌和集中度。",
    "analysis_operations": "仍须核政策适用、逐单交付、验收和到账。",
    "analysis_flows": "需核行业分类资金及其与订单、利润的对应关系。",
    "prediction_t1": "需核全板块覆盖及公告带来的实际买盘。",
    "prediction_t5_v1": "逐日核跟踪关系、完整板块广度和公告影响。",
    "prediction_t20_v1": "待核交付、验收、收入和回款能否延续到本期。",
    "prediction_m6_v1": "量产及订单兑现仍待证实。利润压力测试不能代替实际业绩。",
    "discovery_flows": "缺行业分类资金和全市场口径，样本份额不代表现金净流入。",
}
HINTS = {"discovery_articles", "discovery_research", "discovery_policy", "discovery_discussion",
         "discovery_flows"}


def breadth(portfolio, quotes, day):
    """直持和穿透分别估算百分点。逐只用原收盘和前收计算，未核价格不补平。"""
    if portfolio.get("basis") != "DISCLOSED_ONLY" or portfolio.get("target") != "159995":
        return {}
    holdings = portfolio["watch"]
    if len(holdings) != 10 or len({x["security"] for x in holdings}) != 10:
        return {}
    rows = []
    for holding in holdings:
        symbol = holding["security"]
        row = quotes.get((CODE, "CLOSE:" + symbol, day), {})
        quote = row.get("observations", {}).get("quote", {})
        if (row.get("status") not in VERIFIED_SOURCE_RESULTS or quote.get("symbol") != symbol
                or quote.get("date") != day):
            continue
        direct = Decimal(str(holding["direct_pct"]))
        indirect = Decimal(str(holding["etf_pct"])) * Decimal(str(portfolio["target_fund_pct"])) / 100
        if direct + indirect != Decimal(str(holding["combined_pct"])) or min(direct, indirect) < 0:
            raise ValueError("DAILY_AUTO_HOLDING_WEIGHT")
        change = Decimal(str(quote["close"])) / Decimal(str(quote["previous_close"])) - 1
        rows.append((symbol, change, direct + indirect, change * direct, change * indirect, row["evidence_sha256"]))
    if not rows:
        return {}
    up = sum(x[1] > 0 for x in rows)
    down = sum(x[1] < 0 for x in rows)
    return dict(day=day, holdings_at=portfolio["as_of"], sample=len(rows), missing=10 - len(rows),
                up=up, down=down, flat=len(rows) - up - down,
                coverage_pct=str(sum(x[2] for x in rows)), direct_pp=str(round(sum(x[3] for x in rows), 6)),
                via_etf_pp=str(round(sum(x[4] for x in rows), 6)),
                versions=digest([[x[0], x[5]] for x in rows]))


def _extract(section, part, cutoff, trade):
    view = part.get("brief", {})
    if not view or not part.get("sources"):
        return None
    if section == "rolling":
        if view.get("through") != trade or datetime.fromisoformat(view["received_by"]) > cutoff:
            return None
        keys = ("through", "daily", "basis", "verified_each_day", "sample_10k", "by_fund_10k", "industry_status")
    elif section == "fundamentals":
        if view.get("close") != trade or (view.get("events_through")
                                          and datetime.fromisoformat(view["events_through"]) > cutoff):
            return None
        keys = ("period", "close", "reports", "pe_ttm", "pb", "negative_q", "negative_ytd", "events_through",
                "incomplete", "event_count")
    elif section == "nav":
        keys = ("month_end", "days", "max_drawdown_pct", "peak", "trough")
    else:
        keys = ("period", "verified_companies", "negative_cash", "sales_cash_down")
    return dict(version=digest([view, part["sources"]]), **{k: view[k] for k in keys if k in view})


def _operating(directory, cutoff, trade, facts):
    try:
        part = local.fundamentals.daily_view(directory, cutoff, cutoff, expand=True)
        data = _extract("fundamentals", part, cutoff, trade)
    except local.UNAVAILABLE:
        return None
    if data and part["operating_checks"]["companies"]:
        facts["statements"] = part["operating_checks"]
    return data


def _mix(info, name, facts):
    if "fundamentals" in info and (checked := facts.get("statements")):
        info["statements"] = checked if name == "analysis_operations" else dict(
            version=checked["version"], summary=checked["summary"], formal=False)
    if name in ("analysis_flows", "discovery_flows") and "rolling" in info and "fundamentals" in info:
        info["comparison"] = dict(through=info["rolling"].get("through"),
                                  financial_period=info["fundamentals"].get("period"),
                                  orders_through=info["fundamentals"].get("events_through"),
                                  cash_inflow_verified=False, attribution_verified=False,
                                  limits="份额、交易额和季度报表时段与口径不同，不能证明本周行业流入或逐单回款。")


def collect(directory, state, tasks, *, guard, quotes, clock):
    from app.services.fund_008888_supplement_directories import review as review_directories
    from app.services.fund_008888_supplement_market import review
    from app.services.fund_008888_supplement_rating import analysis_risk

    cutoff = datetime.fromisoformat(scope_of(state).cutoff)
    selected = [t for t in tasks if t["fund_code"] == CODE and t["field"] in (SOURCES.keys() | HINTS)
                and t.get("information_cutoff") == cutoff.isoformat()
                and t.get("required_date") == cutoff.date().isoformat()]
    if not selected:
        return {}
    guard()
    trade = trading_day(state["window"], cutoff)
    hints = review_hints(directory, CODE, identity(state))
    directories = review_directories(directory, cutoff, clock()) if hints else {}
    facts = {}
    for section in sorted({k for t in selected for k in SOURCES.get(t["field"], ())}):
        guard()
        if section == "close":
            portfolio = read(directory / "fund-profiles.json")[CODE]["market_portfolio"]
            data = breadth(portfolio, quotes, trade)
        elif section == "rolling":
            data = review(directory, state, guard=guard)
            if data and data.get("through") != trade:
                data = None
        elif section == "fundamentals":
            data = _operating(directory, cutoff, trade, facts)
        elif section == "nav":
            data = analysis_risk(directory, state, guard=guard)
            if not data:
                data = _extract(section, local.analyze(directory, cutoff, cutoff, section)[section], cutoff, trade)
        else:
            part = local.analyze(directory, cutoff, cutoff, section)[section]
            data = _extract(section, part, cutoff, trade)
        if data:
            facts[section] = data
    results = {}
    for task in selected:
        name = task["field"]
        info = {k: facts[k] for k in SOURCES.get(name, ()) if k in facts}
        hint = hints.get(name) if name in HINTS else None
        if hint:
            checked = datetime.fromisoformat(hint["attempted_at"])
            if not cutoff <= checked <= clock() or hint["observations"]["cutoff"] != cutoff.isoformat():
                hint = None
        if not info and not hint:
            continue
        if not info:
            if checks := directories.get(name):
                hint = dict(hint, observations=dict(hint["observations"], screening=checks))
            results[task_key(task)] = dict(hint, next_source=task["next_source"])
            continue
        labels = {"companies": "逐家财报", "fundamentals": "现金流、估值和订单进度", "rolling": "区间行情与样本份额",
                  "nav": "本份额复权净值与峰谷", "close": "已核单日收盘和披露权重"}
        source = "、".join(labels[x] for x in info)
        _mix(info, name, facts)
        if hint:
            info["directory_sha256"] = hint["evidence_sha256"]
        results[task_key(task)] = dict(status="REVIEW_REQUIRED", attempted_source=source,
                                       summary=f"已核{source}。{LIMITS[name]}",
                                       next_source=task["next_source"], observations=dict(local_checks=info))
    return results
