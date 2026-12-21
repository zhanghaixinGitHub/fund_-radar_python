"""复验历史中债样本、华宝跨市规则和人工查到的公开出处。离线重放，不改原回执。"""

import json
import math
import re
from datetime import datetime
from hashlib import sha256
from io import BytesIO
from pathlib import Path
from urllib.parse import quote, urlsplit
from zoneinfo import ZoneInfo

from bs4 import BeautifulSoup
from pypdf import PdfReader

from app.commands.fund_daily_inventory_audit import DAY, PROJECT, _load
from app.services.direction_1d_protocol import ZONE, calendar, canonical, digest
from app.services.fund_exposure_common import now
from app.services.original_downloads import read_original_receipt
from app.services.prediction_daily_guidance import scheduled_information_cutoff
from app.services.prediction_trial_v2 import storage_check

ROOT = PROJECT / ".local-runs"
BASE = ROOT / "daily-recovery/reports" / DAY
CHINABOND = "https://yield.chinabond.com.cn/cbweb-mn/indices/"
DB_URL = "https://www.dbfund.com.cn/upload/pdf/1796001002132-" + quote(
    "德邦鑫星价值灵活配置混合型证券投资基金（德邦鑫星价值C份额）基金产品资料概要更新.pdf")
MIRROR = "https://vip.stock.finance.sina.com.cn/fund/go.php/vAkFundInfo_JJGKXX/q/{}.phtml"
FUND = "华宝纳斯达克精选股票型发起式证券投资基金（QDII）"
MONTHLY_ID = "2c9081e50e8767dc010e879387370009"
DISCLOSURE_ID = "2c90818811afed8d0111c0c672b31578"
OLD = ROOT / "daily-prediction-20261210-fund-002112"
TARGET = "2026-12-15"


def _original(folder, url, kind, cutoff, expected=None):
    # 共用下载回执只存请求摘要。重算网址绑定，不能把转载网页算作管理人原件。
    request = digest(dict(url=url, kind=kind, params=None, version=None))
    if expected is not None and request != expected:
        raise ValueError("F01_SOURCE_CHANGED")
    saved = _load(folder / "supplement-original-receipts" / (request + ".json"))
    raw, receipt = read_original_receipt(request, kind, 256 * 1024)
    if (any(saved[k] != receipt[k] for k in ("request_hash", "file", "sha256", "byte_count"))
            or sha256(raw).hexdigest() != saved["sha256"] or len(raw) != saved["byte_count"]):
        raise ValueError("F01_ORIGINAL_CHANGED")
    seen = datetime.fromisoformat(receipt["received_at"])
    return raw, dict(url=url, request_hash=request, sha256=saved["sha256"], bytes=len(raw),
                     received_at=seen.isoformat(), received_by_cutoff=seen <= cutoff)


def _benchmark(page, profile):
    expected = "中国战略新兴产业成份指数收益率*85%+中债-综合全价(总值)指数收益率*15%"
    if (not all(v in page for v in ("下属基金简称德邦鑫星价值C下属基金交易代码002112",
                                    "送出日期：2026年11月30日", "业绩比较基准" + expected))
            or profile["benchmark"].replace("×", "*") != expected
            or profile["market_references"]["CBA00203"] != CHINABOND + "single_index_query"):
        raise ValueError("F01_BENCHMARK_IDENTITY")


def _sample(series):
    response = series["response"]
    params = series["params"]
    if (series["status"] != 200 or series["url"] != CHINABOND + "singleIndexQueryResult"
            or params["indexid"] != MONTHLY_ID or params["zslxt"] != "QJZS" or params["zslxt1"] != "QJZS"
            or params["qxlxt"] != "00" or params["ltcslx"] != "00" or response["dqcList"] != ["00"]
            or response["dqcName"] != {"00": "总值"} or response["name"] != ""):
        raise ValueError("F01_BOND_SERIES_IDENTITY")
    points = response["QJZS_00"]
    days = ["2026-12-08", "2026-12-09", TARGET]
    stamps = [str(int(datetime.fromisoformat(day).replace(tzinfo=ZONE).timestamp()) * 1000) for day in days]
    if max(points, key=int) != stamps[1] or stamps[2] in points:
        raise ValueError("F01_BOND_RANGE_CHANGED")
    for stamp in stamps[:2]:
        value = points.get(stamp)
        if type(value) not in (float, int) or not math.isfinite(value) or value <= 0:
            raise ValueError("F01_BOND_POINT_MISSING")
    return dict(url=series["url"], received_at=series["received_at"], receipt_hash=digest(series),
                indexid=params["indexid"], metric="QJZS_00", unit="指数点", timezone="Asia/Shanghai",
                positive_samples=days[:2], required_date_present=False, returned_name=None,
                identity="原响应名称为空。项目月度计算和债券披露校验中全价总值的内部编号不同，待查官方对照。",
                other_indexid=DISCLOSURE_ID, old_quote_accepted=False)


def _bond(folder, profile, row, cutoff):
    raw, pdf = _original(folder, DB_URL, "pdf", cutoff)
    _benchmark(re.sub(r"\s+", "", PdfReader(BytesIO(raw)).pages[0].extract_text()), profile)
    old = _load(OLD / "supplement-funds/002112.json")
    prior, = [i for i in old["items"] if i["field"] == row["field"]]
    manual = OLD / "source-rechecks/manual-review-evidence.json"
    source = OLD / "source-rechecks/chinabond-cba00203-series.json"
    link = _load(manual)
    if (row["required_date"] != TARGET or row["observations"]["quote_date"] != "2026-12-09"
            or prior["required_date"] != "2026-12-09" or prior["fund_code"] != "002112" or link["fund_code"] != "002112"
            or old["day"] != "2026-12-10" or old["fund_code"] != "002112"
            or Path(prior["evidence_ref"]) != manual
            or sha256(manual.read_bytes()).hexdigest() != prior["evidence_sha256"]
            or Path(link["chinabond_receipt"]) != source):
        raise ValueError("F01_OLD_BOND_LINK")
    series = _load(source)
    if digest(series) != "0bdd64b7a0419bb5d5388afc0dc09af1d664a89147cb7a01f95eb135ed4c941a":
        raise ValueError("F01_OLD_SERIES_CHANGED")
    return dict(code="002112", field=row["field"], required_date=TARGET, status="IDENTITY_AND_PERMISSION_PENDING",
                benchmark="中债-综合全价(总值)指数", benchmark_weight_pct=15, published_date="2026-11-30",
                product_summary=pdf, sample=_sample(series), target_close=None,
                code_notice="https://paper.cnstock.com/html/2026-10/31/content_2284965.htm",
                code_notice_date="2026-10-31", legal_url=CHINABOND + "single_index_query?locale=zh_CN",
                directory_probe=dict(url=CHINABOND + "tree?locale=zh_CN", http=404,
                                     received_at="2026-12-16T16:54:07.365926+08:00"),
                permission="中债查询页说明将指数数据用于业绩比较基准、开发演绎产品等须书面申请。"
                           "未核本项目许可，未新取行情或复制序列。确认许可、代码对应、同版时点后再核目标日。")


def _clauses(prospectus, notice, profile):
    if not all(k in prospectus for k in (
        "流水号5735902基金代码017437公告日期2026-12-02", FUND + "招募说明书（更新）", "C类基金份额",
        "本基金投资的主要境外市场同时开放交易的工作日为本基金的开放日", profile["valuation_clause"],
        profile["fx_clause"], "本基金的估值日为本基金相关的证券交易场所的交易日", "人民币汇率中间价",
    )):
        raise ValueError("F01_C_PROSPECTUS")
    if not all(k in notice for k in (
        "流水号5766826基金代码017436公告日期2026-12-10", FUND + "2027年开放日的提示性公告",
        "美国纳斯达克证券交易所", "与上海证券交易所、深圳证券交易所休市日一起构成", "非开放日",
    )):
        raise ValueError("F01_OPEN_NOTICE")
    dates = re.findall(r"(2027-\d\d-\d\d)\*", notice)
    if len(dates) != 9 or dates != sorted(set(dates)) or dates[0] != "2027-01-18":
        raise ValueError("F01_NOTICE_DATES")
    return dates


def _cross_market(folder, profile, row, cutoff):
    path = folder / "worker-evidence/017437/derived/cutoff-source-and-business-review.json"
    review = _load(path)
    if (row["required_date"] != DAY or Path(row["evidence_ref"]) != path
            or sha256(path.read_bytes()).hexdigest() != row["evidence_sha256"]
            or review["fund_code"] != "017437" or review["cutoff"] != cutoff.isoformat()
            or review["job_id"] != row["observations"]["job_id"]):
        raise ValueError("F01_CROSS_MARKET_LINK")
    sources, bodies = {}, {}
    for label, serial in (("fund-prospectus-2026", "5735902"), ("open-2027", "5766826")):
        request = review["originals_shared"][label]
        raw, sources[label] = _original(folder, MIRROR.format(serial), "html", cutoff, request)
        html = BeautifulSoup(raw.decode("gb18030"), "html.parser")
        bodies[label] = re.sub(r"\s+", "", "".join(html.stripped_strings))
    dates = _clauses(bodies["fund-prospectus-2026"], bodies["open-2027"], profile)
    official, = [s["url"] for s in row["public_sources"] if urlsplit(s["url"]).hostname == "www.fsfund.com"]
    business = _load(folder / "fund-business/017437/business-status.json")
    period, = [p for p in business["periods"] if p["horizon"] == "T20_V1"]
    if (business["identity"]["job_id"] != review["job_id"] or business["fund_code"] != "017437"
            or period["status"] != "ESTIMATED_SAVED" or period["counts_as_dated_forecast"] is not False
            or period["estimated_end_date"] != "2027-01-15"):
        raise ValueError("F01_ESTIMATE_CHANGED")
    close = datetime(2026, 12, 24, 13, tzinfo=ZoneInfo("America/New_York"))
    return dict(code="017437", field=row["field"], required_date=DAY, status="VALUATION_SCHEDULE_PENDING",
                samples=sources, prospectus_date="2026-12-02", notice_date="2026-12-10",
                notice_page_share="017436", notice_non_open_dates=dates, manager_pdf_reference=official,
                manager_pdf_verified=False, scope="招募书来自 C 类转载页。开放日公告取自 A 类转载页，正文涉及本基金。"
                "未以转载替代管理人原件，也未仅凭 A 类页确认 C 类申赎。",
                valuation="相关交易场所交易日及法规要求披露净值的非交易日。以估值日人民币汇率中间价折算。",
                dealing="沪深与主要境外市场同开并核临时暂停。开放日公告不能确立估值日。",
                nyse_notice="https://ir.theice.com/press/news-details/2025/"
                            "NYSE-Group-Announces-2026-2027-and-2028-Holiday-and-Early-Closings-Calendar/",
                nyse_notice_date="2025-12-23", nyse_early_close=close.isoformat(),
                beijing_close=close.astimezone(ZONE).isoformat(),
                nasdaq_notice="https://www.nasdaqtrader.com/TraderNews.aspx?id=UTP2026-37",
                nasdaq_notice_date="2026-12-15", nasdaq_notice_by_cutoff=None,
                us_closed=["2026-12-25", "2027-01-01"], cn_calendar_last_session=str(calendar()[0][-1]),
                estimated_t20=period["estimated_end_date"], verified_t20=None,
                next_step="元旦美股休市，即使转载表没列也不能当成开放日。补核沪深跨年安排、本基金适用估值日及临时公告。")


def review():
    path = BASE / "inventory-audit.json"
    if path.resolve() != path.absolute() or path.stat().st_size > 200_000:
        raise ValueError("F01_INDEX_PATH")
    index = json.loads(path.read_bytes())
    rows = []
    for code, field, check in (("002112", "CLOSE:CBA00203", _bond), ("017437", "VALUATION_CALENDAR", _cross_market)):
        folder = ROOT / f"daily-prediction-20261216-fund-{code}"
        ledger = _load(folder / f"supplement-funds/{code}.json")
        cutoff = scheduled_information_cutoff(ledger["window"], code)
        row, = [i for i in ledger["items"] if i["field"] == field]
        if (digest(ledger) != index["inputs"][code]["receipt_hash"] or ledger["day"] != index["day"]
                or ledger["day"] != DAY or ledger["fund_code"] != code or row["fund_code"] != code
                or row["status"] != "REVIEW_REQUIRED" or cutoff.isoformat() != DAY + "T00:30:00+08:00"):
            raise ValueError("F01_BOUND_RECEIPT")
        rows.append(check(folder, _load(folder / "fund-profiles.json")[code], row, cutoff))
    return dict(day=DAY, cutoff=cutoff.isoformat(), rows=rows, production_accepted=0,
                scope="原批次限量复核。公开网页核查为 12 月 16 日人工记录，重放只验证本地证据，不重复联网。")


def main():
    since = now().replace(hour=0, minute=0, second=0, microsecond=0).isoformat()
    storage_check(since)
    result = review()
    path = BASE / "f01-bond-calendar.json"
    if path.absolute() != path.resolve():
        raise ValueError("F01_OUTPUT_PATH")
    raw = canonical(result).encode()
    storage_check(since)
    if not path.exists():
        with path.open("xb") as stream:
            stream.write(raw)
    if path.read_bytes() != raw:
        raise ValueError("F01_REPORT_CHANGED")
    print(canonical({row["code"]: row["status"] for row in result["rows"]}))


if __name__ == "__main__":
    main()
