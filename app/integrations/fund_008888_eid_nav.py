"""证监会公募基金净值查询。只解析 008888 的公开日净值，收件、留存和写库由调用方负责。"""

import json
import re
from datetime import date, datetime, time
from decimal import Decimal
from itertools import pairwise

from app.repositories.fund_sync import NavDailyUpsert
from app.services.direction_1d_protocol import ZONE, digest

URL = "https://eid.csrc.gov.cn/fund/disclose/getPublicFundJZInfoMore.do"
CODE = "008888"
NAME = "华夏国证半导体芯片ETF联接C"
PAGE_SIZE = 20  # 平台 public_net_value_subpage.js 固定页长
LIMIT = 128 * 1024
MAX_DAYS = 31  # 本项目按近两周或单个缺口查询，不开放全历史批量下载。


def _check(ok, reason="EID_NAV_SCHEMA"):
    if not ok:
        raise ValueError(reason)


def _page(start, end, offset):
    _check(type(start) is date and type(end) is date and start <= end, "EID_NAV_DATES")
    days = (end - start).days + 1
    _check(days <= MAX_DAYS and type(offset) is int and 0 <= offset < days and offset % PAGE_SIZE == 0,
           "EID_NAV_RANGE")
    return days


def params(start: date, end: date, offset: int) -> dict[str, str]:
    _page(start, end, offset)
    fields = dict(iDisplayStart=str(offset), iDisplayLength=str(PAGE_SIZE), sEcho=str(1 + offset // PAGE_SIZE),
                  fundType="all", fundCompanyShortName="", fundCode=CODE, fundName="",
                  startDate=start.isoformat(), endDate=end.isoformat())
    return {"aoData": json.dumps([{"name": k, "value": v} for k, v in fields.items()], separators=(",", ":"))}


def _unique(pairs):
    result = dict(pairs)
    _check(len(result) == len(pairs), "EID_NAV_DUPLICATE_KEY")
    return result


def validate_params(args) -> tuple[date, date, int]:
    """真实发送前逐字核对固定查询，拒绝重名、附加条件、改代码和扩大页长。"""
    _check(type(args) is dict and set(args) == {"aoData"} and type(args["aoData"]) is str
           and len(args["aoData"]) <= 1024, "EID_NAV_QUERY")
    try:
        values = json.loads(args["aoData"], object_pairs_hook=_unique)
        fields = _unique([(v["name"], v["value"]) for v in values])
        start, end = (date.fromisoformat(fields[key]) for key in ("startDate", "endDate"))
        offset = int(fields["iDisplayStart"])
        _check(args == params(start, end, offset), "EID_NAV_QUERY")
        return start, end, offset
    except (LookupError, ValueError, TypeError, RecursionError) as exc:
        raise ValueError("EID_NAV_QUERY") from exc


def _nav(value):
    # 本份额单位和累计净值均按四位小数披露，缺失时互不代填。
    _check(type(value) is str and re.fullmatch(r"(?:[1-9][0-9]{0,11}|0)\.[0-9]{4}", value), "EID_NAV_VALUE")
    number = Decimal(value)
    _check(number > 0, "EID_NAV_VALUE")
    return number


def _row(item, start, end, received):
    _check(item["code"] == CODE and item["shortName"] == NAME and type(item["fund"]["idStr"]) is int
           and item["fund"]["idStr"] == 7516
           and item["fund"]["code"] in ("", CODE) and item["classification"]["code"] == "2030-1020",
           "EID_NAV_IDENTITY")
    for key in (item["idStr"], item["uploadInfoDetail"]["idStr"]):
        _check(type(key) is int and key > 0, "EID_NAV_IDENTITY")
    day = date.fromisoformat(item["valuationDate"])
    _check(day.isoformat() == item["valuationDate"] and start <= day <= end
           and datetime.combine(day, time(15), ZONE) <= received, "EID_NAV_DATES")
    # 实测此目录只给估值日，未给公告日或精确披露时间。若出现新时间或更正标识，先复核含义。
    for field in ("reportSendDate", "uploadDate", "uploadDatetime", "importDatetime", "auditStatus",
                  "shareNetValueLast", "totalNetValueLast", "closedOrHolidayPeriodBegin", "closedOrHolidayPeriodEnd"):
        _check(item[field] in ("", None), "EID_NAV_DISCLOSURE_REVIEW")
    _check(item["uploadInfoDetail"]["createTime"] in ("", None) and isinstance(item["memo"], str),
           "EID_NAV_DISCLOSURE_REVIEW")
    return NavDailyUpsert(fund_code=CODE, nav_date=day, unit_nav=_nav(item["shareNetValue"]),
                          accumulated_nav=_nav(item["totalNetValue"]), ann_date=None, content_hash=digest(item))


def _invalid_number(_):
    raise ValueError("EID_NAV_NUMBER")


def parse(raw: bytes, start: date, end: date, offset: int,
          received_at: datetime) -> tuple[tuple[NavDailyUpsert, ...], int]:
    """按官网倒序验页，不用估值日或本机时钟编造公告日。"""
    days = _page(start, end, offset)
    _check(type(raw) is bytes and 0 < len(raw) <= LIMIT, "EID_NAV_SIZE")
    _check(isinstance(received_at, datetime) and received_at.utcoffset() is not None, "EID_NAV_CLOCK")
    try:
        received = received_at.astimezone(ZONE)
        _check(end <= received.date(), "EID_NAV_DATES")
        doc = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique, parse_constant=_invalid_number)
        _check(type(doc) is dict and set(doc) == {"iTotalRecords", "aaData", "iTotalDisplayRecords", "sEcho"})
        total = doc["iTotalRecords"]
        _check(type(total) is int and type(doc["iTotalDisplayRecords"]) is int
               and 0 <= total == doc["iTotalDisplayRecords"] <= days
               and (offset == 0 or offset < total) and doc["sEcho"] == str(1 + offset // PAGE_SIZE)
               and type(doc["aaData"]) is list and len(doc["aaData"]) == min(total - offset, PAGE_SIZE),
               "EID_NAV_PAGE")
        rows = tuple(_row(item, start, end, received) for item in doc["aaData"])
        _check(len({item["idStr"] for item in doc["aaData"]}) == len(rows)
               and all(a.nav_date > b.nav_date for a, b in pairwise(rows)), "EID_NAV_ORDER")
        return rows, total
    except (LookupError, TypeError, OverflowError, RecursionError, UnicodeError) as exc:
        raise ValueError("EID_NAV_SCHEMA") from exc


def collect(start: date, end: date, get_page) -> tuple[NavDailyUpsert, ...]:
    """只收整段，跨页总数变化、日期重叠、收件时间倒退均拒绝。不补空白交易日。"""
    rows = []
    expected, previous = None, None
    while expected is None or len(rows) < expected:
        offset = len(rows)
        raw, seen = get_page(params(start, end, offset))
        page, count = parse(raw, start, end, offset, seen)
        if expected is None:
            expected = count
        else:
            _check(expected == count and seen >= previous and rows[-1].nav_date > page[0].nav_date, "EID_NAV_CHANGED")
        rows.extend(page)
        previous = seen
    return tuple(reversed(rows))
