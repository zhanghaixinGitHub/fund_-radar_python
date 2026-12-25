"""008888 官网行情仅在本机验原件。审阅人按证据短编号使用派生结论。"""

import json
from copy import deepcopy
from datetime import date, datetime
from decimal import Decimal

from app.integrations.fund_008888_public_quotes import SOURCES
from app.services.direction_1d_protocol import canonical, digest
from app.services.fund_008888_sandbox_identity import require

ETF = "159995.SZ"
NOTE = "官网行情由本机程序核验原件。审阅人只收到各编号的区间和相对表现，不得声称读过原始报价或推算精确值。"


def bindings(data, evidence):
    """调用前已经按原件核验阅读范围。只给官网记录加绑定，不改旧批次的格式和版本。"""
    from app.services.fund_008888_quotes import URL

    docs = {d["id"]: d for d in data["documents"]}
    refs = {item["ref"] for item in evidence.values()}
    require(all(row["source_ref"] in refs for row in data["market"].values()), "QUOTE_MISSING")
    result = {}
    for key, item in evidence.items():
        ref = item["ref"]
        if not ref.startswith("reference-quote:") or ref.split(":")[1] not in SOURCES:
            continue
        doc = docs[ref]
        if doc.get("url") == URL:
            continue
        require(item["start"] == 0 and doc["body"] == item["text"] and doc.get("receipt"), "QUOTE_BINDING")
        result[key] = dict(receipt=doc["receipt"], evidence_hash=digest(item))
    return dict(official_quotes=result, quote_scope=NOTE) if result else {}


def _band(value):
    if value is None:
        return None
    x = Decimal(str(value))
    require(x.is_finite(), "QUOTE_CHANGE")
    if not x:
        return "持平"
    level = "不足1%" if abs(x) < 1 else "1%至不足3%" if abs(x) < 3 else "至少3%"
    return ("上涨" if x > 0 else "下跌") + level


def _checked(context, links):
    from app.services import fund_008888_free_close as free

    quotes = {}
    for key, link in links.items():
        evidence = context["evidence"][key]
        receipt, raw = free.original(link["receipt"])
        symbol, day = receipt["symbol"], receipt["day"]
        row = free.public.parse(free.request(symbol, day), raw)
        require(link["evidence_hash"] == digest(evidence) and digest(receipt) == link["receipt"]
                and evidence["ref"] == f"reference-quote:{symbol}:{receipt['sha256']}"
                and evidence["kind"] == "MARKET_DATA" and evidence["start"] == 0
                and datetime.fromisoformat(receipt["received_at"]) <= datetime.fromisoformat(context["cutoff"])
                and canonical(row) == evidence["text"] and (day, symbol) not in quotes, "QUOTE_CHANGED")
        quotes[day, symbol] = key, row, receipt["previous"]
    return quotes


def market_summary(market):
    """仅用于输出副本，业务核算和签收继续用本地全精度值。"""
    row = market.get("etf") or {}
    if not {"pre_close_basis", "pct_precision"}.intersection(row):
        return market
    require(row["ts_code"] == ETF and "pre_close_basis" in row and "pct_precision" in row
            and date.fromisoformat(row["trade_date"]).isoformat() == market["trade_day"],
            "QUOTE_MARKET")
    periods = {n: dict(base=p["base"], through=p["through"], change=_band(p["return_pct"]))
               for n, p in market.get("etf_periods", {}).items()}
    return dict(market, etf=dict(code=ETF, change=_band(row["pct_chg"])), etf_periods=periods)


def rolling_summary(window):
    """短查、汇总只输出官网场内价的变化范围，不修改本地精确结果。"""
    if window.get("etf_source") != "SZSE":
        return window
    return dict(window, return_pct=_band(window.get("return_pct")), drawdown_pct=_band(window.get("drawdown_pct")),
                etf_daily_pct=[_band(x) for x in window["etf_daily_pct"]])


def _etf(public, quotes):
    days = {d for (day, symbol), (_, _, prior) in quotes.items() if symbol == ETF for d in (day, prior)}
    if not days:
        return
    comparisons = public.get("comparisons", {})
    market = comparisons.get("market", {})
    if market.get("etf") and (market["trade_day"], ETF) in quotes:
        ref, row, _ = quotes[market["trade_day"], ETF]
        require(canonical(row) == canonical(market["etf"]), "QUOTE_MARKET")
        comparisons["market"] = market_summary(market)
        comparisons["market"]["etf"]["ref"] = ref
    five = comparisons.get("five_day", {})
    if five.get("etf_daily_pct"):
        # 当期官网资料只展示变化范围。同一序列的早几日可能不在本批两份价格摘录中。
        five["etf_daily_pct"] = [_band(x) for _, x in zip(five["daily"], five["etf_daily_pct"], strict=True)]
    signals = public.get("signals", {})
    for row in signals.get("market", []):
        if row[0] in days:
            row[1] = _band(row[1])
    for field in ("change_5d_pct", "drawdown_5d_pct"):
        if field in signals:
            signals[field] = _band(signals[field])
    for section, field in ((signals, "premium_pct"), (comparisons.get("valuation", {}), "etf_premium_pct")):
        if field in section:
            section.pop(field)
    target = public.get("target_prices", {})
    for row in target.get("rows", []):
        if row[0] in days:
            row[1] = row[3] = "仅本地核验"
    for values in target.get("changes", {}).values():
        values["close_pct"] = _band(values["close_pct"])


def _no_copies(value, quotes):
    """拦截将来误加的行情副本，包括只复制旧版六列的情况。"""
    if isinstance(value, dict):
        if value.get("ts_code") in SOURCES and "trade_date" in value:
            require((date.fromisoformat(value["trade_date"]).isoformat(), value["ts_code"]) not in quotes,
                    "QUOTE_COPY")
        for child in value.values():
            _no_copies(child, quotes)
    elif isinstance(value, (list, tuple)):
        for child in value:
            _no_copies(child, quotes)
    elif isinstance(value, str) and '"ts_code"' in value and value.lstrip().startswith("{"):
        _no_copies(json.loads(value), quotes)


def project(context, public):
    links = public.pop("official_quotes", {})
    marked = {k for k, item in context["evidence"].items()
              if item["kind"] == "MARKET_DATA" and '"pre_close_basis"' in item["text"]}
    require(marked == set(links) and context.get("quote_scope") == (NOTE if links else None), "QUOTE_MISSING")
    if not links:
        require("pre_close_basis" not in canonical(public.get("comparisons", {}).get("market", {})), "QUOTE_MISSING")
        return public
    quotes = _checked(context, links)
    public = deepcopy(public)
    for (day, symbol), (key, row, _) in quotes.items():
        text = f"{day} {_band(row['pct_chg'])}"
        if symbol != "000300.SH" and (day, "000300.SH") in quotes:
            change = row["pct_chg"] - quotes[day, "000300.SH"][1]["pct_chg"]
            text += "，" + ("强于" if change > 0 else "弱于" if change < 0 else "持平于") + "沪深300"
        public["evidence"][key].update(title=f"{SOURCES[symbol][2]}（{symbol}）", text=text)
    _etf(public, quotes)
    require("pre_close_basis" not in canonical(public), "QUOTE_COPY")
    _no_copies(public, quotes)
    return public
