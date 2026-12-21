"""只提取逐行可核的原报告和已授权交易所交付的实际交易状态。计划日历不能独自放行。"""

import re
from datetime import date, datetime, timedelta
from decimal import Decimal

from app.services.fund_daily_market_clock import NEW_YORK, us_close
from app.services.fund_evidence_index import day, stamp


def _require(ok, reason):
    if not ok:
        raise ValueError(reason)


def disclosure(doc):
    data = doc["data"]
    title = re.fullmatch(r"华宝纳斯达克精选股票型发起式证券投资基金\(QDII\)(20\d\d)年第([1-4])季度报告",
                         data["notice_title"])
    _require(doc["success"] == 1 and title and re.fullmatch(r"AN[0-9]{18}", data["art_code"])
             and any(s["stock"] == "017437" and s["short_name"].endswith("(QDII)C") for s in data["security"]),
             "OVERSEAS_REPORT_IDENTITY")
    end = title[1] + ("-03-31", "-06-30", "-09-30", "-12-31")[int(title[2]) - 1]
    published = day(data["notice_date"][:10])
    body = data["notice_content"]
    compact = re.sub(r"\s+", "", body)
    _require("017437" in compact and end < published and datetime.strptime(end, "%Y-%m-%d").strftime(
        "%Y年%m月%d日").replace("年0", "年") in compact[:150] and body.count("5.4.1") == 1,
        "OVERSEAS_REPORT_PERIOD")
    table = body.split("5.4.1", 1)[1].split("\n5.5 ", 1)
    _require(len(table) == 2 and "前十名股票及存托凭证" in table[0] and "净值比例" in table[0], "OVERSEAS_TABLE")
    lines = [line for line in table[0].splitlines() if line.strip()]
    companies = []
    for idx, line in enumerate(lines):
        match = re.fullmatch(r"\s*(\d{1,2})\s+.*?美国\s+美国\s+([\d,]+)\s+([\d,]+\.\d\d)\s+(\d+\.\d+)\s*", line)
        if not match:
            continue
        _require(int(match[1]) == len(companies) + 1 and Decimal(match[3].replace(",", "")) > 0
                 and 0 < Decimal(match[4]) <= 100, "OVERSEAS_REPORT_ROW")
        block = line.split("美国")[0]
        if re.search(r"\bUS\s*$", block):
            block = lines[idx - 1] + "\n" + block
        else:
            _require(idx + 1 < len(lines) and re.search(r"\bUS\b", lines[idx + 1]), "OVERSEAS_REPORT_MARKET")
        tickers = [s for s in re.findall(r"\b[A-Z]{2,6}\b", block) if s != "US"]
        _require(tickers, "OVERSEAS_REPORT_SYMBOL")
        # 原报告是全基金行业合计，不能按公司名称分摊到单个证券。
        companies.append(dict(code=tickers[-1] + ".US", weight_pct=match[4], sector=None))
    weights = [Decimal(r["weight_pct"]) for r in companies]
    _require(len(companies) == len({c["code"] for c in companies}) == 10 and sum(weights) <= 100
             and weights == sorted(weights, reverse=True), "OVERSEAS_REPORT_TOP10")
    return dict(fund_code="017437", share_class="C", basis="DISCLOSED_NAV_WEIGHT", endDate=end, publishedDate=published,
                article_id=data["art_code"], companies=companies)


def exchange(doc):
    """受控交付格式。逐日检查实际状态及早收时点，不把静态节假日表当成交易所状态回执。"""
    start = date.fromisoformat(day(doc["from_date"]))
    through = date.fromisoformat(day(doc["through_date"]))
    observed = datetime.fromisoformat(stamp(doc["as_of"])).astimezone(NEW_YORK)
    _require(doc["market"] == "US_CASH" and doc["timezone"] == NEW_YORK.key
             and doc["basis"] == "ACTUAL_SESSION_STATUS" and doc["complete"] is True
             and 1 <= (through - start).days <= 14 and observed.date() == through, "OVERSEAS_EXCHANGE_IDENTITY")
    expected = [start + timedelta(days=i) for i in range((through - start).days + 1)]
    changes, completed = [], 0
    for session, record in zip(expected, doc["sessions"], strict=True):
        _require(record["trade_date"] == str(session), "OVERSEAS_EXCHANGE_COVERAGE")
        ordinary = us_close(session)
        status = record["status"]
        if status == "CLOSED":
            _require(not record.get("closed_at"), "OVERSEAS_EXCHANGE_CLOSURE")
            if ordinary:
                changes.append(dict(trade_date=str(session), status=status))
        elif status == "IN_PROGRESS":
            _require(ordinary and session == through and observed < ordinary and not record.get("closed_at"),
                     "OVERSEAS_EXCHANGE_IN_PROGRESS")
        else:
            actual = datetime.fromisoformat(stamp(record["closed_at"])).astimezone(NEW_YORK)
            _require(ordinary and actual <= observed and ordinary.replace(hour=9, minute=30) < actual <= ordinary
                     and (status == "REGULAR_CLOSE" and actual == ordinary or status == "EARLY_CLOSE"
                          and (actual < ordinary or actual.hour < 16)), "OVERSEAS_EXCHANGE_FINISH")
            completed += 1
            if actual < ordinary:
                changes.append(dict(trade_date=str(session), status=status, closed_at=actual.isoformat()))
    _require(completed >= 2, "OVERSEAS_EXCHANGE_COVERAGE")
    return dict(market="US_CASH", timezone=NEW_YORK.key, from_date=str(start), through_date=str(through),
                as_of=observed.isoformat(), exceptions=changes)
