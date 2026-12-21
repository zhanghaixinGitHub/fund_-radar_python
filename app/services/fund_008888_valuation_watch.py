"""008888 跨日只读估值。重新核财报、披露名单和当期收盘原件，不依赖当日人工签收。"""

import re
from datetime import date, datetime, time
from decimal import Decimal
from itertools import pairwise

from app.services import fund_008888_company_evidence as company
from app.services import fund_008888_exposure as exposure
from app.services import fund_008888_rolling_source as source
from app.services import fund_008888_valuation as valuation
from app.services.direction_1d_protocol import ZONE, digest
from app.services.fund_008888_exposure import CODE, ETF, INVALID, Q3, _check


def history_check(book, index, companies, at):
    """只比对本机可见记录。任何新一期、同季多版或缺件均按公司隔离，不宣称已查到今天。"""
    checked, excluded = {}, {}
    for stock in book["top10"]:
        code = stock["code"]
        try:
            current, = [c for c in companies if c.get("stockCode") == code]
            _check(current["stockName"] == stock["name"], "HISTORY_IDENTITY")
            # 复用财报包的期间范围。更早的无关历史不应造成误报，更新的披露不能被裁掉。
            expected = [r["values"] for r in index["sources"][code]["financials"]]
            periods = {r["endDate"] for r in expected}
            _check(len(periods) == len(expected) and min(periods) == valuation.FY and max(periods) == Q3,
                   "HISTORY_PERIOD")
            history = [r for r in current["history"] if r["endDate"] >= valuation.FY]
            by_period = {r["endDate"]: r for r in history}
            _check(len(history) == len(by_period) and by_period.keys() == periods, "HISTORY_CHANGED")
            for row in expected:
                end, public = date.fromisoformat(row["endDate"]), date.fromisoformat(row["publishedDate"])
                _check(end < public < at.astimezone(ZONE).date() and row["sourceUrl"]
                       and by_period[row["endDate"]] == row, "HISTORY_REVISION")
            checked[code] = dict(periods=sorted(periods), sha256=digest(by_period),
                                 latest_published_on=max(r["publishedDate"] for r in history))
        except INVALID:
            excluded[code] = "本机财报与已核索引缺项、重复或版本不符，须复核最新原件"
    return dict(checked_codes=sorted(checked), excluded=excluded, by_code=checked,
                latest_published_on=max((r["latest_published_on"] for r in checked.values()), default=None),
                index_checked_at=index["storage"]["checked_at"], change_check_through=None)


def verified_book(ctx, at):
    """财报索引与两份披露须同版。换季、换股或日历变化后不能沿用旧包。"""
    _check(at.tzinfo is not None and ctx["fund_code"] == CODE and ctx["purpose"] == "ROLLING_RESEARCH_ONLY",
           "VALUATION_SCOPE")
    latest = source.required_session(at)
    sessions, version = source.calendar()
    days = [d.isoformat() for d in sessions if d.isoformat() <= latest][-6:]
    _check(version == ctx["calendar"] and len(days) == 6 and days == ctx["days"] and days[-1] == latest,
           "VALUATION_CALENDAR")
    book, companies = exposure._disclosed(at)
    weights = {s["code"]: s["combined_pct"] for s in book["top10"]}
    roster = dict(as_of=book["as_of"], reports=book["reports"], symbols=[source.chip.TARGET, *weights])
    _check(book["basis"] == "DISCLOSED_ONLY" and book["target"] == ETF and not book["full_portfolio"]
           and book["as_of"] == Q3 and set(book["reports"]) == {CODE, ETF} and roster == ctx["roster"]
           and len(book["top10"]) == len(weights) == 10 and ctx["weights"] == weights
           and sum(map(Decimal, weights.values())) == Decimal(book["covered_pct"]), "VALUATION_BOOK")
    for ref in book["reports"].values():
        exposure._dates(ref["published_on"], ref["received_at"], at)
        _check(Q3 < ref["published_on"] < days[0], "VALUATION_BOOK_DATE")
    index = exposure._local(exposure.ISSUERS)
    _check(digest(index) == exposure.ISSUER_REFS and index["fundCode"] == CODE
           and index["fundReportId"] == book["reports"][CODE]["version"]
           and index["storage"]["read_succeeded"] is True
           and company._time(index["storage"]["checked_at"]) <= at, "VALUATION_INDEX")
    return dict(book, history_check=history_check(book, index, companies, at)), index


def report_pair(index, stock, at):
    """目录仅用来定位年报和季报，报表金额及股数还须由 valuation._facts 从同版原件核对。"""
    code = stock["code"]
    records = index["sources"][code]["financials"]
    annual, = [r for r in records if r["values"]["endDate"] == valuation.FY]
    quarter, = [r for r in records if r["values"]["endDate"] == Q3]
    checked = company._time(index["storage"]["checked_at"])
    _check(checked <= at and annual["id"] != quarter["id"], "FINANCIAL_VERSION")
    for report in (annual, quarter):
        catalog = report["catalog"]
        _check(catalog["url"] == "https://www.cninfo.com.cn/new/hisAnnouncement/query"
               and re.fullmatch("[a-f0-9]{64}", catalog["sha256"])
               and catalog["file"] == "raw/" + catalog["sha256"] + ".json", "FINANCIAL_CATALOG")
        raw = exposure._raw(company.ROOT / catalog["file"], catalog["sha256"], 2_000_000)
        row, = [r for r in raw["announcements"] if r["announcementId"] == report["id"]]
        public = datetime.fromtimestamp(row["announcementTime"] / 1000, ZONE).date().isoformat()
        _check(row["secCode"] == code[:6] and row["secName"] == stock["name"]
               and row["announcementTitle"] == report["title"]
               and report["url"] == report["values"]["sourceUrl"] == company.CNINFO + row["adjunctUrl"]
               and report["values"]["endDate"] < public == report["published"] == report["values"]["publishedDate"],
               "FINANCIAL_IDENTITY")
        for ref in (catalog, report["original"]):
            exposure._dates(public, ref["received_at"], at)
            _check(company._time(ref["received_at"]) <= checked, "FINANCIAL_RECEIPT")
    return annual, quarter


def _series(ctx, window, api, code, at):
    """只走已通过跨日冲突检查的凭据，重新读原件。净值与行情各自绑定授权。"""
    key, days = f"{api}/{code}", ctx["days"]
    _check(key not in window["problems"] and key in window["refs"], "PRICE_MISSING")
    if api == "fund_nav":
        grant = source.grant_at(at, source.NavProvider)
        _check(grant["version"] == ctx["grant"]["version"], "NAV_GRANT")
        ctx = dict(ctx, grant=grant)
    points, ref = source.load(ctx, source.query(api, code, days), at)
    close_time = datetime.combine(date.fromisoformat(days[-1]), time(15), ZONE)
    _check(ref == window["refs"][key] and set(points) == set(days)
           and close_time <= company._time(ref["received_at"]) <= company._time(ref["checked_at"]) <= at,
           "PRICE_RECEIPT")
    field = "nav_date" if api == "fund_nav" else "trade_date"
    _check(all(p["ts_code"] == code and date.fromisoformat(p[field]).isoformat() == day
               for day, p in points.items()), "PRICE_IDENTITY")
    return points, ref


def _close(ctx, window, code, at):
    api = "fund_daily" if code == source.chip.TARGET else "daily"
    rows, ref = _series(ctx, window, api, code, at)
    # 仅六日收盘可直接逐日查断点，更早的股本变更不能由这六日的一致性反推。
    _check(not any(r.get("split") or r.get("corporate_action") for r in rows.values()), "CORPORATE_ACTION")
    for left, right in pairwise(ctx["days"]):
        _check(valuation._number(rows[left]["close"]) == valuation._number(rows[right]["pre_close"]) > 0,
               "POSSIBLE_CORPORATE_ACTION")
    close = valuation._number(rows[ctx["days"][-1]]["close"])
    _check(close > 0, "PRICE_VALUE")
    return close, ref


def _premium(ctx, window, at):
    code, day = source.chip.TARGET, ctx["days"][-1]
    close, quote = _close(ctx, window, code, at)
    navs, ref = _series(ctx, window, "fund_nav", code, at)
    nav = navs[day]
    value = valuation._number(nav["unit_nav"])
    _check(value > 0 and date.fromisoformat(day) <= date.fromisoformat(nav["ann_date"])
           <= company._time(ref["received_at"]).date(), "NAV_TIME")
    return (dict(day=day, close=str(close), nav=str(value), premium_pct=f"{(close / value - 1) * 100:.6f}"),
            dict(quote=quote, nav=ref))


def analyze(ctx, window, at, *, pending_reports=()):
    """仅返回截至 at 可核的估值情景，不写入历史结果，不把观察目录作为估值原件。"""
    brief, details, gaps, sources = {}, {}, [], {}
    result = dict(brief=brief, details=details, gaps=gaps, sources=sources)
    try:
        _check(at.tzinfo is not None and window["scope"] == digest(ctx) and window["days"] == ctx["days"]
               and company._time(window["available_at"]) <= at, "VALUATION_WINDOW")
        at = at.astimezone(ZONE)
        book, index = verified_book(ctx, at)
    except INVALID:
        gaps.append("估值窗口、两层持仓或同版财报索引未核实，暂不沿用旧估值。")
        return result
    history = book["history_check"]
    sources.update(holdings=book["reports"], window=window["scope"], issuers={}, history_check=history,
                   issuer_index=dict(path=str(exposure.ISSUERS), sha256=exposure.ISSUER_REFS,
                                     checked_at=index["storage"]["checked_at"]))
    brief.update(trade_day=ctx["days"][-1], holdings_at=book["as_of"], top10_pct=book["covered_pct"],
                 outside_top10_pct=book["uncovered_pct"], latest_published_on=history["latest_published_on"],
                 index_checked_at=history["index_checked_at"], change_check_through=None)
    try:
        details["etf"], sources["etf"] = _premium(ctx, window, at)
        brief["etf_premium_pct"] = details["etf"]["premium_pct"]
    except INVALID:
        gaps.append("159995 同日场内价或单位净值原件、到件时间待核，未算折溢价。")
    values, missing = [], dict(history["excluded"])
    missing.update({code: "财报更正线索待核" for code in pending_reports})
    for stock in book["top10"]:
        code = stock["code"]
        if code in missing:
            continue
        try:
            close, quote = _close(ctx, window, code, at)
        except INVALID:
            missing[code] = "当日收盘、相邻前收或除权拆股待核"
            continue
        try:
            reports = report_pair(index, stock, at)
            facts, docs = valuation._facts(index, stock, at)
            for report in reports:
                docs[report["values"]["endDate"]].update(
                    id=report["id"], receipt=report["original"]["request_hash"],
                    catalog_sha256=report["catalog"]["sha256"], catalog_received_at=report["catalog"]["received_at"])
            values.append(valuation._value(facts, stock, close))
            sources["issuers"][code] = dict(close=quote, reports=docs)
        except INVALID:
            missing[code] = "同版年报、季报、股数或原件到件时间待核"
    details.update(stocks=[row for row, _ in values], missing=missing)
    if missing:
        gaps.append("、".join(missing) + " 未纳入估值，原因见逐股明细。")
    if values:
        brief["scenario"] = valuation._aggregate(values)
        brief["basis"] = ("按披露权重及当日A股收盘价估算。股数按三季末披露或股东占比反推，假设季后未变。"
                          "静态市盈率用2025年利润，滚动市盈率用截至2026年三季度的近四季利润，"
                          "市净率用三季末归母净资产。仅覆盖已核公司。")
    gaps.extend(["只比对本机财报，未核齐索引核验日之后的新增披露和更正。",
                 "季后股本变动未核齐，仅作估值情景。", "未覆盖全部持仓，行业估值和历史分位待核。"])
    return result
