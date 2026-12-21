"""基金管理人当前净值及 000171 公开行情的只读样本。纯解析，不下载、不决定截点资格。"""

import json
import re
from datetime import date
from decimal import Decimal, InvalidOperation

from bs4 import BeautifulSoup

PAGES = {
    "008888": "https://www.chinaamc.com/fund/008888/",
    "017437": "https://www.fsfund.com/fund/017437/fundDetail.shtml",
    "000171.SH": "https://www.csindex.com.cn/csindex-home/perf/index-perf",
}


def _one(nodes):
    if len(nodes) != 1:
        raise ValueError("PUBLISHER_AMBIGUOUS_OR_MISSING")
    return nodes[0]


def _text(tag):
    return "".join(tag.stripped_strings)


def _value(raw, *, positive=True):
    try:
        value = Decimal(str(raw))
    except InvalidOperation:
        raise ValueError("PUBLISHER_VALUE") from None
    if not value.is_finite() or abs(value) > 10 ** 9 or (positive and value <= 0):
        raise ValueError("PUBLISHER_VALUE")
    return value


def _nav(tag):
    value = _text(tag)
    if not re.fullmatch(r"\d{1,6}\.\d{1,8}", value):
        raise ValueError("PUBLISHER_NAV_FORMAT")
    return str(_value(value))


def _dated(label, text):
    found = re.fullmatch(label + r"[（(](\d{4}-\d{2}-\d{2})[）)]", re.sub(r"\s", "", text))
    if not found:
        raise ValueError("PUBLISHER_NAV_DATE")
    return date.fromisoformat(found[1]).isoformat()


def publisher_nav(raw: bytes, code: str):
    """产品名及 C 类份额代码同时吻合。估值日期、网页生成时间均不充当公开时间。"""
    try:
        page = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        if code != "008888":
            raise
        # 华夏产品页的存量模板使用 GBK 编码，仍严格核对名称与份额。
        page = raw.decode("gb18030")
    soup = BeautifulSoup(page, "html.parser")
    if code == "008888":
        name = _text(_one(soup.select("#nametext")))
        share = _text(_one(soup.select("#codetext")))
        if name != "华夏国证半导体芯片ETF联接C" or re.findall(r"[0-9]{6}", share) != [code]:
            raise ValueError("PUBLISHER_SHARE")
        title = _one([n for n in soup.select(".middle-cont .item .t2") if _text(n).startswith("净值")])
        day = _dated("净值", _text(title))
        unit = _nav(_one(title.parent.select(".t1")))
        # 华夏标题栏只有单位净值。另核同日历史表才报告累计净值，禁止直接复制单位净值。
        history = []
        for tr in soup.select(".tr, tr"):
            cells = tr.select(":scope > .td, :scope > td")
            if len(cells) == 3 and _text(cells[0]) == day:
                history.append((_nav(cells[1]), _nav(cells[2])))
        accumulated = None
        if history:
            check, accumulated = _one(history)
            if _value(check) != _value(unit):
                raise ValueError("PUBLISHER_NAV_CONFLICT")
    elif code == "017437":
        title = _one(soup.select("#product_title"))
        if _text(_one(title.select("em"))) != code or _text(title) != "纳斯达克精选C" + code:
            raise ValueError("PUBLISHER_SHARE")
        entries = {}
        for label in ("单位净值", "累计净值"):
            dt = _one([n for n in soup.select("dl > dt") if _text(n).startswith(label)])
            entries[label] = _dated(label, _text(dt)), _nav(_one(dt.parent.select("dd > strong")))
        day, unit = entries["单位净值"]
        other_day, accumulated = entries["累计净值"]
        if other_day != day:
            raise ValueError("PUBLISHER_NAV_DAY_CONFLICT")
    else:
        raise ValueError("PUBLISHER_UNSUPPORTED")
    return {"fund_code": code, "nav_date": day, "unit_nav": unit, "accumulated_nav": accumulated}


def csindex_000171(raw: bytes, previous: date, day: date):
    """调用方传入相邻交易日。逐日验证代码和全名，用前一日实际收盘核对当日变动。"""
    doc = json.loads(raw, parse_float=Decimal)
    if (previous >= day or not isinstance(doc, dict) or doc.get("code") != "200" or doc.get("success") is not True
            or doc.get("has_more") or doc.get("hasMore") or not isinstance(doc.get("data"), list)
            or len(doc["data"]) != 2):
        raise ValueError("CSINDEX_INCOMPLETE")
    days = {d.strftime("%Y%m%d") for d in (previous, day)}
    found = {}
    for item in doc["data"]:
        if (not isinstance(item, dict) or item.get("indexCode") != "000171"
                or item.get("indexNameCnAll") != "中国战略新兴产业成份指数"):
            raise ValueError("CSINDEX_IDENTITY")
        stamp = item.get("tradeDate")
        if not isinstance(stamp, str) or stamp not in days or stamp in found:
            raise ValueError("CSINDEX_DATE")
        found[stamp] = item
    current = found[day.strftime("%Y%m%d")]
    close = _value(current.get("close"))
    prior = _value(found[previous.strftime("%Y%m%d")].get("close"))
    delta = _value(current.get("change"), positive=False)
    pct = _value(current.get("changePct"), positive=False)
    if (abs(close - prior - delta) > Decimal("0.01")
            or abs((close - prior) * 100 / prior - pct) > Decimal("0.01")):
        raise ValueError("CSINDEX_INCONSISTENT")
    return {"symbol": "000171.SH", "trade_date": day.isoformat(), "previous_date": previous.isoformat(),
            "close": str(close), "pre_close": str(prior), "pct_chg": str(pct)}
