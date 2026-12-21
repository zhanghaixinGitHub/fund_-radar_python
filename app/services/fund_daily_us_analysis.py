"""017437 披露持仓的美元价格贡献。只读公开原件，不推算基金实际净值。"""

import json
import re
from collections import defaultdict
from datetime import date, timedelta
from decimal import Decimal
from urllib.parse import unquote, urlsplit

from app.services.direction_1d_protocol import ZONE
from app.services.fund_daily_evidence import (
    _original_path,
    _public_source,
    _raw_bytes,
    reject_directory_evidence,
    validate_reading_evidence,
)
from app.services.fund_daily_market_clock import latest_us_close
from app.services.fund_daily_quality import _instant, _positive, _row, _symbol, _us_price

# 找不到原件可以补查。介质故障等其他 OSError 留给调用方停写。
_SOURCE_ERRORS = (ValueError, TypeError, AttributeError, KeyError, IndexError, ArithmeticError, FileNotFoundError)
_ZERO = Decimal(0)


def _fmt(value):
    rounded = round(value, 6)
    return format((rounded if rounded or not value else value).normalize(), "f")


def _verify(data, doc, cutoff):
    validate_reading_evidence(data, [{"kind": "DOCUMENT", "ref": doc["id"]}], cutoff)


def _daily_quotes(documents):
    rows = defaultdict(list)
    for doc in documents:
        if doc.get("kind") != "MARKET_DATA":
            continue
        try:
            body = _row(doc)
            if "close" in body and body.get("symbol"):
                rows[_symbol(body["symbol"]), body.get("trade_date")].append(doc)
        except _SOURCE_ERRORS:
            # 非个股资料不参与贡献。实际采用的正式报价另用 source_ref 强制核实。
            continue
    return rows


def _price(data, doc, cutoff, session, symbol, quote=None):
    _us_price(doc, cutoff, expected_close=session, security=symbol, quote=quote)
    body = _row(doc)
    if body.get("session", "REGULAR_CLOSE") != "REGULAR_CLOSE":
        raise ValueError("DAILY_US_WRONG_SESSION")
    _verify(data, doc, cutoff)
    return Decimal(str(body["close"]))


def _previous(data, doc, rows, cutoff, prior_session, symbol):
    """先查相邻交易日已冻结的独立原件，或重放同一份已验证的多日日线。"""
    day = str(prior_session.date())
    candidates = rows.get((symbol, day), [])
    if candidates:
        values = {_price(data, d, cutoff, prior_session, symbol) for d in candidates}
        if len(values) != 1:
            raise ValueError("DAILY_US_PREVIOUS_CONFLICT")
        return values.pop(), candidates[0]["id"]
    if urlsplit(doc["url"]).hostname == "web.ifzq.gtimg.cn":
        from app.integrations.fund_pilot_markets import prices

        original = _raw_bytes(*_original_path(doc))
        body = _row(doc)
        history = prices(original, body["symbol"], cutoff)
        for record in history:
            if record["trade_date"] == day and record["currency"] == "USD" and _positive(record["close"]):
                return Decimal(str(record["close"])), doc["id"]
    return None, None


def _event(data, docs, action, row, session, cutoff):
    if not action:
        return None
    kind = action["kind"]
    if kind not in {"SPLIT", "DIVIDEND", "OTHER"} or action["ex_date"] != str(session.date()):
        raise ValueError("DAILY_US_ACTION_NOT_APPLICABLE")
    doc = docs[action["source_ref"]]
    if (doc["kind"] in {"MARKET_DATA", "FX_REFERENCE_DATA", "US_INTRADAY"}
            or row["code"] not in doc.get("codes", [])):
        raise ValueError("DAILY_US_ACTION_WRONG_COMPANY")
    _verify(data, doc, cutoff)
    # 不能只把同一家公司的一份任意公告附在人工填报的除息或拆股标签下。
    body = _row(doc)
    if (body.get("kind") != kind or body.get("ex_date") != action["ex_date"]
            or body.get("symbol") != row["code"] or json.loads(_raw_bytes(*_original_path(doc))) != body):
        raise ValueError("DAILY_US_ACTION_EVIDENCE_REQUIRED")
    return {"kind": kind, "ex_date": action["ex_date"], "source_ref": doc["id"]}


def _holding(data, docs, rows, item, action, cutoff, session, prior):
    security = item["code"]
    symbol = _symbol(security)
    quote = item.get("quote") or {}
    weight = Decimal(str(item["weight_pct"]))
    result = {"code": security, "weight_pct": _fmt(weight), "source_ref": None, "previous_source_ref": None,
              "close": None, "previous_close": None, "price_change_pct": None, "price_contribution_pp": None,
              "corporate_action": None, "gaps": []}

    def skip(issue):
        result["status"] = "LIMITED"
        result["gaps"].append(issue)
        return result, None

    if not quote:
        return skip("US_CLOSE_MISSING")
    try:
        current_doc = docs[quote["source_ref"]]
        current = _price(data, current_doc, cutoff, session, symbol, quote)
        for other in rows.get((symbol, str(session.date())), []):
            if other != current_doc and _price(data, other, cutoff, session, symbol) != current:
                return skip("US_CLOSE_CONFLICT")
        result.update(close=_fmt(current), source_ref=current_doc["id"], closed_at=session.isoformat(),
                      public_at=current_doc.get("published_at") or current_doc["available_at"])
    except _SOURCE_ERRORS:
        return skip("US_CLOSE_UNVERIFIED")
    try:
        result["corporate_action"] = _event(data, docs, action, result, session, cutoff)
        if action and action["kind"] != "DIVIDEND":
            return skip("US_ACTION_ADJUSTMENT_REQUIRED")
        if quote.get("split_factor") not in (None, 1, "1") or quote.get("corporate_action") and not action:
            return skip("US_ACTION_ADJUSTMENT_REQUIRED")
    except _SOURCE_ERRORS:
        return skip("US_ACTION_UNVERIFIED")
    try:
        previous, ref = _previous(data, current_doc, rows, cutoff, prior, symbol)
        if previous is None:
            return skip("US_PREVIOUS_CLOSE_MISSING")
        if quote.get("previous_close") is not None and Decimal(str(quote["previous_close"])) != previous:
            return skip("US_PREVIOUS_CLOSE_CONFLICT")
        change = (current / previous - 1) * 100
        if quote.get("change_pct") is not None:
            reported = Decimal(str(quote["change_pct"]))
            if not reported.is_finite() or abs(reported - change) > Decimal("0.005"):
                return skip("US_CHANGE_CONFLICT")
        contribution = weight * change / 100
        result.update(previous_close=_fmt(previous), previous_source_ref=ref, price_change_pct=_fmt(change),
                      price_contribution_pp=_fmt(contribution), status="PRICE_ONLY")
        return result, contribution
    except _SOURCE_ERRORS:
        return skip("US_PREVIOUS_CLOSE_UNVERIFIED")


def _minute(raw, symbol, stamp, public, session):
    """分钟线时间戳指向区间起点，只有整个区间结束后才可以用其收盘值。"""
    if raw["chart"]["error"] is not None:
        raise ValueError("DAILY_US_CHART_ERROR")
    chart, = raw["chart"]["result"]
    meta = chart["meta"]
    expected = ("^NDX", "INDEX") if symbol == "NDX.US" else (_symbol(symbol), "EQUITY")
    duration = {"1m": 1, "2m": 2, "5m": 5, "15m": 15, "30m": 30}[meta["dataGranularity"]]
    end = stamp + timedelta(minutes=duration)
    if ((meta["symbol"], meta["instrumentType"]) != expected or meta["currency"] != "USD"
            or meta.get("exchangeTimezoneName", "America/New_York") != "America/New_York"
            or end > public or end >= session or stamp.second or stamp.microsecond
            or (stamp - session.replace(hour=9, minute=30)) % timedelta(minutes=duration)):
        raise ValueError("DAILY_US_CHART_MISMATCH")
    values, = chart["indicators"]["quote"]
    matches = [price for instant, price in zip(chart["timestamp"], values["close"], strict=True)
               if instant == stamp.timestamp()]
    price, = matches
    return price


def _snapshot(source, symbols, cutoff, session):
    host = _public_source(source, "017437", cutoff)
    symbol = source["symbol"]
    stamp = _instant(source["quote_at"])
    public = _instant(source.get("published_at") or source.get("available_at"))
    opened = session.replace(hour=9, minute=30)
    if (symbol not in symbols or not opened <= stamp < session or not stamp <= public <= cutoff
            or source.get("currency", "USD") != "USD"
            or source.get("session", "REGULAR_INTRADAY") != "REGULAR_INTRADAY"):
        raise ValueError("DAILY_US_INTRADAY_SESSION")
    path, sha = _original_path(source)
    raw = json.loads(_raw_bytes(path, sha))
    reject_directory_evidence(raw)
    if host in {"query1.finance.yahoo.com", "query2.finance.yahoo.com"}:
        # 历史分钟线自身没有首次公开时间，必须能证明原始响应在截点前已取得。
        seen = _instant(source["available_at"])
        expected = "^NDX" if symbol == "NDX.US" else _symbol(symbol)
        if (not public <= seen <= cutoff or unquote(urlsplit(source["url"]).path).rstrip("/")
                != "/v8/finance/chart/" + expected):
            raise ValueError("DAILY_US_CHART_NOT_AVAILABLE")
        price = _minute(raw, symbol, stamp, public, session)
    else:
        # 单笔原件应为扁平行情。不能给目录、搜索页或加工过的观察表外套几个行情字段。
        if (any(isinstance(v, (list, dict)) for v in raw.values())
                or raw["session"] != "REGULAR_INTRADAY" or raw["symbol"] != symbol or raw["currency"] != "USD"
                or raw.get("marketState", "REGULAR") != "REGULAR"
                or raw.get("instrumentType") not in (None, "INDEX" if symbol == "NDX.US" else "EQUITY")
                or _instant(raw["quote_at"]) != stamp or _instant(raw["published_at"]) != public):
            raise ValueError("DAILY_US_INTRADAY_ORIGINAL_MISMATCH")
        price = raw["price"]
    if not _positive(price) or "price" in source and Decimal(str(source["price"])) != Decimal(str(price)):
        raise ValueError("DAILY_US_INTRADAY_PRICE_INVALID")
    return {"symbol": symbol, "quote_at": stamp.isoformat(), "public_at": public.isoformat(),
            "price": _fmt(Decimal(str(price))), "currency": "USD", "raw_sha256": sha}


def _auxiliary(sources, symbols, cutoff, session, results):
    accepted = {}
    for source in sources:
        try:
            point = _snapshot(source, symbols, cutoff, session)
            key = point["symbol"], _instant(point["quote_at"])
            if key in accepted and (not accepted[key] or accepted[key]["price"] != point["price"]):
                accepted[key] = None
            else:
                accepted[key] = point
        except _SOURCE_ERRORS:
            continue
    rows = [row for row in accepted.values() if row]
    rejected = len(sources) - len(rows)
    for row in rows:
        close = results.get(row["symbol"])
        if close:
            row["close_vs_snapshot_pct"] = _fmt((Decimal(close) / Decimal(row["price"]) - 1) * 100)
    return {"status": "AUXILIARY_ONLY" if rows else "EXCLUDED" if rejected else "NOT_PROVIDED",
            "points": rows, "excluded_count": rejected, "eligible_for_official_close": False}


def analyze(data, cutoff, *, analysis=None):
    """披露权重不重新归一化。缺价权重单独列示，不把缺失补成零涨跌。"""
    if data["fund_code"] != "017437" or _instant(data["information_cutoff"]) != cutoff:
        raise ValueError("DAILY_US_ANALYSIS_IDENTITY")
    extra = analysis if analysis is not None else data.get("daily_analysis_inputs") or {}
    session = latest_us_close(cutoff)
    prior = latest_us_close(session - timedelta(seconds=1))
    docs = {doc["id"]: doc for doc in data["documents"]}
    daily = _daily_quotes(data["documents"])
    actions = extra.get("corporate_actions") or {}
    report = data.get("report") or {}
    today = cutoff.astimezone(ZONE).date()
    as_of = date.fromisoformat(report["endDate"])
    if not as_of <= date.fromisoformat(report["publishedDate"]) <= today:
        raise ValueError("DAILY_US_REPORT_DATE_INVALID")
    holdings, weights, gaps = [], {}, set()
    priced = covered = total = _ZERO
    for item in data.get("companies", []):
        code = item["code"]
        if (not re.fullmatch(r"[A-Z]{1,6}\.US", code) or code in weights or not _positive(item.get("weight_pct"))
                or code in {"NDX.US", "QQQ.US"}):
            raise ValueError("DAILY_US_HOLDING_INVALID")
        weight = weights[code] = Decimal(str(item["weight_pct"]))
        row, contribution = _holding(data, docs, daily, item, actions.get(code), cutoff, session, prior)
        holdings.append(row)
        gaps.update(row["gaps"])
        if row["close"] is not None:
            priced += weight
        if contribution is not None:
            total += contribution
            covered += weight
    disclosed = sum(weights.values(), _ZERO)
    if not 0 < disclosed <= 100 or not set(actions) <= weights.keys():
        raise ValueError("DAILY_US_DISCLOSURE_INVALID")
    points = extra.get("intraday") or []
    if not isinstance(points, list):
        points = [None]
    comparisons = {row["code"]: row["close"] for row in holdings}
    if any(isinstance(p, dict) and p.get("symbol") == "NDX.US" for p in points):
        try:
            values = {_price(data, d, cutoff, session, "NDX") for d in daily["NDX", str(session.date())]}
            if len(values) == 1:
                comparisons["NDX.US"] = _fmt(values.pop())
        except _SOURCE_ERRORS:
            pass  # 指数的正式验收由第一阶段独立执行。这里不以盘中报价替代收盘。
    intraday = _auxiliary(points, set(weights) | {"NDX.US"}, cutoff, session, comparisons)
    return {
        "session_close": session.isoformat(), "previous_session_close": prior.isoformat(),
        "holding_as_of": str(as_of), "report_age_days": (today - as_of).days,
        "disclosed_pct": _fmt(disclosed), "uncovered_pct": _fmt(100 - disclosed), "priced_pct": _fmt(priced),
        "top_three_pct": _fmt(sum(sorted(weights.values(), reverse=True)[:3])),
        "contribution_coverage_pct": _fmt(covered), "price_contribution_pp": _fmt(total) if covered else None,
        "holdings": holdings, "gaps": sorted(gaps), "intraday": intraday,
        "basis": "仅按披露权重估计美元价格贡献，单位为百分点。未覆盖部分未估算。扣费、汇率、"
                 "现金分红和拆股等须另核，不能当作基金实际收益或实时仓位。",
    }
