"""从已公开的定期报告建立本轮观察名单。统计只供查证，不进入评分。"""

import re
from collections import defaultdict
from datetime import date
from decimal import Decimal

from sqlalchemy import text
from sqlalchemy.exc import OperationalError

from app.integrations.fund_pilot_markets import completed_us_day, number
from app.services.fund_daily_checklist_dates import public_by_cutoff
from app.services.fund_materials import snapshot


def _report(code, cutoff, load):
    data = load(code)
    if not data or data.get("fundCode") != code:
        return {}
    eligible = [
        r
        for r in data["reports"]
        if r.get("sourceUrl")
        and r["endDate"] <= r["publishedDate"]
        and public_by_cutoff({"published_date": r["publishedDate"]}, cutoff)
    ]
    return max(eligible, key=lambda r: (r["endDate"], r["publishedDate"]), default={})


def _weights(report, overseas):
    values = {}
    for row in report.get("holdings", []):
        code = row["stockCode"]
        if not re.fullmatch(r"[A-Z]{1,6}\.US" if overseas else r"\d{6}\.(SH|SZ)", code):
            continue
        if code in values or not 0 <= number(row["weightPct"]) <= 100:
            raise ValueError("HOLDING_WEIGHT_INVALID")
        values[code] = row
    return values


def exposure(code, cutoff, load=snapshot):
    direct = _report(code, cutoff, load)
    linked = code == "008888"
    etf = _report("159995", cutoff, load) if linked else {}
    meta = {
        k: {f: r[f] for f in ("id", "endDate", "publishedDate", "sourceUrl")}
        for k, r in ((code, direct), ("159995", etf))
        if r
    }
    share = None
    if linked and direct and direct["endDate"] == etf.get("endDate"):
        found = [
            h["weightPct"]
            for g in direct.get("investmentGroups", [])
            if g["name"] == "基金持仓"
            for h in g["holdings"]
            if h["stockName"] == "华夏国证半导体芯片交易型开放式指数证券投资基金"
            and h.get("stockCode") in ("", "159995", "159995.SZ")
        ]
        if len(found) == 1 and 0 < number(found[0]) <= 100:
            share = number(found[0])
    a, b = _weights(direct, code == "017437"), _weights(etf, False)
    rows = []
    for symbol in sorted(a.keys() | b.keys()):
        own, target = a.get(symbol, {}).get("weightPct"), b.get(symbol, {}).get("weightPct")
        # 前十之外未披露的单股不能当成零。分层缺项时保留各自权重并另查。
        weight = own if not linked else None
        if share is not None and own is not None and target is not None:
            weight = round(number(own) + share * number(target) / 100, 6)
        ticker, exchange = symbol.split(".")
        rows.append(
            {
                "security": symbol,
                "symbol": ticker,
                "name": (a.get(symbol) or b[symbol])["stockName"],
                "quote_id": {"SH": "1.", "SZ": "0.", "US": "105."}[exchange] + ticker,
                "direct_pct": own,
                "etf_pct": target,
                "combined_pct": weight,
            }
        )
    rows.sort(key=lambda x: -(x["combined_pct"] or x["etf_pct"] or x["direct_pct"] or 0))
    watched = rows[:10]
    covered = [r["combined_pct"] for r in watched if r["combined_pct"] is not None]
    coverage = round(sum(map(number, covered)), 6) if covered else None
    if coverage is not None and coverage > 100.1:
        raise ValueError("EXPOSURE_TOTAL_INVALID")
    return {
        "reports": meta,
        "target_fund_pct": share,
        "watch": watched,
        "coverage_pct": coverage,
        "outside_coverage_pct": round(100 - coverage, 6) if coverage is not None else None,
        "weight_missing": [r["security"] for r in watched if r["combined_pct"] is None],
        "age_days": (cutoff.date() - date.fromisoformat(direct["endDate"])).days if direct else None,
        "basis": "DISCLOSED_ONLY" if watched else "MISSING_REPORT",
    }


def check_nav(code, rows, cutoff):
    """同份额同日仅作差异提示，不更新净值库，也不替代正式同步器的冲突处置。"""
    from app.db.session import get_nav_preview_engine

    items = {r["as_of"]: r["unit_nav"] for r in rows if r.get("unit_nav") is not None}
    if not items:
        return {"status": "NO_EXTERNAL_NAV"}
    try:
        with get_nav_preview_engine().connect() as connection:
            formal = (
                connection.execute(
                    text(
                        "SELECT n.nav_date,n.unit_nav,n.ann_date FROM nav_daily n "
                        "JOIN source_registry s ON s.source_id=n.source_id WHERE s.enabled=true "
                        "AND n.fund_code=:code AND n.nav_date BETWEEN :start AND :end AND n.updated_at<=:cutoff"
                    ),
                    {
                        "code": code,
                        "start": date.fromisoformat(min(items)),
                        "end": date.fromisoformat(max(items)),
                        "cutoff": cutoff,
                    },
                )
                .mappings()
                .all()
            )
    except OperationalError:
        return {"status": "FORMAL_NAV_UNAVAILABLE"}
    compared, conflicts = set(), set()
    for r in formal:
        stamp = str(r["nav_date"])
        if stamp not in items or (r["ann_date"] and str(r["ann_date"]) >= str(cutoff.date())):
            continue
        compared.add(stamp)
        if Decimal(str(items[stamp])) != Decimal(str(r["unit_nav"])):
            conflicts.add(stamp)
    return {
        "status": "CONFLICT" if conflicts else "MATCHED_SAMPLE" if compared else "NO_COMMON_DAY",
        "compared": sorted(compared),
        "conflicts": sorted(conflicts),
        "unmatched": sorted(items.keys() - compared),
    }


def research_changes(rows):
    groups = defaultdict(dict)
    for r in rows:
        if r.get("institution_id"):
            for year, v in r.get("eps_by_year", {}).items():
                try:
                    value = number(v)
                except ValueError:
                    continue
                key = r["symbol"], year, r["institution_id"]
                groups[key].setdefault(r["published_date"], set()).add(value)
    out = []
    for (symbol, year, agency), points in groups.items():
        days = sorted(points, reverse=True)
        if len(days) > 1 and all(len(points[d]) == 1 for d in days[:2]):
            old, new = [next(iter(points[d])) for d in (days[1], days[0])]
            out.append(
                {
                    "symbol": symbol,
                    "forecast_year": year,
                    "institution_id": agency,
                    "previous": old,
                    "latest": new,
                    "previous_date": days[1],
                    "latest_date": days[0],
                }
            )
    return out


def breadth(series, universe):
    """分母为实际匹配数，另列全名单及未匹配者，禁止把停牌或缺报价算作平盘。"""
    days = defaultdict(dict)
    for r in series:
        if r["symbol"] in universe and r.get("CHANGE_RATE") is not None:
            days[r["trade_date"]][r["symbol"]] = number(r["CHANGE_RATE"])
    out = []
    for d in sorted(days, reverse=True)[:5]:
        by_symbol = days[d]
        values = list(by_symbol.values())
        out.append(
            {
                "trade_date": d,
                "universe": len(universe),
                "matched": len(values),
                "missing": sorted(set(universe) - by_symbol.keys()),
                "up": sum(v > 0 for v in values),
                "flat": values.count(0),
                "down": sum(v < 0 for v in values),
            }
        )
    return out


def summarize(code, exposure, samples, cutoff):
    def get(key):
        return samples.get(key, {}).get("rows", [])

    stocks = [r["symbol"] for r in exposure["watch"]]
    coverage = {}
    for stock in stocks:
        indexes = {}
        for key, sample in samples.items():
            matches = [
                i
                for i, row in enumerate(sample["rows"])
                if row.get("symbol") == stock
                or row.get("security", "").split(".")[0] == stock
                or row.get("symbol") == "us" + stock + ".OQ"
            ]
            if matches:
                indexes[key] = matches
        coverage[stock] = indexes
    result = {
        "eps_comparisons": research_changes(
            [r for k in samples if k.startswith("report_") for r in get(k) if r["timing"] == "CANDIDATE"]
        )
    }
    result["company_row_indexes"] = coverage
    result["unavailable_or_empty"] = {
        k: s.get("status", "UNKNOWN") for k, s in samples.items() if s.get("status") != "SAMPLE"
    }
    result["missing_company_channels"] = {}
    for stock, indexes in coverage.items():
        expected = (
            ("us_financials", "us_issuers", "price_us" + stock + ".OQ", "news_" + stock)
            if code == "017437"
            else (
                "notices",
                "survey",
                "earnings",
                "cashflow",
                "balance",
                "valuation",
                "daily",
                "moneyflow",
                "report_" + stock,
            )
        )
        absent = [k for k in expected if k not in indexes and k + "_" + stock not in indexes]
        if absent:
            result["missing_company_channels"][stock] = absent
    values = get("valuation")
    if code == "017437":
        last = completed_us_day(cutoff)
        result["last_allowed_us_date"] = str(last) if last else None
        if not last:
            result["us_calendar_status"] = "REVIEW_REQUIRED"
        result["latest_real_yield_date"] = max(
            (r["trade_date"] for key in ("real_yield", "previous_yield") for r in get(key)), default=None
        )
        result["quote_basis"] = "UNADJUSTED_CLOSE_CHANGE_REVIEW_CORPORATE_ACTIONS"
        reference = get("price_us.NDX")
        sessions = [r["trade_date"] for r in reference]
        values = []
        for stock in stocks:
            close = {r["trade_date"]: r["close"] for r in get("price_us" + stock + ".OQ")}
            for prev, current in zip(sessions, sessions[1:], strict=False):
                if prev in close and current in close:
                    values.append(
                        {
                            "trade_date": current,
                            "symbol": stock,
                            "CHANGE_RATE": (close[current] / close[prev] - 1) * 100,
                        }
                    )
        fx = {r["trade_date"]: r["usd_cny"] for r in get("fx")}
        result["ndx_fx_alignment"] = [
            {"trade_date": r["trade_date"], "ndx_close": r["close"], "usd_cny": fx.get(r["trade_date"])}
            for r in reference[-6:]
        ]
    else:
        ranks = {}
        for stock in stocks:
            points = sorted(
                (r["trade_date"], number(r["PE_TTM"]))
                for r in values
                if r["symbol"] == stock and r.get("PE_TTM") is not None and r["PE_TTM"] > 0
            )
            if len(points) >= 5:
                ranks[stock] = {
                    "from": points[0][0],
                    "through": points[-1][0],
                    "n": len(points),
                    "positive_pe_percentile": 100 * sum(p <= points[-1][1] for _, p in points) / len(points),
                }
        result["valuation_sample"] = ranks
        turnover = get("daily")
        flows = get("moneyflow")
        if turnover:
            total = sum(r["amount_1000_cny"] for r in turnover)
            result["watch_turnover"] = {
                "trade_date": turnover[0]["trade_date"],
                "matched": len(turnover),
                "total_1000_cny": total,
                "largest_share": max(r["amount_1000_cny"] for r in turnover) / total if total else None,
            }
        if flows:
            result["watch_classified_flow"] = {
                "trade_date": flows[0]["trade_date"],
                "matched": len(flows),
                "net_10k_cny": sum(r["net_mf_amount_10k_cny"] for r in flows),
                "scope": "WATCH_ONLY_NOT_SECTOR_OR_SUBSCRIPTIONS",
            }
    result["watch_breadth"] = breadth(values, stocks)
    if code == "008888":
        members = get("constituents")
        result["index_breadth"] = breadth(
            [r for r in values if members and r["trade_date"] == members[0]["as_of"]], [r["symbol"] for r in members]
        )
        nav = {r["trade_date"]: r["unit_nav"] for r in get("etf_nav")}
        result["premium_pct"] = {
            r["trade_date"]: round(100 * (r["close"] / nav[r["trade_date"]] - 1), 5)
            for r in get("etf_close")
            if nav.get(r["trade_date"], 0) > 0
        }
        result["share_change_10k"] = {}
        for key in (k for k in samples if k.startswith("size_")):
            series = sorted(get(key), key=lambda r: r["trade_date"])
            if len(series) >= 2:
                result["share_change_10k"][key[5:]] = {
                    "from": series[-2]["trade_date"],
                    "to": series[-1]["trade_date"],
                    "change": round(series[-1]["shares_10k"] - series[-2]["shares_10k"], 4),
                }
    return result
