"""017437 受控原件的版本化解析。只解析调用方已获准获取和留存的字节，不联网。"""

import json
import re
from datetime import date, datetime, time
from decimal import Decimal, InvalidOperation
from hashlib import sha256
from xml.etree import ElementTree

from bs4 import BeautifulSoup

from app.integrations.fund_pilot_markets import FX, PRICE, REAL
from app.integrations.fund_publisher_samples import PAGES, publisher_nav
from app.integrations.public_fund_reports import BODY_URL
from app.services import fund_evidence_index as index
from app.services.direction_1d_protocol import ZONE, digest
from app.services.fund_daily_market_clock import NEW_YORK, us_close
from app.services.fund_ready_overseas_context import disclosure, exchange

CODE = "017437"
LIMIT = 512 * 1024
CLOSE = re.compile(r"CLOSE:([A-Z]{1,6})\.US")
RULE = "US_PILOT_1"
RULE_URL = "https://vip.stock.finance.sina.com.cn/fund/go.php/vAkFundInfo_JJGKXX/q/5735902.phtml"
RULE_DATE = "2026-12-02"
RULE_HASH = "49142523b82fefd30166e1cb8166fe4bdfdc9cee9e69ce565a5f2a5104a1439e"
SOURCES = {
    "FX": ("CFETS", "CcprHisNew", FX.split("?")[0], "macro:USD_CNY", "CN", "CENTRAL_PARITY", "FX"),
    "US_REAL_YIELD": ("UST", "REAL_10Y", REAL.split("?")[0], "macro:TIPS_10Y", "US", "ACTUAL", "POLICY"),
    "OVERSEAS_NAV": ("FSFUND", "C_NAV", PAGES[CODE], "fund:" + CODE, "CN", "OFFICIAL_UNIT_NAV", "NAV"),
    "US_VALUATION_RULE": ("SINA_FUND", "PROSPECTUS", RULE_URL, "fund:" + CODE, "CN", "C_VALUATION_RULE", "REPORT"),
    "VALUATION_CALENDAR": ("FSFUND", "C_NAV", PAGES[CODE], "fund:" + CODE, "CN", "C_VALUATION_DATE", "NAV"),
    "US_DISCLOSED_REPORT": ("EASTMONEY_FUND", "REPORT_BODY", BODY_URL, "fund:" + CODE, "CN",
                            "DISCLOSED_NAV_WEIGHT", "REPORT"),
    # 发行机构身份，不是可抓取的行情接口。实际交付须另有逐字段授权和已核请求。
    "US_EXCHANGE": ("NASDAQ_TRADER", "US_CASH_STATUS", "https://www.nasdaqtrader.com", "macro:US_CASH",
                    "US", "ACTUAL_SESSION_STATUS", "POLICY"),
}


def require(ok, reason="OVERSEAS_SCHEMA"):
    if not ok:
        raise ValueError(reason)


def identity(field):
    if match := CLOSE.fullmatch(field):
        index_symbol = match[1] == "NDX"
        who, basis, kind = ("index:", "PRICE_INDEX", "INDEX") if index_symbol else (
            "company:", "UNADJUSTED", "QUOTE")
        if match[1] == "QQQ":
            who = "peer:"
        return ("TENCENT", "US_DAY", PRICE.split("?")[0], who + match[1] + ".US", "US", basis, kind)
    require(field in SOURCES, "OVERSEAS_FIELD")
    return SOURCES[field]


def _key(field, period):
    _, _, _, entity, market, basis, _ = identity(field)
    return digest([entity, market, field, basis, index.day(period)])


def _unique(pairs):
    result = dict(pairs)
    require(len(result) == len(pairs), "OVERSEAS_DUPLICATE")
    return result


def _amount(value, *, positive=True):
    try:
        number = Decimal(str(value))
    except InvalidOperation:
        raise ValueError("OVERSEAS_NUMBER") from None
    require(number.is_finite() and abs(number) <= 10 ** 12 and (not positive or number > 0))
    return str(number)


def _json(raw):
    return json.loads(raw, object_pairs_hook=_unique, parse_float=Decimal)


def _closes(raw):
    source = _json(raw)
    require(type(source["code"]) is int and source["code"] == 0 and len(source["data"]) == 1)
    ticker, = source["data"]
    match = re.fullmatch(r"us([A-Z]{1,6})\.OQ", ticker)
    require(ticker == "us.NDX" or match and match[1] != "NDX", "OVERSEAS_TICKER")
    symbol = ("NDX" if ticker == "us.NDX" else match[1]) + ".US"
    field = "CLOSE:" + symbol
    entries = source["data"][ticker]
    require("day" in entries and not entries.get("qfqday") and not entries.get("hfqday"))
    results = {}
    for row in entries["day"]:
        require(isinstance(row, list) and len(row) >= 6)
        period = index.day(row[0])
        key = _key(field, period)
        at = us_close(date.fromisoformat(period))
        require(at and key not in results and Decimal(_amount(row[5], positive=False)) > 0,
                "OVERSEAS_SESSION_OR_VOLUME")
        # 仅未复权日线。查变时仍须核实授权覆盖该口径和实际交易状态。
        results[key] = dict(symbol=symbol, trade_date=period, currency="USD", closed_at=at.isoformat(),
                            session="REGULAR_CLOSE", close=_amount(row[2]), status="TRADED", basis=identity(field)[5],
                            provider_symbol=ticker)
    require(results)
    return results


def _fx(raw):
    doc = _json(raw)
    require(str(doc["head"]["rep_code"]) == "200" and doc["data"]["searchlist"] == ["USD/CNY"])
    results = {}
    for row in doc["records"]:
        period = index.day(row["date"])
        key = _key("FX", period)
        require(key not in results and isinstance(row["values"], list) and len(row["values"]) == 1)
        rate = _amount(row["values"][0])
        require(1 < Decimal(rate) < 100, "OVERSEAS_FX_UNIT")
        results[key] = dict(date=period, rate=rate, pair="USD_CNY", issuer="CFETS", basis="CENTRAL_PARITY")
    require(results)
    return results


def _real(raw):
    require(b"<!DOCTYPE" not in raw.upper() and b"<!ENTITY" not in raw.upper())
    results = {}
    try:
        root = ElementTree.fromstring(raw)
    except ElementTree.ParseError:
        raise ValueError("OVERSEAS_XML") from None
    for entry in root.findall("{*}entry"):
        require("daily_treasury_real_yield_curve" in entry.findtext("{*}id", ""))
        day, = entry.findall(".//{*}NEW_DATE")
        amount, = entry.findall(".//{*}TC_10YEAR")
        updated, = entry.findall("{*}updated")
        period = index.day(day.text[:10])
        at = datetime.fromisoformat(updated.text)
        key = _key("US_REAL_YIELD", period)
        require(key not in results and at.tzinfo and str(at.astimezone(NEW_YORK).date()) >= period)
        results[key] = dict(as_of=period, basis="ACTUAL", series="TIPS_10Y", value=_amount(amount.text, positive=False),
                            updated_at=at.astimezone(ZONE).isoformat())
    require(results)
    return results


def _nav(raw):
    row = publisher_nav(raw, CODE)
    day = row["nav_date"]
    # 这里只能确认公告中实际列出的份额和估值日期。交易日映射在回读独立规则和收盘回执后计算。
    return {_key("OVERSEAS_NAV", day): dict(fund_code=CODE, share_class="C", currency="CNY", valuation_date=day,
                                             value=row["unit_nav"], basis="OFFICIAL_UNIT_NAV"),
            _key("VALUATION_CALENDAR", day): dict(fund_code=CODE, share_class="C", valuation_date=day,
                                                   basis="C_VALUATION_DATE")}


def _rule(raw):
    require(sha256(raw).hexdigest() == RULE_HASH, "OVERSEAS_RULE_CHANGED")
    text = re.sub(r"\s+", "", BeautifulSoup(raw.decode("gb18030"), "html.parser").get_text())
    require("基金代码017437公告日期2026-12-02" in text and "华宝纳斯达克精选股票型发起式证券投资基金（QDII）" in text
            and "招募说明书（更新）2026年定期更新" in text
            and ("本基金的估值日为本基金相关的证券交易场所的交易日"
                 "以及国家法律法规规定需要对外披露基金净值的非交易日") in text
            and "人民币汇率以估值日中国人民银行或其授权机构公布的人民币汇率中间价为准" in text
            and "经人民币汇率调整的纳斯达克100指数收益率×90%+人民币活期存款税后利率×10%" in text, "OVERSEAS_RULE")
    return {_key("US_VALUATION_RULE", RULE_DATE): dict(fund_code=CODE, share_class="C", version=RULE_HASH,
                                                       basis="RELEVANT_EXCHANGE_OR_MANDATORY_DISCLOSURE",
                                                       fx="USD_CNY_CENTRAL_PARITY")}


def _report(raw):
    data = disclosure(_json(raw))
    return {_key("US_DISCLOSED_REPORT", data["endDate"]): data}


def _exchange(raw):
    data = exchange(_json(raw))
    return {_key("US_EXCHANGE", data["through_date"]): data}


PARSERS = {(resource + "_V1", RULE): function for resource, function in (
    ("REPORT_BODY", _report), ("US_CASH_STATUS", _exchange),
    ("US_DAY", _closes), ("CcprHisNew", _fx), ("REAL_10Y", _real), ("C_NAV", _nav), ("PROSPECTUS", _rule))}


def event_time(field, period, value):
    if field == "US_EXCHANGE":
        return value["as_of"]
    if field == "US_DISCLOSED_REPORT":
        return datetime.combine(date.fromisoformat(value["publishedDate"]), time(), ZONE)
    if CLOSE.fullmatch(field):
        return value["closed_at"]
    if field == "US_REAL_YIELD":
        return value["updated_at"]
    # 发生日下界不代表已公开。必须凭独立的该版公开回执确定可用时间。
    return datetime.combine(date.fromisoformat(period), time(9, 15) if field == "FX" else time(), ZONE)


def register_response(conn, *, domain, field, required_date, raw, locator):
    """仅供获准来源的现有保存流程调用。不能据此生成公开或当轮查变回执。"""
    require(conn.in_transaction() and 0 < len(raw) <= LIMIT, "OVERSEAS_INPUT")
    provider, resource, url, entity, market, basis, kind = identity(field)
    parser = resource + "_V1"
    checksum = sha256(raw).hexdigest()
    index.original(raw, checksum, len(raw))
    parse = PARSERS[parser, RULE]
    key = _key(field, required_date)
    value = parse(raw).get(key)
    require(value, "OVERSEAS_NO_MATCH")
    return index.register(conn, domain=domain, provider=provider, resource=resource, url=url, raw=raw,
                          checksum=checksum, size=len(raw), locator=locator, parser=parser, rule=RULE,
                          parse=parse, entity=entity, market=market, field=field, basis=basis, kind=kind,
                          period=required_date, happened_at=event_time(field, required_date, value))
