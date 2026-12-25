"""008888 在证监会公募基金披露平台的公告目录。只返回核查线索，不能独立认定零分红。"""

import json
import re
from datetime import date, datetime
from hashlib import sha256

from app.services.direction_1d_protocol import ZONE

URL = "https://eid.csrc.gov.cn/fund/disclose/advanced_search_report.do"
LIMIT = 128 * 1024
PARENT, CODE, FUND_ID = "008887", "008888", 7516
SHORT = "华夏国证半导体芯片ETF联接"
INCEPTION = date(2020, 6, 2)
# 本平台临时公告一般登记在主代码。用确认同时列出主代码和 C 的概要更新检查查询是否仍有效。
CONTROL = "FA010080"
CONTROL_DAY = date(2026, 5, 29)
CONTROL_ID = 1496357
# upload_inforeport_query.do 分类表。FC130050 为非货币基金分红公告，FC000 为更正公告。
TEMP, DIV, CORRECTION = "FC", "FC130050", "FC000"
SEARCHES = ((PARENT, CONTROL), (PARENT, TEMP), (PARENT, DIV), (PARENT, CORRECTION), (CODE, TEMP), (CODE, DIV))
# 主码 FC 自合同生效日起已知两条非空记录，保留校验基准以识别筛选失效、截断、分类迁移或撤换。
ANCHORS = {528781: ("FC200030", "2021-01-21", "代销机构"), 293848: ("FC190090", "2020-06-06", "日常申购")}
PAGE_SIZE = 20


def _check(ok, reason="EID_DIV_SCHEMA"):
    if not ok:
        raise ValueError(reason)


def _unique(pairs):
    obj = dict(pairs)
    _check(len(obj) == len(pairs), "EID_DIV_DUPLICATE_KEY")
    return obj


def _invalid(_):
    raise ValueError("EID_DIV_NUMBER")


def params(code: str, report: str, end: date) -> dict[str, str]:
    _check((code, report) in SEARCHES and type(end) is date and end >= CONTROL_DAY, "EID_DIV_QUERY")
    start = INCEPTION
    if report == CONTROL:
        _check(end == CONTROL_DAY, "EID_DIV_QUERY")
        start = date(2026, 5, 28)
    fields = dict(sEcho=1, iDisplayStart=0, iDisplayLength=PAGE_SIZE, fundType="", reportType=report,
                  reportYear="", fundCompanyShortName="", fundCode=code, fundShortName="",
                  startUploadDate=start.isoformat(), endUploadDate=end.isoformat())
    return {"aoData": json.dumps([dict(name=k, value=v) for k, v in fields.items()], separators=(",", ":"))}


def validate_params(args) -> tuple[str, str, date, date]:
    """只接受这只基金的固定目录查询，不接受任意关键词、未指定代码或任意分页。"""
    _check(type(args) is dict and set(args) == {"aoData"} and type(args["aoData"]) is str
           and len(args["aoData"]) <= 1024, "EID_DIV_QUERY")
    try:
        values = json.loads(args["aoData"], object_pairs_hook=_unique)
        fields = _unique([(v["name"], v["value"]) for v in values])
        start, end = (date.fromisoformat(fields[k]) for k in ("startUploadDate", "endUploadDate"))
        code, report = fields["fundCode"], fields["reportType"]
        _check(args == params(code, report, end), "EID_DIV_QUERY")
        return code, report, start, end
    except (LookupError, TypeError, ValueError, RecursionError) as exc:
        raise ValueError("EID_DIV_QUERY") from exc


def _notice(item, code, report, start, end, seen):
    _check(item["fundCode"] in {code, PARENT} and type(item["fundId"]) is int and item["fundId"] == FUND_ID
           and item["fundShortName"] == SHORT and item["organName"] == "华夏"
           and item["isShowInfo"] == "1", "EID_DIV_IDENTITY")
    for k in ("uploadInfoId", "uploadInfoDetailId"):
        _check(type(item[k]) is int and item[k] > 0, "EID_DIV_IDENTITY")
    kind, title, description = (item[k] for k in ("reportCode", "reportName", "reportDesp"))
    _check(all(type(v) is str and v.strip() and len(v) <= 500 for v in (kind, title, description)))
    _check((report == TEMP and re.fullmatch(r"FC[0-9]{3,6}", kind)) or kind == report, "EID_DIV_CATEGORY")
    _check(type(item["correctionsNum"]) is int and item["correctionsNum"] >= 0, "EID_DIV_CORRECTION")
    # 官网参数名为 UploadDate，实测筛选的是送出日。如 528781 在 1 月 20 日上传，查询 1 月 21 日命中。
    sent, uploaded = (date.fromisoformat(item[k]) for k in ("reportSendDate", "uploadDate"))
    _check(str(sent) == item["reportSendDate"] and str(uploaded) == item["uploadDate"]
           and start <= sent <= end <= seen.astimezone(ZONE).date()
           and INCEPTION <= uploaded <= seen.astimezone(ZONE).date(), "EID_DIV_DATES")
    suspected = kind.startswith("FC130") or bool(re.search("分红|分配|派息|除息|红利|收益支付", title + description))
    return dict(announcement_id=item["uploadInfoId"], detail_id=item["uploadInfoDetailId"],
                fund_code=item["fundCode"], title=title, category=kind, description=description,
                sent_on=str(sent), uploaded_on=str(uploaded), corrections=item["correctionsNum"],
                possible_dividend=suspected)


def _parse(raw, seen, args):
    _check(type(raw) is bytes and 0 < len(raw) <= LIMIT, "EID_DIV_SIZE")
    _check(type(seen) is datetime and seen.utcoffset() is not None, "EID_DIV_CLOCK")
    code, report, start, end = validate_params(args)
    _check(end <= seen.astimezone(ZONE).date(), "EID_DIV_DATES")
    try:
        doc = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique, parse_constant=_invalid)
        _check(type(doc) is dict and set(doc) == {"sEcho", "iTotalRecords", "iTotalDisplayRecords", "aaData"})
        total, shown, echo, data = (doc[k] for k in ("iTotalRecords", "iTotalDisplayRecords", "sEcho", "aaData"))
        # 当前每个范围最多两项。记录增加到多页、返回局部列表或未知状态时停止，不能据首页推断完整。
        _check(all(type(v) is int for v in (total, shown, echo)) and echo == 1 and type(data) is list
               and 0 <= total == shown == len(data) <= PAGE_SIZE, "EID_DIV_PAGE")
        rows = [_notice(item, code, report, start, end, seen) for item in data]
        _check(all(len({r[k] for r in rows}) == total for k in ("announcement_id", "detail_id")),
               "EID_DIV_DUPLICATE")
        return rows
    except (LookupError, TypeError, OverflowError, RecursionError, UnicodeError) as exc:
        raise ValueError("EID_DIV_SCHEMA") from exc


def _identity(rows):
    found = [r for r in rows if r["announcement_id"] == CONTROL_ID and r["title"].startswith(PARENT + "_" + CODE + "_")
             and SHORT + "C" in r["title"] and "基金产品资料概要更新" in r["title"]
             and r["sent_on"] == str(CONTROL_DAY) and not r["corrections"]]
    _check(len(found) == 1, "EID_DIV_CONTROL")
    return found[0]


def _control(rows):
    present = {r["announcement_id"]: r for r in rows}
    for key, (kind, day, label) in ANCHORS.items():
        item = present.get(key)
        _check(item and item["category"] == kind and item["sent_on"] == day and label in item["title"],
               "EID_DIV_HISTORY")


def collect(through: date, get_page) -> dict:
    """同主码和 C 份额分别核查。目录没有命中只说明这些查询的结果，不给同步器签零或更新水位。"""
    _check(type(through) is date and through >= CONTROL_DAY, "EID_DIV_DATES")
    queries, notices, flags = [], {}, set()
    previous = None
    for code, report in SEARCHES:
        args = params(code, report, CONTROL_DAY if report == CONTROL else through)
        raw, seen = get_page(args)
        rows = _parse(raw, seen, args)
        _check(previous is None or seen >= previous, "EID_DIV_CLOCK")
        previous = seen
        queries.append(dict(code=code, category=report, count=len(rows), sha256=sha256(raw).hexdigest(),
                            received_at=seen.isoformat()))
        if report == CONTROL:
            identity = _identity(rows)
            continue
        if (code, report) == (PARENT, TEMP):
            _control(rows)
        for row in rows:
            key = row["announcement_id"]
            _check(notices.setdefault(key, row) == row, "EID_DIV_CONFLICT")
            # 新公告、改版、未知分类和收益分配线索须核原件和 C 的适用范围。绝不由标题推断金额或除息日。
            if key not in ANCHORS or row["possible_dividend"] or row["corrections"] or report == CORRECTION:
                flags.add(key)
    return dict(fund_code=CODE, parent_code=PARENT, fund_id=FUND_ID, through=through.isoformat(),
                status="REVIEW_REQUIRED" if flags else "NO_MATCHING_NOTICE", identity=identity,
                notices=list(notices.values()), flags=sorted(flags), queries=queries)
