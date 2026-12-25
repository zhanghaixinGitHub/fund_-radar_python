"""008888 的三家发布方日行情。只做定址、单次取件和原文复算，不签发授权或正式回执。

三站记录的是交易日，国证的零点时间戳也是日期标签。均无单条精确发布时刻。
只有本机收到完整公开原文的实际时刻可以证明「最迟此时已公开」。调用方须另核
所属账户、用途、许可、限频、留存、原件及截点。本模块不把网页许可扩写成接口合同。
"""

import json
import re
from contextlib import nullcontext
from datetime import date, datetime, time
from decimal import Decimal
from urllib.parse import urlencode

import httpx

from app.services.direction_1d_protocol import ZONE, calendar

LIMIT = 64 * 1024
SOURCES = {
    "000300.SH": ("CSINDEX", "index-perf", "沪深300指数"),
    "000905.SH": ("CSINDEX", "index-perf", "中证小盘500指数"),
    "980017.SZ": ("CNINDEX", "getIndexDailyData", "国证芯片"),
    "159995.SZ": ("SZSE", "1815_fund_child", "芯片ETF华夏"),
}
# 2026-12-24 逐站查阅。None 表示条款未列该值，不能解释为永久、无限或默认获准。
RULES = {
    "CSINDEX": dict(
        terms="https://www.csindex.com.cn/#/disclaimer",
        evidence="https://www.csindex.com.cn/static/js/chunk-726ee2b6.b7f84086.js",
        units="https://www.csindex.com.cn/#/indices/family/detail?indexCode=000300",
        clause="法律声明第四条明确允许非商业浏览、下载。存储和电子抓取列在特定目的限制之中。",
        restrictions="禁止未经许可出售牟利、宣传其他产品或服务、转载。另核自动维护和原文留存。",
        noncommercial_download=True,
    ),
    "SZSE": dict(
        terms="https://www.szse.cn/application/laws/",
        evidence="https://www.szse.cn/application/laws/",
        units="1815_fund_child metadata.cols.cjje",
        clause="法律声明第一、三条覆盖行情，明确允许非商业浏览和下载。",
        restrictions="未经书面许可不得为向他人出售牟利而抓取、存储或传播。另核自动维护和原文留存。",
        noncommercial_download=True,
    ),
    "CNINDEX": dict(
        terms="https://www.cnindex.com.cn/zh_services/data_licensing/index.html?act_menu=4&act_service=3",
        evidence="https://www.cnindex.com.cn/common/footer.html",
        units="https://www.cnindex.com.cn/module/index-detail.html?act_menu=1&indexCode=980017",
        clause="官网提供历史行情，免责声明未明示自动下载、存储及复用的许可范围。",
        restrictions="指数产品发行、行情对外发布或转发须申请授权。不得据此反推内部自动下载已获准。",
        noncommercial_download=None,
    ),
}
for _rule in RULES.values():
    _rule.update(purpose="LOCAL_NONCOMMERCIAL_RESEARCH_ONLY", checked_on="2026-12-24",
                 expires_at=None, retention_days=None, rate_per_minute=None, automated_reuse=None)


def _check(ok, reason="PUBLIC_QUOTE_SCHEMA"):
    if not ok:
        raise ValueError(reason)


def query(symbol: str, day: str, previous: str) -> dict:
    """只允许同一证券和两个相邻交易日，不能从请求参数指定主机、路径或其他品种。"""
    _check(isinstance(symbol, str) and symbol in SOURCES, "PUBLIC_QUOTE_SYMBOL")
    _check(isinstance(day, str) and isinstance(previous, str), "PUBLIC_QUOTE_DATES")
    end, begin = date.fromisoformat(day), date.fromisoformat(previous)
    sessions = calendar()[0]
    _check(str(end) == day and str(begin) == previous and end in sessions and begin in sessions
           and sessions.index(end) == sessions.index(begin) + 1, "PUBLIC_QUOTE_DATES")
    source, api, _ = SOURCES[symbol]
    if source == "CSINDEX":
        endpoint = "https://www.csindex.com.cn/csindex-home/perf/index-perf"
        params = dict(indexCode=symbol[:6], startDate=previous.replace("-", ""), endDate=day.replace("-", ""))
    elif source == "CNINDEX":
        endpoint = "https://hq.cnindex.com.cn/market/market/getIndexDailyData"
        params = dict(indexCode=symbol[:6], startDate=previous, endDate=day)
    else:
        # 该表只有代码筛选条件。不得伪造日期参数或把返回的第一行当成所需日期。
        endpoint = "https://www.szse.cn/api/report/ShowReport/data"
        params = dict(SHOWTYPE="JSON", CATALOGID=api, TABKEY="tab1", txtDm=symbol[:6])
    return dict(source_code=source, api=api, symbol=symbol, day=day, previous=previous,
                url=endpoint + "?" + urlencode(params))


def _checked(q):
    _check(isinstance(q, dict), "PUBLIC_QUOTE_QUERY")
    expected = query(q.get("symbol"), q.get("day"), q.get("previous"))
    _check(q == expected, "PUBLIC_QUOTE_QUERY")
    return expected


def _unique(pairs):
    obj = dict(pairs)
    _check(len(obj) == len(pairs), "PUBLIC_QUOTE_DUPLICATE_KEY")
    return obj


def _number(value, *, formatted=False):
    if formatted:
        _check(isinstance(value, str) and re.fullmatch(r"-?(?:[0-9]+|[0-9]{1,3}(?:,[0-9]{3})+)(?:\.[0-9]+)?", value))
        value = Decimal(value.replace(",", ""))
    _check(type(value) in (Decimal, int) and abs(value) < 10**17, "PUBLIC_QUOTE_NUMBER")
    return Decimal(value)


class AwaitingClose(ValueError):
    """同一证券只返回至上一交易日的行情。只用于安排复查，不签收这份原件。"""


def _check_prior_only(q, values, count, label):
    # 区间接口可能只给前一交易日，或缓存仍是截至前日的两个连续交易日。
    if label(date.fromisoformat(q["day"])) in values or len(values) != count:
        return
    sessions = calendar()[0]
    end = sessions.index(date.fromisoformat(q["previous"])) + 1
    if end >= count and values.keys() == {label(d) for d in sessions[end - count:end]}:
        _check(all(_number(row["close"]) > 0 for row in values.values()), "PUBLIC_QUOTE_NUMBER")
        raise AwaitingClose("PUBLIC_QUOTE_PENDING")


def _csindex(q, doc):
    _check(doc["code"] == "200" and doc["success"] is True and not doc.get("hasMore") and not doc.get("has_more"))
    _check(isinstance(doc["data"], list) and len(doc["data"]) in (1, 2))
    values = {}
    for row in doc["data"]:
        _check(row["indexCode"] == q["symbol"][:6] and row["indexNameCnAll"] == SOURCES[q["symbol"]][2],
               "PUBLIC_QUOTE_IDENTITY")
        values[row["tradeDate"]] = row
    _check_prior_only(q, values, len(doc["data"]), lambda day: day.strftime("%Y%m%d"))
    _check(set(values) == {q[x].replace("-", "") for x in ("day", "previous")}, "PUBLIC_QUOTE_DATES")
    today, prior = (values[q[x].replace("-", "")] for x in ("day", "previous"))
    close, previous = _number(today["close"]), _number(prior["close"])
    # 两个收盘价及涨跌点数分别按两位发布，差额最多相差一分。
    _check(abs(close - previous - _number(today["change"])) <= Decimal("0.01"), "PUBLIC_QUOTE_CHANGE")
    return close, previous, _number(today["changePct"]), _number(today["tradingValue"]), "亿元", 2


def _timestamp(day):
    return int(datetime.combine(day, time(), ZONE).timestamp()) * 1000


def _cnindex(q, doc):
    data = doc["data"]
    _check(type(doc["code"]) is int and doc["code"] == 200 and data["indexCode"] == q["symbol"][:6]
           and data["indexName"] == SOURCES[q["symbol"]][2], "PUBLIC_QUOTE_IDENTITY")
    _check(data["item"] == ["timestamp", "current", "high", "open", "low", "close", "chg", "percent",
                            "amount", "volume", "avg"] and isinstance(data["data"], list)
           and len(data["data"]) in (1, 2))
    values = {}
    for line in data["data"]:
        _check(isinstance(line, list))
        row = dict(zip(data["item"], line, strict=True))
        _check(type(row["timestamp"]) is int)
        values[row["timestamp"]] = row
    _check_prior_only(q, values, len(data["data"]), _timestamp)
    dates = [_timestamp(date.fromisoformat(q[x])) for x in ("day", "previous")]
    _check(set(values) == set(dates), "PUBLIC_QUOTE_DATES")
    today, prior = (values[t] for t in dates)
    close, previous = _number(today["close"]), _number(prior["close"])
    _check(close == _number(today["current"]) and
           abs(close - previous - _number(today["chg"])) <= Decimal("0.0001"), "PUBLIC_QUOTE_CHANGE")
    # 官方原始日线用元和小数比率。历史列表格式化版显示亿元、百分数，不能混用这两版。
    return close, previous, _number(today["percent"]) * 100, _number(today["amount"]), "元", 8


def _szse(q, doc):
    _check(isinstance(doc, list) and len(doc) == 1)
    meta, rows = doc[0]["metadata"], doc[0]["data"]
    _check(meta["catalogid"] == q["api"] and meta["tabkey"] == "tab1" and meta["name"] == "基金行情"
           and meta["cols"] == dict(jyrq="交易日期", zqdm="证券代码", zqjc="证券简称", qss="前收", ss="今收",
                                    sdf="升跌(%)", cjje="成交金额<br>(万元)"), "PUBLIC_QUOTE_UNITS")
    _check(isinstance(rows, list) and rows and meta["pagecount"] in (0, 1))
    values = {}
    for row in rows:
        _check(row["zqdm"] == q["symbol"][:6] and row["zqjc"] == SOURCES[q["symbol"]][2], "PUBLIC_QUOTE_IDENTITY")
        day = row["jyrq"]
        _check(str(date.fromisoformat(day)) == day and day not in values, "PUBLIC_QUOTE_DATES")
        values[day] = row
    if max(values) == q["previous"]:
        _check(_number(values[q["previous"]]["ss"], formatted=True) > 0, "PUBLIC_QUOTE_NUMBER")
        raise AwaitingClose("PUBLIC_QUOTE_PENDING")
    _check(q["day"] in values, "PUBLIC_QUOTE_DATES")
    today = values[q["day"]]
    return (*(_number(today[k], formatted=True) for k in ("ss", "qss", "sdf", "cjje")), "万元", 2)


def parse(query: dict, raw: bytes) -> dict:
    """原件保持发布方原样。统一行仅为派生值，前收和涨幅均不从涨跌额反推。"""
    q = _checked(query)
    _check(isinstance(raw, bytes) and 0 < len(raw) <= LIMIT, "PUBLIC_QUOTE_SIZE")
    try:
        doc = json.loads(raw, object_pairs_hook=_unique, parse_float=Decimal,
                         parse_constant=lambda _: _check(False, "PUBLIC_QUOTE_NUMBER"))
        parser = {"CSINDEX": _csindex, "CNINDEX": _cnindex, "SZSE": _szse}[q["source_code"]]
        close, previous, change, amount, unit, precision = parser(q, doc)
        _check(close > 0 and previous > 0 and amount > 0, "PUBLIC_QUOTE_NUMBER")
        # 百分数按各发布方自己的显示精度复核，不套用别家的四位精度。
        tolerance = Decimal("0.0055") if precision == 2 else Decimal("0.000002")
        _check(abs(100 * (close / previous - 1) - change) <= tolerance, "PUBLIC_QUOTE_RETURN")
        thousand = amount * {"元": Decimal("0.001"), "万元": 10, "亿元": 100000}[unit]
        return dict(ts_code=q["symbol"], trade_date=q["day"].replace("-", ""), close=float(close),
                    pre_close=float(previous), pct_chg=float(change), amount=float(thousand), amount_unit=unit,
                    pre_close_basis="qss" if q["source_code"] == "SZSE" else "PREVIOUS_SESSION_CLOSE",
                    pct_precision=precision)
    except (TypeError, LookupError, AttributeError, ArithmeticError, RecursionError) as exc:
        raise ValueError("PUBLIC_QUOTE_SCHEMA") from exc


def fetch(query: dict, *, before_send, client=None) -> tuple[bytes, datetime]:
    """只取一次。重定向、空响应和超限均拒绝，许可或预算复检不通过时不发送。"""
    q = _checked(query)
    with httpx.Client(timeout=8, trust_env=False) if client is None else nullcontext(client) as session:
        _check(before_send() is not False, "PUBLIC_QUOTE_DENIED")
        with session.stream("GET", q["url"], follow_redirects=False, headers={"Accept-Encoding": "identity"}) as res:
            if res.status_code in {401, 403, 429, 451} or res.status_code != 200 and "Retry-After" in res.headers:
                res.raise_for_status()
            _check(res.status_code == 200 and str(res.url) == q["url"], "PUBLIC_QUOTE_HTTP")
            raw = bytearray()
            for piece in res.iter_bytes(chunk_size=8192):
                _check(len(raw) + len(piece) <= LIMIT, "PUBLIC_QUOTE_SIZE")
                raw.extend(piece)
            received = datetime.now(ZONE)
            _check(raw, "PUBLIC_QUOTE_SIZE")
    return bytes(raw), received
