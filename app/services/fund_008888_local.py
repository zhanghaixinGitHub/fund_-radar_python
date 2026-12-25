"""008888 在原批次内读回已有凭据，只做本地计算。独立保留目录、事后核对和缺项。"""

import json
from decimal import Decimal

from sqlalchemy.exc import SQLAlchemyError

from app.services import fund_008888_company_evidence as operations
from app.services import fund_008888_fundamentals as fundamentals
from app.services import fund_008888_local_rating as rating
from app.services import fund_008888_rolling as rolling
from app.services import fund_008888_sequences as market
from app.services import fund_008888_valuation as valuation
from app.services.direction_1d_protocol import digest
from app.services.fund_008888_budget_trial import require, stamp
from app.services.fund_exposure_common import read
from app.services.fund_f03_nav_source import SourceIssue
from app.services.fund_f03_preparation import scope_of

CODE = "008888"
READERS = {"market": market.analyze, "valuation": valuation.analyze, "companies": operations.analyze,
           "nav": rating.analyze, "fees": rating.fees, "rolling": rolling.daily_view,
           "fundamentals": fundamentals.daily_view}
UNAVAILABLE = (KeyError, ValueError, ArithmeticError, TypeError, IndexError, AttributeError, FileNotFoundError,
               RuntimeError, SQLAlchemyError, SourceIssue)


def sections_for(field):
    """只提示与该任务有关的计算，未关联的任务仍走原清单。"""
    groups = {
        "market": {"analysis_breadth", "analysis_flows", "discovery_flows", "prediction_t1", "prediction_t5_v1",
                   "prediction_target_159995", "rating_product_detail"},
        "valuation": {"rating_holdings", "rating_product_detail", "discovery_flows", "prediction_target_159995",
                      "prediction_m6_v1", "advice_overlap"},
        "companies": {"analysis_operations", "analysis_flows", "discovery_companies", "prediction_company_news",
                      "prediction_t20_v1", "prediction_m6_v1", "advice_announcement_tradeoff"},
        "nav": {"analysis_risk", "rating_risk", "rating_return", "rating_execution", "advice_rating"},
        "fees": {"rating_cost", "discovery_basics", "advice_conditions"},
        "rolling": {"analysis_breadth", "analysis_flows", "discovery_flows", "prediction_t1", "prediction_t5_v1",
                    "prediction_target_159995"},
        "fundamentals": {"analysis_operations", "analysis_flows", "discovery_companies", "prediction_company_news",
                         "prediction_t20_v1", "prediction_m6_v1", "advice_announcement_tradeoff",
                         "prediction_target_159995", "rating_holdings"},
    }
    return [section for section, fields in groups.items() if field in fields]


def _read_one(section, directory, cutoff, end):
    try:
        data = READERS[section](directory, cutoff, end)
        for key, expected in (("cutoff", cutoff), ("as_of", end)):
            if key in data:
                require(stamp(data[key]) == expected, "PART_TIME")
        return data
    except UNAVAILABLE as error:
        # 各项独立，无凭据时不借旧轮数据。磁盘读写故障向上抛，不输出文件路径、参数或数据库错误。
        return {"brief": {}, "sources": {}, "unavailable": type(error).__name__}


def _crosscheck(data):
    stocks = data.get("valuation", {}).get("details", {}).get("stocks", [])
    companies = data.get("companies", {}).get("companies", {})
    for row in stocks:
        company = companies.get(row["code"])
        if company:
            require(company["name"] == row["name"] and Decimal(company["weight_pct"]) == Decimal(row["weight_pct"])
                    and Decimal(company["flows"]["operatingCashflow"]["current_cny"]) == Decimal(row["cash_cny"])
                    and Decimal(company["flows"]["netProfit"]["current_cny"]) == Decimal(row["ytd_cny"]),
                    "ISSUER_CONFLICT")
    prices = data.get("market", {}).get("brief", {})
    scenario = data.get("valuation", {}).get("brief", {})
    if prices.get("coverage_pct") and scenario.get("top10_pct"):
        require(prices["trade_day"] == scenario["trade_day"]
                and prices["holdings_as_of"] == scenario["holdings_at"]
                and Decimal(prices["coverage_pct"]) == Decimal(scenario["top10_pct"]), "ROSTER_CONFLICT")


def analyze(directory, cutoff, end, section=None):
    scope = scope_of(read(directory / "run.json"))
    require(scope.fund_code == CODE and stamp(scope.cutoff) == cutoff <= end, "LOCAL_BATCH")
    require(section is None or section in READERS, "LOCAL_SECTION")
    parts = {k: _read_one(k, directory, cutoff, end) for k in READERS if (not section or section == k)
             and (k not in ("rolling", "fundamentals") or cutoff >= market.FIRST or section)}
    _crosscheck(parts)
    return parts


def _business_rows(companies):
    # 同一单位保留到元。模型只看方向与比例，原数值、页码和对照期留在逐家公司明细。
    output = []
    for row in companies.values():
        flows = row["flows"]
        output.append([row["name"], flows["netProfit"]["yoy_pct"], flows["operatingCashflow"]["yoy_pct"],
                       row["cash_to_profit"], row["balance"]["inventory"]["vs_year_end_pct"],
                       row["balance"]["receivables"]["vs_year_end_pct"]])
    return {"columns": ("公司、归母利润同比%、经营净现金同比%、经营净现金/合并净利润、"
                        "存货及应收账款较年初变化%。非正基数不算增幅"),
            "rows": output}


def compact(parts):
    result = {}
    for key, part in parts.items():
        if "unavailable" in part:
            result[key] = {"pending": "本轮版本、时点或原件待核"}
            continue
        brief = dict(part["brief"])
        if key == "market":
            verified = part["details"].get("registered", {}).get("daily", {})
            brief["daily"] = [[day, *[row["breadth"][k] for k in ("up", "flat", "down")], row["combined_pp"]]
                              for day, row in sorted(verified.items()) if "combined_pp" in row]
            brief["daily_units"] = "日期、涨平跌家数、前十贡献百分点。非全行业。"
            brief["gaps"] = part["missing"]
        if key == "companies":
            brief["operations"] = _business_rows(part["companies"])
        if key in ("nav", "fees", "valuation"):
            brief["gaps"] = part["gaps"]
        result[key] = brief
    return result


def daily(directory, cutoff, end, section=None):
    parts = analyze(directory, cutoff, end, section)
    brief = compact(parts)
    # 版本绑定原件和结果，不含不断变化的查询时刻。原件变化即使计数不变也会产生新版本。
    version = digest({k: [{s: x for s, x in v["sources"].items() if s != "evidence_until"}, brief[k]]
                      for k, v in parts.items()})
    if section:
        selected = brief[section]
        if section == "market":
            from app.services.fund_008888_quote_projection import market_summary

            selected = market_summary(selected)
        if section == "valuation" and "etf_premium_pct" in selected:
            quote = parts[section]["sources"].get("etf_quote", {})
            if quote.get("url", "").startswith("https://www.szse.cn/"):
                selected = dict(selected)
                selected.pop("etf_premium_pct")
                selected["etf_premium"] = "官网收盘及折溢价仅本机核验"
        if section == "rolling":
            from app.services.fund_008888_quote_projection import rolling_summary

            selected = rolling_summary(selected)
        if section == "rolling" and parts[section].get("participation"):
            selected = dict(selected, participation=parts[section]["participation"])
            version = digest([version, selected["participation"]])
        if section == "companies" and len(json.dumps(selected, ensure_ascii=False).encode()) > 2450:
            selected.pop("operations", None)
        if len(json.dumps(selected, ensure_ascii=False).encode()) > 2450:
            selected = {"pending": "逐项结果过长，请核对本轮对应原件，不能凭摘要签收。"}
        return {"part": section, "summary": selected, "version": version, "formal": False}
    result = overview(brief, version)
    if stocks := parts.get("rolling", {}).get("participation"):
        result["five_day"]["participation"] = stocks
        result["version"] = digest([version, stocks])
    return result


def overview(brief, version):
    """短启动和演练沿用相同字段及计量口径，不为检查输出再次读原件。"""
    from app.services.fund_008888_quote_projection import rolling_summary

    prices, issuers = brief["market"], brief["companies"]
    scenario = brief["valuation"].get("scenario", {})
    nav = brief["nav"]
    window = rolling_summary(brief.get("rolling", {}))
    verified = brief.get("fundamentals", {})
    watch = {k: verified[k] for k in ("close", "period", "priced", "reports", "quarter_count", "pe_ttm",
                                     "events_through", "event_count", "leads", "pending") if k in verified}
    if "negative_q" in verified:
        watch["cash_negative_quarter"] = (verified["negative_q"] or {}).get("names")
    if watch:
        watch["limits"] = "估值假设季后股本未变，订单按阶段核。未核更正不能视为无变化。"
    output = dict(version=version, formal=False, query="--section local --field " + "|".join(brief),
                fundamentals=watch,
                five_day={k: window[k] for k in ("through", "return_pct", "top10_pp", "sample_10k", "basis",
                                                 "industry_status", "pending") if k in window},
                trade_day=prices.get("trade_day"), daily_breadth_pp=prices.get("daily"),
                statements=issuers.get("verified_companies"), negative_cash=issuers.get("negative_cash"),
                pe_ttm_if_shares_unchanged=scenario.get("pe_ttm"), covered_pct=scenario.get("coverage_pct"),
                month_end=nav.get("month_end"), return_ranks=nav.get("ranks"),
                review=[k for k, data in brief.items() if not data or "pending" in data or data.get("missing")
                        or data.get("gaps")],
                limits="仅披露前十。请按项核依据和限制，不替代正式签收。")
    if window.get("daily"):
        output["five_day"]["daily"] = [r[:4] for r in window["daily"]]
        output["five_day"]["columns"] = "区间复算日期、前十涨跌家数、估算贡献百分点。非逐日首收。"
    if window or verified:
        from app.services.fund_008888_round_view import signals

        output["signals"] = signals(brief)
    return output
