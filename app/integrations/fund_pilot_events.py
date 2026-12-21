"""受限长度的动态查询。保留目录身份和原字段，区分公告、交易、报告及计划日期。"""

import json
import math
import re
from datetime import date, datetime, timedelta
from urllib.parse import urlencode, urlsplit
from zoneinfo import ZoneInfo

from bs4 import BeautifulSoup

from app.integrations.fund_pilot_profiles import topics
from app.services.direction_1d_protocol import ZONE

EASTERN = ZoneInfo("America/New_York")
DATA = "https://datacenter-web.eastmoney.com/api/data/v1/get?"
REPORT = "https://reportapi.eastmoney.com/report/list?"
NOTICE = "https://np-anotice-stock.eastmoney.com/api/security/ann?"
FLASH = (
    "https://np-listapi.eastmoney.com/comm/web/getFastNewsList?"
    "client=web&biz=web_724&fastColumn=102&pageSize=50&sortEnd=0&req_trace=fundradar"
)
BIS = (
    "https://www.federalregister.gov/api/v1/documents.json?"
    "conditions[agencies][]=industry-and-security-bureau&per_page=15&order=newest"
)
# 第一列为接口名，第二列是证券键，第三列是排序字段，最后一列只允许公开索引和选定指标。
TABLES = {
    "survey": (
        "RPT_ORG_SURVEYNEW",
        "SECURITY_CODE",
        "NOTICE_DATE",
        "RECEIVE_START_DATE,RECEIVE_END_DATE,RECEIVE_WAY_EXPLAIN,RECEIVE_OBJECT,RECEPTIONIST,NUM",
    ),
    "calendar": ("RPT_STOCKCALENDAR", "SECURITY_CODE", "NOTICE_DATE", "INFO_CODE,EVENT_TYPE,LEVEL1_CONTENT"),
    "earnings": (
        "RPT_LICO_FN_CPD",
        "SECURITY_CODE",
        "NOTICE_DATE",
        "REPORTDATE,UPDATE_DATE,BASIC_EPS,TOTAL_OPERATE_INCOME,PARENT_NETPROFIT,MGJYXJJE,XSMLL",
    ),
    "cashflow": (
        "RPT_F10_FINANCE_GCASHFLOW",
        "SECURITY_CODE",
        "NOTICE_DATE",
        "REPORT_DATE,UPDATE_DATE,SALES_SERVICES,NETCASH_OPERATE,CONSTRUCT_LONG_ASSET",
    ),
    "balance": (
        "RPT_F10_FINANCE_GBALANCE",
        "SECURITY_CODE",
        "NOTICE_DATE",
        "REPORT_DATE,UPDATE_DATE,ACCOUNTS_RECE,INVENTORY",
    ),
    "express": (
        "RPT_FCI_PERFORMANCEE",
        "SECURITY_CODE",
        "NOTICE_DATE",
        "REPORT_DATE,UPDATE_DATE,BASIC_EPS,TOTAL_OPERATE_INCOME,PARENT_NETPROFIT",
    ),
    "guidance": (
        "RPT_PUBLIC_OP_NEWPREDICT",
        "SECURITY_CODE",
        "NOTICE_DATE",
        "REPORT_DATE,PREDICT_FINANCE,PREDICT_AMT_LOWER,PREDICT_AMT_UPPER,ADD_AMP_LOWER,ADD_AMP_UPPER",
    ),
    "buybacks": (
        "RPTA_WEB_GETHGLIST_NEW",
        "DIM_SCODE",
        "NOTICEDATE",
        "UPDATEDATE,REPURPROGRESS,REPURSTARTDATE,REPURENDDATE,FINISHDATE,REPURAMOUNTLIMIT,REPURAMOUNT,REPURNUM",
    ),
    "holders": ("RPT_F10_EH_HOLDERNUM", "SECURITY_CODE", "NOTICE_DATE", "END_DATE,HOLDER_TOTAL_NUM,TOTAL_NUM_RATIO"),
    "unlock": (
        "RPT_LIFT_STAGE",
        "SECURITY_CODE",
        "FREE_DATE",
        "CURRENT_FREE_SHARES,ABLE_FREE_SHARES,FREE_SHARES_TYPE,FREE_RATIO",
    ),
    "blocks": ("RPT_DATA_BLOCKTRADE", "SECURITY_CODE", "TRADE_DATE", "DEAL_PRICE,DEAL_VOLUME,DEAL_AMT,PREMIUM_RATIO"),
    "margin": ("RPTA_WEB_RZRQ_GGMX", "SCODE", "DATE", "RZYE,RQYL,RZRQYE,RZMRE,RZCHE,RZJME"),
    "valuation": (
        "RPT_VALUEANALYSIS_DET",
        "SECURITY_CODE",
        "TRADE_DATE",
        "CHANGE_RATE,CLOSE_PRICE,PE_TTM,PB_MRQ,TOTAL_MARKET_CAP",
    ),
    "us_financials": (
        "RPT_USF10_FN_GMAININDICATOR",
        "SECURITY_CODE",
        "NOTICE_DATE",
        "REPORT_DATE,DATE_TYPE,REPORT_TYPE,CURRENCY,OPERATE_INCOME,PARENT_HOLDER_NETPROFIT,"
        "BASIC_EPS,GROSS_PROFIT_RATIO,ACCOUNTS_RECE_TR,INVENTORY_TR",
    ),
    "us_issuers": (
        "RPT_USF10_INFO_ORGPROFILE",
        "SECURITY_CODE",
        "SECURITY_CODE",
        "ORG_EN_ABBR,ORG_WEB,BELONG_MARKET,BELONG_INDUSTRY",
    ),
}


def day(value):
    return str(date.fromisoformat(value[:10]))


def fund_announcements(raw, code):
    doc = json.loads(raw)
    if (
        doc["ErrCode"] != 0
        or doc["PageIndex"] != 1
        or not isinstance(doc["Data"], list)
        or not len(doc["Data"]) <= doc["TotalCount"]
        or len(doc["Data"]) > 100
    ):
        raise ValueError("FUND_CATALOG_FORMAT")
    result = {}
    for row in doc["Data"]:
        identifier = row["ID"]
        if row["FUNDCODE"] != code or not re.fullmatch(r"AN\d{18}", identifier) or identifier in result:
            raise ValueError("FUND_CATALOG_IDENTITY")
        title = row["TITLE"][:140]
        result[identifier] = {
            "article_id": identifier,
            "fund": code,
            "title_hint": title,
            "category": row["NEWCATEGORY"],
            "published_date": day(row["PUBLISHDATEDesc"]),
            "stage_hints": stages(title),
            "url": f"https://fund.eastmoney.com/gonggao/{code},{identifier}.html",
            "catalog_total": doc["TotalCount"],
        }
    return list(result.values())


def table_url(kind, symbols, cutoff):
    report, key, order, fields = TABLES[kind]
    quoted = ",".join(f'"{symbol}"' for symbol in sorted(symbols))
    query = f"({key} in ({quoted}))"
    if kind == "survey":
        # 每场调研按参与机构拆行，选目录首行避免一场会议挤掉其他公司。并非全体参会名单。
        query += "(NUMBERNEW=1)"
    if kind in {"unlock", "calendar"}:
        query += f"({order}<='{cutoff.date() + timedelta(days=60)}')"
    elif order != key:
        query += f"({order}<'{cutoff.date()}')"
    if order != key:
        days = 550 if order in ("NOTICE_DATE", "NOTICEDATE") and kind != "calendar" else 90
        query += f"({order}>='{cutoff.date() - timedelta(days=days)}')"
    return DATA + urlencode(
        {
            "reportName": report,
            "columns": ",".join(dict.fromkeys([key, order, fields])),
            "filter": query,
            "pageNumber": 1,
            "pageSize": 300 if kind == "valuation" else 80,
            "sortColumns": order,
            "sortTypes": -1,
        }
    )


def table_rows(raw, kind, symbols, cutoff):
    doc = json.loads(raw)
    if doc["success"] is not True:
        raise ValueError("REPORT_REJECTED")
    _, key, order, fields = TABLES[kind]
    output = []
    for item in doc["result"]["data"]:
        if item[key] not in symbols or not any(f in item for f in fields.split(",")):
            raise ValueError("REPORT_SCOPE")
        row = {"symbol": item[key]}
        for name in fields.split(","):
            v = item.get(name)
            if v is None:
                continue
            if name in ("CHANGE_RATE", "PE_TTM", "PB_MRQ", "CLOSE_PRICE"):
                v = float(v)
                if not math.isfinite(v):
                    raise ValueError("INVALID_MARKET_NUMBER")
            if name == "ORG_WEB" and not re.fullmatch(r"(?:https?://)?[a-zA-Z0-9.-]+/?", v):
                continue
            if name == "RECEIVE_OBJECT" and not re.search("证券|基金|资管|投资|保险|银行|公司|资本|信托|资产", v):
                continue
            row[name] = v[:140] if isinstance(v, str) else v
        if kind == "us_issuers":
            row["filings_lookup"] = "https://www.sec.gov/edgar/search/#/q=" + row["symbol"]
            row["filings_status"] = "ORIGINAL_REVIEW_REQUIRED"
        if kind == "survey":
            row["participants_complete"] = False
        if order != key:
            stamp = day(item[order])
            if kind in {"unlock", "calendar"}:
                # 日历日期并非发布日期，即便事项日期已到也不能证明实际完成。
                row.update(event_date=stamp, stage="SCHEDULE_ONLY")
            elif order in ("NOTICE_DATE", "NOTICEDATE"):
                row["published_date"] = max(
                    [stamp] + [day(row[k]) for k in ("UPDATE_DATE", "UPDATEDATE") if row.get(k)]
                )
                row["notice_date"] = stamp
            else:
                if stamp >= str(cutoff.date()):
                    continue
                row["trade_date"] = stamp
        output.append(row)
    return output


def stages(title):
    groups = {
        "更正": "更正|修订|补充公告",
        "计划": "预案|计划|拟|意向|框架协议",
        "审批": "审议|通过|批复|获批",
        "订单": "中标|签订|采购|合同",
        "交付": "交付|出货|验收|量产",
        "收款": "回款|收款|应收",
        "回购": "回购",
        "股东变动": "减持|增持|权益变动",
        "风险": "终止|延期|诉讼|处罚|风险|下修",
        "业绩": "季报|季度报告|年度报告|预告|快报",
        "交流": "调研|投资者关系|说明会",
        "开放安排": "开放日|非交易日|休市|交易日历",
        "交易限制": "限额|大额|暂停|恢复|申购|赎回|转换",
        "产品变更": "基金经理|费率|合同变更|分红|折算|清算",
    }
    return [k for k, pattern in groups.items() if re.search(pattern, title)]


def announcements(raw, symbols):
    doc = json.loads(raw)
    if doc["success"] != 1:
        raise ValueError("NOTICE_SERVICE")
    output = {}
    for a in doc["data"]["list"]:
        identifier = a["art_code"]
        if not re.fullmatch(r"AN\d{12,24}", identifier):
            raise ValueError("NOTICE_ID")
        for issuer in a["codes"]:
            symbol = issuer["stock_code"]
            if symbol not in symbols:
                continue
            title = a["title"][:140]
            row = {
                "symbol": symbol,
                "article_id": identifier,
                "title_hint": title,
                "stage_hints": stages(title),
                "notice_date": day(a["notice_date"]),
                "url": f"https://data.eastmoney.com/notices/detail/{symbol}/{identifier}.html",
            }
            if stamp := a.get("display_time"):
                row["published_at"] = (
                    datetime.strptime(stamp[:19], "%Y-%m-%d %H:%M:%S").replace(tzinfo=ZONE).isoformat()
                )
            output[symbol, identifier] = row
    if doc["data"]["list"] and not output:
        raise ValueError("NOTICE_SCOPE")
    return list(output.values())


def report_url(code, cutoff, industry):
    return REPORT + urlencode(
        {
            "qType": int(industry),
            "industryCode" if industry else "code": code,
            "pageSize": 25,
            "pageNo": 1,
            "beginTime": cutoff.date() - timedelta(days=180),
            "endTime": cutoff.date(),
        }
    )


def research(raw, code, industry):
    out = {}
    for item in json.loads(raw)["data"]:
        if item["industryCode" if industry else "stockCode"] != code:
            raise ValueError("RESEARCH_SCOPE")
        identifier = item["infoCode"]
        if not re.fullmatch(r"AP\d{12,24}", identifier):
            raise ValueError("RESEARCH_ID")
        stamp = day(item["publishDate"])
        row = {
            "article_id": identifier,
            "published_date": stamp,
            "title_hint": item["title"][:140],
            "institution": item["orgName"],
            "institution_id": item["orgCode"],
            "authors": (item.get("researcher") or "")[:100],
            "industry" if industry else "symbol": code,
            "url": "https://data.eastmoney.com/report/info/" + identifier + ".html",
        }
        if not industry:
            row["eps_by_year"] = {
                str(int(stamp[:4]) + i): item[k]
                for i, k in enumerate(("predictThisYearEps", "predictNextYearEps", "predictNextTwoYearEps"))
                if item.get(k) not in (None, "")
            }
            row["rating"] = item.get("emRatingName")
            row["previous_rating"] = item.get("lastEmRatingName")
        out[identifier] = row
    return list(out.values())


def bulletin_index(raw):
    """同一截点只取一次公开快讯目录，缓存有限标题和证券编号，不含任务私有数据。"""
    doc = json.loads(raw)
    if str(doc["code"]) != "1":
        raise ValueError("FLASH_SERVICE")
    output = []
    for item in doc["data"]["fastNewsList"]:
        title = item["title"][:140]
        if not isinstance(title, str) or not re.fullmatch(r"\d{14,22}", item["code"]):
            continue
        stamp = datetime.strptime(item["showTime"], "%Y-%m-%d %H:%M:%S").replace(tzinfo=ZONE)
        output.append(
            {
                "title_hint": title,
                "symbols": [s for s in item.get("stockList") or [] if isinstance(s, str)],
                "published_at": stamp.isoformat(),
                "url": "https://finance.eastmoney.com/a/" + item["code"] + ".html",
            }
        )
    return output


def select_bulletins(rows, code, symbols):
    """从公开索引中只返回本基金的关键词及实际观察名单命中。"""
    output = []
    for row in rows:
        matches = [s for s in row["symbols"] if s in symbols]
        if matches or topics(code, row["title_hint"]):
            output.append({**row, "symbols": matches})
    return output


def bulletin(raw, code, symbols):
    return select_bulletins(bulletin_index(raw), code, symbols)


def restrictions(raw):
    out = []
    for item in json.loads(raw)["results"]:
        url = item["html_url"]
        if (
            urlsplit(url).netloc != "www.federalregister.gov"
            or not url.startswith("https://")
            or not any(a.get("slug") == "industry-and-security-bureau" for a in item["agencies"])
        ):
            raise ValueError("BIS_IDENTITY")
        out.append(
            {
                "document_id": item["document_number"],
                "title_hint": item["title"][:140],
                "published_date": day(item["publication_date"]),
                "url": url,
                "agency": "BIS",
                "kind": item["type"],
                "effective_on": item.get("effective_on"),
            }
        )
    return out


def us_news(raw, symbol, name):
    page = BeautifulSoup(raw.decode("gb18030", "replace"), "html.parser")
    if not page.title or f"({symbol})" not in page.title.text:
        raise ValueError("US_DIRECTORY_IDENTITY")
    alias = page.title.text.split(f"({symbol})")[0].strip().removesuffix("公司")
    rows = {}
    for a in page.select("li .link a[href]"):
        url = urlsplit(a["href"])
        if url.netloc != "finance.sina.com.cn" or not re.fullmatch(r"/[\w./-]+/doc-[\w-]+\.shtml", url.path):
            continue
        label = a.get_text(strip=True)[:140]
        # 只保留本股票栏目中的名称命中。月日是展示提示，不能由链接推出年份。
        if not (
            (name != symbol and name and name in label)
            or (len(alias) > 1 and alias in label)
            or re.search(rf"(?<![A-Z]){re.escape(symbol)}(?![A-Z])", label, re.I)
        ):
            continue
        rows[url.path] = {
            "symbol": symbol,
            "title_hint": label,
            "url": "https://finance.sina.com.cn" + url.path,
            "stage_hints": stages(label),
        }
    return list(rows.values())[:10]
