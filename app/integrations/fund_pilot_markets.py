"""市场日线按当地日期读取。成交、分类资金、份额分别保留原口径。"""

import json
import math
import re
from datetime import date, datetime, timedelta
from xml.etree import ElementTree

from bs4 import BeautifulSoup

from app.integrations.fund_pilot_events import EASTERN, day
from app.services.direction_1d_protocol import ZONE
from app.services.fund_daily_market_clock import latest_us_close
from app.services.fund_daily_source_routes import shibor_rows
from app.services.prediction_daily_guidance import FUND_SCHEDULE_START

FX = "https://www.chinamoney.com.cn/ags/ms/cm-u-bk-ccpr/CcprHisNew?currency=USD/CNY&pageSize=30"
SZSE = "https://www.szse.cn/api/report/ShowReport/data?SHOWTYPE=JSON&CATALOGID="
CHIPS = "https://hq.cnindex.com.cn/market/market/getIndexDailyData?indexCode=980017"
CNI = "https://www.cnindex.com.cn/sample-detail/detail?indexcode=980017&rows=50&page=1"
FOMC = "https://www.federalreserve.gov/monetarypolicy/fomccalendars.htm"
REAL = (
    "https://home.treasury.gov/resource-center/data-chart-center/interest-rates/pages/xml?"
    "data=daily_treasury_real_yield_curve&field_tdr_date_value_month="
)
PRICE = "https://web.ifzq.gtimg.cn/appstock/app/fqkline/get?param="
FLOW = "https://push2his.eastmoney.com/api/qt/stock/fflow/daykline/get?secid=90."


def number(value):
    result = float(str(value).replace(",", ""))
    if not math.isfinite(result):
        raise ValueError("INVALID_VALUE")
    return result


def rates(raw, cutoff):
    doc = json.loads(raw)
    if str(doc["head"]["rep_code"]) != "200" or doc["data"]["searchlist"] != ["USD/CNY"]:
        raise ValueError("FX_CURRENCY")
    return [
        {"trade_date": day(r["date"]), "usd_cny": number(r["values"][0])}
        for r in doc["records"]
        if day(r["date"]) < str(cutoff.date()) and len(r["values"]) == 1 and number(r["values"][0]) > 0
    ]


def real_yield(raw, cutoff):
    if b"<!DOCTYPE" in raw.upper() or b"<!ENTITY" in raw.upper():
        raise ValueError("UNEXPECTED_XML")
    last = completed_us_day(cutoff)
    if not last:
        return []
    rows = []
    for entry in ElementTree.fromstring(raw).findall("{*}entry"):
        if "daily_treasury_real_yield_curve" not in entry.findtext("{*}id", ""):
            raise ValueError("REAL_YIELD_IDENTITY")
        stamp = day(entry.findtext(".//{*}NEW_DATE"))
        value = entry.findtext(".//{*}TC_10YEAR")
        updated = datetime.fromisoformat(entry.findtext("{*}updated"))
        if updated.tzinfo is None:
            raise ValueError("TREASURY_TIMEZONE")
        if stamp <= str(last) and updated <= cutoff and value:
            rows.append(
                {"trade_date": stamp, "real_10y_pct": number(value), "updated_at": updated.astimezone(ZONE).isoformat()}
            )
    return rows[-10:]


def interbank(raw, cutoff):
    points = shibor_rows(json.loads(raw), {str(cutoff.date() - timedelta(days=i)) for i in range(1, 15)})
    return [{"trade_date": d, "rates_pct": p} for d, p in points.items()]


def calendar(raw, cutoff):
    page = BeautifulSoup(raw.decode("utf8"), "html.parser")
    out = []
    for node in page.select(".fomc-meeting"):
        title = node.find_previous(["h4", "h3", "h2"]).get_text(strip=True)
        m = re.match(r"(\d{4}) FOMC Meetings", title)
        if m and cutoff.year <= int(m[1]) <= cutoff.year + 1:
            out.append(
                {
                    "year": m[1],
                    "month": node.select_one(".fomc-meeting__month").get_text(strip=True)[:30],
                    "days": node.select_one(".fomc-meeting__date").get_text(strip=True)[:35],
                    "timezone": "America/New_York",
                    "stage": "SCHEDULE_ONLY",
                }
            )
    return out


def sector(raw, board, cutoff):
    data = json.loads(raw)["data"]
    if data["code"] != board or data["name"] != {"BK0448": "通信设备", "BK1036": "半导体"}[board]:
        raise ValueError("BOARD_IDENTITY")
    output = []
    for line in data["klines"]:
        values = line.split(",")
        if len(values) != 13:
            raise ValueError("FLOW_SCHEMA")
        if day(values[0]) < str(cutoff.date()):
            output.append(
                {
                    "board": board,
                    "trade_date": day(values[0]),
                    "main_net_cny": number(values[1]),
                    "main_net_pct": number(values[6]),
                    "method": "EASTMONEY_ORDER_CLASSIFICATION",
                }
            )
    return output


def index_quotes(raw, cutoff):
    data = json.loads(raw)["data"]
    if data["indexCode"] != "980017" or data["indexName"] != "国证芯片":
        raise ValueError("INDEX_IDENTITY")
    out = []
    for line in data["data"]:
        r = dict(zip(data["item"], line, strict=True))
        stamp = datetime.fromtimestamp(r["timestamp"] / 1000, ZONE).date()
        if stamp < cutoff.date():
            out.append(
                {
                    "trade_date": str(stamp),
                    "close": number(r["close"]),
                    "symbol": "980017",
                    "change_pct": number(r["percent"]) * 100,
                    "amount_cny": number(r["amount"]),
                }
            )
    return out


def constituents(raw, cutoff):
    data = json.loads(raw)["data"]
    rows = data["rows"]
    if (
        not rows
        or len(rows) != data["total"]
        or len({r["dateStr"] for r in rows}) != 1
        or len(set(r["seccode"] for r in rows)) != len(rows)
        or len(rows) > 50
    ):
        raise ValueError("INDEX_MEMBERS_INCOMPLETE")
    # 该栏目可能忽略请求中的历史日期，只认响应里的实际观察日。
    if day(rows[0]["dateStr"]) >= str(cutoff.date()):
        return []
    if any(r.get("indexcode") not in (None, "980017") or not re.fullmatch(r"\d{6}", r["seccode"]) for r in rows):
        raise ValueError("INDEX_MEMBERS_IDENTITY")
    # 官方列表可能只公开前十权重。其余仍是成分，能计家数，不得填零或等权估算。
    weights = [None if r["weight"] in ("--", None, "") else number(r["weight"]) for r in rows]
    if any(w is not None and not 0 <= w <= 100 for w in weights) or (
        None not in weights and abs(sum(weights) - 100) > 0.5
    ):
        raise ValueError("INDEX_WEIGHTS_INVALID")
    return [
        {"symbol": r["seccode"], "weight_pct": w, "as_of": day(r["dateStr"])}
        for r, w in zip(rows, weights, strict=True)
    ]


def exchange(raw, kind, code, cutoff):
    doc = json.loads(raw)[0]
    catalog, key, stamp = {
        "size": ("scsj_fund_jjgm", "fund_code", "size_date"),
        "etf_nav": ("1785_child", "fund_code", "nav_date"),
        "etf_close": ("1815_fund_child", "zqdm", "jyrq"),
    }[kind]
    meta = doc["metadata"]
    if meta["catalogid"] != catalog or (kind == "size" and "万份" not in meta["cols"]["current_size"]):
        raise ValueError("EXCHANGE_SCHEMA")
    out = []
    for item in doc["data"]:
        if item[key] != code:
            raise ValueError("EXCHANGE_CODE")
        if day(item[stamp]) >= str(cutoff.date()):
            continue
        if kind == "size":
            values = {"shares_10k": number(item["current_size"])}
        elif kind == "etf_nav":
            values = {"unit_nav": number(item["nav_per_share"])}
        else:
            values = {
                "close": number(item["ss"]),
                "change_pct": number(item["sdf"]),
                "amount_10k_cny": number(item["cjje"]),
            }
        out.append({"symbol": code, "trade_date": day(item[stamp]), **values})
    return out


def completed_us_day(cutoff):
    # 只限制查询上界，实际公开时间另验。历史批次沿用原来的取数范围。
    if cutoff.tzinfo is None:
        raise ValueError("US_SESSION_TIMEZONE_REQUIRED")
    if cutoff.astimezone(ZONE).date() < FUND_SCHEDULE_START:
        return cutoff.astimezone(EASTERN).date() - timedelta(days=1)
    try:
        return latest_us_close(cutoff).date()
    except ValueError as exc:
        if str(exc) != "DAILY_US_CALENDAR_UNVERIFIED":
            raise
        return None


def prices(raw, symbol, cutoff):
    doc = json.loads(raw)
    if doc["code"] != 0:
        raise ValueError("QUOTE_SERVICE")
    last = completed_us_day(cutoff) if symbol.startswith("us") else cutoff.date() - timedelta(days=1)
    if last is None:
        return []
    by_date = {}
    for r in doc["data"][symbol]["day"]:
        stamp = day(r[0])
        if stamp > str(last):
            continue
        close, volume = number(r[2]), number(r[5])
        if stamp in by_date or close <= 0 or volume < 0 or date.fromisoformat(stamp).weekday() >= 5:
            raise ValueError("DAILY_QUOTE")
        by_date[stamp] = {
            "symbol": symbol,
            "trade_date": stamp,
            "close": close,
            "volume_native": volume,
            "currency": "USD" if symbol.startswith("us") else "CNY",
        }
    return [by_date[d] for d in sorted(by_date)]
