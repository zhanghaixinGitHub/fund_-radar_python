"""F03 在已逐条核原件的境内事实之上计算。金额、比率和收益计算全部使用十进制。"""

import re
import unicodedata
from datetime import date
from decimal import Decimal, InvalidOperation

from app.services.direction_1d_protocol import ZONE, calendar
from app.services.fund_daily_allocation import HORIZONS, _exposure, _period, _scenarios
from app.services.fund_daily_chip_risk import STAGES, aligned_risk
from app.services.fund_evidence_index import day, stamp

INDICES = ("000300.SH", "000905.SH", "000171.SH", "CBA00203")
T_CLASS = {"002112": "031931", "008888": "033193"}
PRODUCTS = {"002112": "德邦鑫星价值灵活配置混合型证券投资基金",
            "008888": "华夏国证半导体芯片交易型开放式指数证券投资基金发起式联接基金"}


def check(condition, name):
    if not condition:
        raise ValueError("F03_" + name)


def num(value, *, minimum=None, maximum=None):
    try:
        n = Decimal(str(value))
    except InvalidOperation:
        raise ValueError("F03_NUMBER") from None
    check(n.is_finite() and (minimum is None or minimum <= n) and (maximum is None or n <= maximum), "NUMBER")
    return n


def positive(value):
    n = num(value)
    check(n > 0, "POSITIVE")
    return n


def pct(value):
    return f"{value:.6f}"


def _compact(text):
    return re.sub(r"[\s\u200b\ufeff]+", "", unicodedata.normalize("NFKC", text)).upper()


def _share_labels(code, text):
    labels = set(re.findall(r"(?<![A-Z])([A-Z])(?=类|(?:基金)?份额)", text))
    for number in re.findall(r"(?<!\d)\d{6}(?!\d)", text):
        labels.add("C" if number == code else "T" if number == T_CLASS[code] else "OTHER")
    return labels


def _product_scope(code, body, clause):
    quote = clause.get("scope_quote")
    if not isinstance(quote, str) or not quote.strip() or quote not in body:
        return False
    scope, text = _compact(quote), _compact(clause["text"])
    # 单独摘用公告的产品名、别段的适用对象或某一类份额，均不能证明该条款适用于全体。
    if _share_labels(code, scope) or _share_labels(code, text) or not re.search(
        r"(?:全部|全部类别的?|所有|各类|所有类别的?|各类别的?)(?:基金)?份额|全体(?:基金)?份额持有人|"
        r"基金整体|产品整体|基金层面|全基金适用", scope
    ):
        return False
    sentences = re.split(r"[。!?;]", _compact(body))
    for i, sentence in enumerate(sentences):
        if scope not in sentence or _share_labels(code, sentence) or re.search(r"不适用|不包括|除外|不含", sentence):
            continue
        if text in sentence:
            return True
        if (sentence.endswith(scope) and i + 1 < len(sentences) and sentences[i + 1].startswith(text)
                and not _share_labels(code, sentences[i + 1])):
            return True
        if (sentence.startswith(scope) and i > 0 and sentences[i - 1].endswith(text)
                and not _share_labels(code, sentences[i - 1])):
            return True
    return False


def notices(code, rows, as_of):
    """按条款分别处理份额和产品。更正须先确定覆盖范围，不按标题推演。"""
    unique = {}
    for item in rows:
        check(item["product"] == PRODUCTS[code] and item["event_id"], "NOTICE_PRODUCT")
        for clause in item["clauses"]:
            text, share, scope = clause["text"], clause.get("share"), clause["scope"]
            check(text.strip() and text in item["body"], "NOTICE_ORIGINAL")
            if scope == "PRODUCT":
                check(share is None and _product_scope(code, item["body"], clause), "PRODUCT_CLAUSE")
                applies = True
            else:
                check(scope == "SHARE" and share in {code, T_CLASS[code]}
                      and _share_labels(code, _compact(text)) == {"T" if share == T_CLASS[code] else "C"},
                      "NOTICE_SHARE")
                applies = share == code
            key = (item["event_id"], scope, share, clause["id"])
            effective = day(clause["effective"]) if clause.get("effective") else None
            current = dict(event_id=key[0], scope=scope, share=share, text=text, effective=effective,
                           affects_c=applies, effective_for_c=bool(applies and effective and effective <= as_of))
            old = unique.setdefault(key, {**current, "refs": []})
            check(all(old[k] == v for k, v in current.items()), "NOTICE_CONFLICT")
            if item.get("ref") and item["ref"] not in old["refs"]:
                old["refs"].append(item["ref"])
    return list(unique.values())


def _curve(series, code, basis, days, gaps, name):
    if series is None:
        gaps.add(name)
        return {}, list(days)
    check(series["code"] == code and series["basis"] == basis, "SERIES_BASIS")
    values = {}
    for point in series["points"]:
        d = day(point["date"])
        check(d in days and d not in values, "SERIES_DAY")
        values[d] = positive(point["value"])
    missing = [d for d in days if d not in values]
    if missing:
        gaps.add(name)
    return values, missing


def _price(row, symbol, last):
    if not row or row.get("status") != "TRADED" or row.get("date") != last:
        return None
    check(row["code"] == symbol and row["session"] == "REGULAR_CLOSE", "QUOTE_IDENTITY")
    return 100 * (positive(row["close"]) / positive(row["previous_close"]) - 1)


def _exchange(data, last):
    """逐只核对收盘、前收、涨跌和成交额。行情回执不证明仍持有、权重或可交易。"""
    from app.services.fund_002112_quotes import SYMBOLS

    result = {}
    for symbol, row in data["exchange_quotes"].items():
        check(symbol in SYMBOLS and row["ts_code"] == symbol and row["trade_date"] == last.replace("-", "")
              and row.get("ref") and row.get("published_at"), "EXCHANGE_IDENTITY")
        closed, prior = positive(row["close"]), positive(row["pre_close"])
        amount, change = num(row["amount"], minimum=0), num(row["pct_chg"])
        check(abs(100 * (closed / prior - 1) - change) <= Decimal("0.0002"), "EXCHANGE_RETURN")
        result[symbol] = dict(code=symbol, date=last, close=str(closed), previous_close=str(prior),
                              change_pct=str(change), turnover=str(amount), session="REGULAR_CLOSE",
                              status="TRADED" if amount > 0 else "REVIEW", ref=row["ref"],
                              published_at=row["published_at"])
    return result


def _value(data, days, gaps, ends):
    result = {"index_missing": {}, "peers": {}, "securities": []}
    last = days[-1]
    prices = dict(data.get("quotes") or {})
    if data.get("exchange_quotes"):
        quotes = _exchange(data, last)
        check(not prices.keys() & quotes.keys(), "DUPLICATE_QUOTE")
        prices.update(quotes)
        result["observed_quotes"] = {
            key: dict(change_pct=row["change_pct"], turnover_thousand_cny=row["turnover"], status=row["status"])
            for key, row in quotes.items()
        }
    for code in INDICES:
        item = data.get("indices", {}).get(code)
        if code == "CBA00203" and (not item or item.get("identity_confirmed") is not True
                                   or not item.get("identity_ref")):
            gaps.add("BOND_INDEX_IDENTITY")
            item = None
        curve, missing = _curve(item, code, "INDEX_CLOSE", days, gaps, "INDEX_" + code)
        result["index_missing"][code] = missing
        result.setdefault("last_points", {})[code] = str(curve[last]) if last in curve else None
    peers = data.get("peer_group", [])
    check(len(set(peers)) == len(peers) and "002112" not in peers, "PEER_GROUP")
    if not peers:
        gaps.add("PEER_GROUP")
    check(data["calendar"].get("month_ends", ends) == ends, "MONTH_END")
    result["month_ends"] = ends
    if not ends:
        gaps.add("MONTH_END_CALENDAR")
    for code in ["002112", *peers]:
        group = "OWN" if code == "002112" else "PEER"
        series = data.get("navs", {}).get(code)
        curve, missing = _curve(series, code, "ADJUSTED_NAV", days, gaps, group + "_NAV")
        if not series or series.get("dividends_verified") is not True:
            gaps.add(group + "_DIVIDENDS")
        result["peers"][code] = dict(missing_dates=missing, month_ends={t: str(curve[t]) if t in curve else None
                                                                       for t in ends})
    assets = data.get("assets")
    if assets:
        total, net, stock, bond, cash = (num(assets[k], minimum=0) for k in ("total", "net", "stock", "bond", "cash"))
        check(0 < net <= total and stock + bond + cash <= total and day(assets["as_of"]) <= last, "ALLOCATION")
        scenarios = _scenarios((total, net, stock, bond, cash))
        result.update(hypothetical=True, asset_date=assets["as_of"], denominator="TOTAL_ASSETS",
                      exposures={k: _exposure(v, total) for k, v in scenarios.items()}, periods={})
        if len(scenarios) < 3:
            gaps.add("ALLOCATION_LIMIT")
        for horizon in HORIZONS:
            assumption = data.get("assumptions", {}).get(horizon)
            if not assumption:
                gaps.add("ALLOCATION_" + horizon)
                continue
            result["periods"][horizon] = _period(assumption, scenarios, total)
        if bond:
            details = data.get("bonds", {})
            if any(details.get(k) is None for k in ("rate_change_bp", "duration", "spread_bp", "liquidity_days")):
                gaps.add("BOND_CREDIT_OR_LIQUIDITY")
            else:
                shock = num(details["rate_change_bp"]) + num(details["spread_bp"])
                result["bond_stress_pp"] = pct(-bond / total * num(details["duration"], minimum=0) * shock / 100)
                result["liquidity_days"] = str(num(details["liquidity_days"], minimum=0))
    else:
        gaps.add("ASSETS")
    if not data.get("positions"):
        gaps.add("HOLDINGS")
    seen = set()
    for position in data.get("positions", []):
        symbol = position["code"]
        check(symbol not in seen, "DUPLICATE_POSITION")
        seen.add(symbol)
        event = position.get("event")
        status, actual, ratio = "HELD", symbol, Decimal(1)
        if event and day(event["effective"]) <= last:
            status = event["type"]
            check(status in {"CONVERTED", "DELISTED", "SUSPENDED"}, "EVENT")
            if status == "CONVERTED":
                actual, ratio = event["successor"], positive(event["ratio"])
                check(actual and actual != symbol, "SUCCESSOR")
            else:
                actual = None
        price = prices.get(actual) if actual else None
        change = _price(price, actual, last)
        if change is None or price.get("turnover") is None or num(price["turnover"], minimum=0) == 0:
            gaps.add("LIQUIDITY_" + symbol)
        result["securities"].append(dict(disclosed=symbol, code=actual, event=status, ratio=str(ratio),
                                         weight_pct=str(num(position["weight_pct"], minimum=0, maximum=100)),
                                         change_pct=pct(change) if change is not None else None,
                                         tradable=bool(change is not None and price.get("turnover")
                                                       and num(price["turnover"]) > 0)))
    check(sum(Decimal(p["weight_pct"]) for p in result["securities"]) <= 100, "WEIGHT_TOTAL")
    return result


def _chip(data, days, gaps):
    last = days[-1]
    chain = data.get("chain") or {}
    result = {"risk": None, "exposure": [], "flow": None}
    fund, missing_nav = _curve(data.get("nav"), "008888", "ADJUSTED_NAV", days, gaps, "NAV")
    bench, missing_bench = _curve(data.get("benchmark"), "008888", "CONTRACT_BENCHMARK", days, gaps, "BENCHMARK")
    result.update(missing_nav=missing_nav, missing_benchmark=missing_bench)
    dividend_ok = (data.get("nav") or {}).get("dividends_verified") is True
    version = (data.get("benchmark") or {}).get("contract_version")
    if not dividend_ok:
        gaps.add("DIVIDENDS")
    if not version:
        gaps.add("CONTRACT_VERSION")
    if dividend_ok and version and not missing_nav and not missing_bench:
        errors = {}
        result["risk"] = aligned_risk(fund, bench, days, errors)
        gaps.update(errors)
    _chip_followup(data, days, chain, result, gaps)
    if not chain or chain.get("target_pct") is None:
        gaps.update({"TARGET_WEIGHT", "BREADTH"})
        return result
    check((chain["fund"], chain["target"], chain["index"]) == ("008888", "159995", "980017")
          and day(chain["fund_as_of"]) == day(chain["etf_as_of"]) <= last, "CHIP_CHAIN")
    target = num(chain["target_pct"], minimum=0, maximum=100)
    direct, underlying = chain["direct"], chain["etf"]
    check(sum(num(x, minimum=0) for x in direct.values() if x is not None) + target <= 100
          and sum(num(x, minimum=0) for x in underlying.values() if x is not None) <= 100, "CHIP_WEIGHTS")
    breadth = dict.fromkeys(("UP", "FLAT", "DOWN"), Decimal(0))
    covered = priced = contribution = Decimal(0)
    for code in sorted(direct.keys() | underlying.keys()):
        if direct.get(code) is None or underlying.get(code) is None:
            gaps.add("UNKNOWN_WEIGHT_" + code)
            result["exposure"].append(dict(code=code, weight_pct=None, contribution_pp=None))
            continue
        own = num(direct[code], minimum=0)
        through = target * num(underlying[code], minimum=0) / 100
        weight = own + through
        covered += weight
        change = _price(data.get("quotes", {}).get(code), code, last)
        if change is None:
            gaps.add("MISSING_CLOSE_" + code)
        else:
            priced += weight
            contribution += change * weight / 100
            breadth["UP" if change > 0 else "DOWN" if change < 0 else "FLAT"] += weight
        result["exposure"].append(dict(code=code, weight_pct=pct(weight), direct_pct=pct(own), via_etf_pct=pct(through),
                                       contribution_pp=pct(change * weight / 100) if change is not None else None))
    check(covered <= 100, "CHIP_WEIGHTS")
    if not priced:
        gaps.add("BREADTH")
    result.update(covered_pct=pct(covered), unpriced_pct=pct(covered - priced), unknown_pct=pct(100 - covered),
                  known_contribution_pp=pct(contribution) if priced else None,
                  breadth_pct={k: pct(v) for k, v in breadth.items()} if priced else None)
    return result


def _chip_followup(data, days, chain, result, gaps):
    """申赎与经营证据独立核对，即使缺少目标基金权重也不能丢掉已核线索。"""
    flow = data.get("flow")
    if flow:
        check(flow["code"] == "159995" and [flow["previous"], flow["date"]] == days[-2:], "FLOW_DATE")
        result["flow"] = dict(share_change_pct=pct(100 * (positive(flow["shares"]) / positive(flow["prior"]) - 1)),
                              hint_only=True, net_cash=None, exchange_price=str(positive(flow["exchange_price"])),
                              unit_nav=str(positive(flow["unit_nav"])))
    else:
        gaps.add("FLOW")
    direct, underlying = chain.get("direct") or {}, chain.get("etf") or {}
    operations = data.get("operations") or {}
    known = direct.keys() | underlying.keys()
    result["operations"] = {}
    if not known:
        gaps.add("OPERATIONS")
        return
    check(operations.keys() <= known, "OPERATIONS_IDENTITY")
    for code in sorted(known):
        if (direct.get(code) is not None and num(direct[code]) == 0
                and underlying.get(code) is not None and num(underlying[code]) == 0):
            continue
        stages = operations.get(code) or {}
        seen = {key: value["ref"] for key, value in stages.items() if key in STAGES and value
                and value.get("ref") and value.get("published_at")
                and value.get("verified") is True and value.get("company") == code}
        result["operations"][code] = dict(confirmed=seen, missing=sorted(STAGES - seen.keys()))
        if result["operations"][code]["missing"]:
            gaps.update({"OPERATIONS", "OPERATIONS_" + code})
    if not result["operations"]:
        gaps.add("OPERATIONS")


def overlap(positions, *, owner_hash, as_of):
    """仅在本人建议的账户上下文中比较已知披露交集，未知权重不填零。"""
    from app.services.fund_evidence_index import hashed

    result = {}
    for row in positions:
        check(row["owner_hash"] == hashed(owner_hash) and stamp(row["checked_at"]) <= stamp(as_of)
              and row["version"] and row["fund_code"] not in result, "OVERLAP_SCOPE")
        if positive(row["shares"]):
            weights = {k: num(v, minimum=0, maximum=100) for k, v in row["weights"].items() if v is not None}
            check(sum(weights.values()) <= 100, "OVERLAP_WEIGHT")
            result[row["fund_code"]] = weights
    check("008888" in result, "OVERLAP_HOLDING")
    primary = result.pop("008888")
    return {code: dict(known_overlap_pct=pct(sum(min(w[k], primary[k]) for k in w.keys() & primary.keys())),
                       primary_unknown_pct=pct(100 - sum(primary.values())),
                       other_unknown_pct=pct(100 - sum(w.values())))
            for code, w in result.items()}


def _groups(data, code):
    """数值来自哪组原件由准备服务核实；组内各行共用该组引用，不能借用别组的引用。"""
    for key, row in (data.get("quotes") or {}).items():
        yield "QUOTE_" + key, row
    for index, row in enumerate(data.get("notices") or ()):
        yield "NOTICE_" + str(index), row
    if code == "002112":
        for name in ("indices", "navs"):
            for key, row in (data.get(name) or {}).items():
                yield name.upper() + "_" + key, row
        for name in ("assets", "bonds"):
            yield name.upper(), data.get(name)
        for row in data.get("positions") or ():
            yield "POSITION_" + row["code"], row
            yield "EVENT_" + row["code"], row.get("event")
    else:
        for name in ("nav", "benchmark", "chain", "flow"):
            yield name.upper(), data.get(name)
        for key, stages in (data.get("operations") or {}).items():
            for stage, row in (stages or {}).items():
                if stage in STAGES:
                    yield "OPERATIONS_" + key + "_" + stage, row


def _calendar_window(value, today):
    sessions, version = calendar()
    covered = [d.isoformat() for d in sessions if d < date.fromisoformat(today)]
    days = [day(d) for d in value["sessions"]]
    check(len(days) >= 2 and len(days) <= len(covered) and int(today[:4]) <= sessions[-1].year
          and covered[-len(days):] == days and value["last_completed"] == days[-1], "CALENDAR")
    # 先按核准日历得出完整自然月的末次开市日，再取本次样本内的日期。
    ends = {d[:7]: d for d in covered if d[:7] < today[:7]}
    return days, [d for d in ends.values() if d >= days[0]], version


def analyze(data, *, cutoff):
    """输入的每组数据由准备服务从已核版本构造。缺失和错误分别返回待核项或抛错。"""
    code = data["fund_code"]
    check(code in T_CLASS and cutoff.tzinfo is not None, "DOMESTIC_SCOPE")
    if code == "002112" and data.get("exchange_quotes"):
        from app.services.fund_002112_quotes import FIRST_CUTOFF

        check(cutoff >= FIRST_CUTOFF, "EXCHANGE_CUTOFF")
    today = cutoff.astimezone(ZONE).date().isoformat()
    days, ends, version = _calendar_window(data["calendar"], today)
    gaps = set()
    refs = set()

    def visit(value):
        if isinstance(value, list):
            for v in value:
                visit(v)
        if isinstance(value, dict):
            if value.get("ref"):
                check(isinstance(value["ref"], str) and value["ref"].strip(), "SOURCE")
                refs.add(value["ref"])
            if value.get("published_at"):
                check(stamp(value["published_at"]) <= stamp(cutoff), "LATE")
            for v in value.values():
                visit(v)

    visit(data)
    for name, row in _groups(data, code):
        if row is not None and (not row.get("ref") or not row.get("published_at")):
            gaps.add("SOURCE_" + name)
    if not refs:
        gaps.add("NO_REFERENCES")
    metrics = _value(data, days, gaps, ends) if code == "002112" else _chip(data, days, gaps)
    metrics["calendar_hash"] = version
    metrics["notices"] = notices(code, data.get("notices", []), today)
    if data.get("notices_checked") is not True:
        gaps.add("NOTICE_CHECK")
    return dict(ready=not gaps, gaps=sorted(gaps), metrics=metrics, evidence_refs=sorted(refs))
