"""017437 的 F01 离线诊断。只重放指定版本，目录观察不升格为原件或正式发布依据。"""

import json
import re
from datetime import date, datetime, timedelta
from decimal import Decimal
from hashlib import sha256
from html import unescape
from pathlib import Path

from app.commands.fund_daily_candidate_check import BASE
from app.commands.fund_daily_inventory_audit import PROJECT
from app.integrations.fund_pilot_markets import FX, PRICE
from app.services.direction_1d_protocol import ZONE, canonical, digest
from app.services.fund_daily_market_clock import NEW_YORK, latest_us_close, us_close
from app.services.fund_exposure_common import ROOT, now
from app.services.original_downloads import _identities, read_original_receipt
from app.services.prediction_daily_guidance import scheduled_information_cutoff
from app.services.prediction_trial_v2 import storage_check

BATCH = PROJECT / ".local-runs/daily-prediction-20261216-fund-017437"
WORK = BATCH / "worker-evidence/017437"
DISCOVERY = WORK / "observations/discovery.json"
CALENDAR = PROJECT / "app/data/calendars/nyse_cash_2026_v1.json"
INPUTS = {
    DISCOVERY: "1eab34d2bd8603cb17db736bb27861a4d9d58c054a514bb07f6d57a907a98fea",
    WORK / "derived/materials-00-30-reviewed-v2.json":
        "3a3f3f2902bc7149846f3633c646db212b3e655c3145052a97bd72d76f355400",
    WORK / "derived/market-and-original-review.json":
        "15a1617d63c84a769b297bed6b8f650ddaf9983e0a43108502205d4774f9e063",
    BATCH / "supplement-funds/017437.json": "d65cab9b27271630e81a001b8bb1cdeaddd7042b53f3b65f717afed5ac8ffb0a",
    CALENDAR: "a58f4ac01e93b70b18cfcb3e026f6ce6a12c336f57a0d6cac974ea27b3863734",
}
FILING = "https://www.sec.gov/Archives/edgar/data/1045810/000104581026000101/"
# 仅记录人工看过的目录元数据，不把 SEC 接收时刻、搜索摘要或本次复核时刻认作准确公开时间。
CHECKED_BY = "2026-12-16T16:51:27+08:00"
SEC_INDEX = {"url": FILING + "0001045810-26-000101-index.html", "filing_date": "2026-12-09",
             "accepted_as_displayed": "2026-12-09 16:41:29", "size_listed": 1665600,
             "period": "2026-10-25", "file": "nvda-20261025.htm", "checked_by": CHECKED_BY}
FX_HINT = {"url": "https://www.chinamoney.com.cn/chinese/bkccpr/index.html",
           "displayed_as": "2026-12-15 09:15", "usd_cny": "6.7066", "checked_by": CHECKED_BY,
           "scope": "仅搜索摘要。动态页面正文未读到同一行，不认定为同版公开凭据。"}


def _check(ok, issue="F01_OVERSEAS_INPUT_CHANGED"):
    if not ok:
        raise ValueError(issue)


def _load(path, expected=None):
    _check(path.resolve() == path and 0 < path.stat().st_size <= 512 * 1024)
    raw = path.read_bytes()
    _check(not expected or sha256(raw).hexdigest() == expected)
    value = json.loads(raw)
    if path == CALENDAR:
        return value
    _check(set(value) == {"hash", "payload"} and digest(value["payload"]) == value["hash"])
    return value["payload"]


def _instant(value):
    stamp = datetime.fromisoformat(value)
    _check(stamp.tzinfo is not None, "F01_TIME_ZONE_REQUIRED")
    return stamp


def _session(cutoff, day, published_at=None):
    close = latest_us_close(cutoff)
    if day != close.date().isoformat():
        return "NOT_LATEST_COMPLETED_SESSION"
    if published_at is None:
        return "NO_EXACT_PUBLICATION"
    stamp = _instant(published_at)
    if stamp < close:
        return "BEFORE_CLOSE"
    return "LATE" if stamp > cutoff else "TIME_ONLY_MATCH"


def _positive(value):
    _check(not isinstance(value, bool) and value is not None, "F01_NUMBER_REQUIRED")
    number = Decimal(str(value))
    _check(number.is_finite() and number > 0, "F01_NONPOSITIVE_VALUE")
    return number


def _fx_value(pair, value, units):
    _check(pair == "USD/CNY" and type(units) is int and units in (1, 100), "F01_FX_UNIT")
    return _positive(value) / units


def _observation(sample, doc, url, cutoff):
    h = sample["response_sha256"]
    _check(sample["status"] == "SAMPLE" and re.fullmatch("[0-9a-f]{64}", h))
    _check(sample["url"] == doc["url"] == url and doc["available_at"] == sample["observed_at"])
    _check(doc["source_hash"] == h and digest(doc["body"]) == doc["body_hash"])
    _check(Path(doc["raw_path"]) == DISCOVERY and doc["raw_sha256"] == INPUTS[DISCOVERY] != h)
    _check(not sample.get("raw_path") and not doc.get("published_at") and _instant(sample["observed_at"]) > cutoff)
    return {"observed_at": sample["observed_at"], "reported_response_sha256": h,
            "normalized_row_sha256": doc["body_hash"], "original": "DISCOVERY_ONLY", "published_at": None}


def _price_rows(rows, symbol, dates):
    _check([r["trade_date"] for r in rows] == dates, "F01_SESSION_SEQUENCE")
    for row in rows:
        _check(row["symbol"] == symbol and row["currency"] == "USD"
               and row["timing"] == "SESSION_REVIEW", "F01_SECURITY_OR_UNIT")
        _positive(row["close"])
    return {k: v for k, v in rows[-1].items() if k != "timing"}


def _prices(samples, material, documents, cutoff):
    end = latest_us_close(cutoff).date()
    start = date(2026, 11, 6)
    dates = [day.isoformat() for i in range((end - start).days + 1) if us_close(day := start + timedelta(days=i))]
    holdings = {v["code"]: v["quote"] for v in material["companies"]}
    _check(len(holdings) == len(material["companies"]) == 10 and "QQQ.US" not in holdings)
    results = []
    for code, quote in {"NDX.US": None, "QQQ.US": material["market"]["QQQ.US"], **holdings}.items():
        _check(re.fullmatch("[A-Z]+[.]US", code))
        ticker = code[:-3]
        symbol = "us.NDX" if ticker == "NDX" else f"us{ticker}.OQ"
        source = samples["price_" + symbol]
        ref = f"close:{ticker}:{end}"
        doc = documents[ref]
        entry = _observation(source, doc, f"{PRICE}{symbol},day,2026-10-30,{end},26,", cutoff)
        row = _price_rows(source["rows"], symbol, dates)
        _check(json.loads(doc["body"]) == row and doc["kind"] == "MARKET_DATA")
        if quote is not None:
            _check(quote["source_ref"] == ref and quote["date"] == dates[-1] and quote["currency"] == "USD"
                   and _positive(quote["close"]) == _positive(row["close"])
                   and _positive(quote["previous_close"]) == _positive(source["rows"][-2]["close"])
                   and _instant(quote["closed_at"]) == latest_us_close(cutoff))
        role = {"NDX": "INDEX", "QQQ": "COMPARISON_ONLY"}.get(ticker, "DISCLOSED_STOCK")
        results.append({**entry, "symbol": symbol, "role": role, "unit": "points" if ticker == "NDX" else "USD"})
    _check(len({r["reported_response_sha256"] for r in results}) == 12)
    return {"source": PRICE, "fields": ["symbol", "trade_date", "close", "currency", "volume_native"],
            "first": dates[0], "last": dates[-1], "sessions_each": len(dates),
            "time_result": _session(cutoff, dates[-1]), "samples": results,
            "scope": "腾讯日线目录的 12 个最新收盘与审阅资料相符，逐日核日期及代码。NDX 按指数点，"
                     "QQQ 只作对照。未核交易所正式收盘、复权、公司行动、供应商定时授权或全部持仓。"}


def _fx(source, documents, review, cutoff):
    dates = [r["trade_date"] for r in source["rows"]]
    _check(dates == sorted(set(dates), reverse=True) and dates[0] == "2026-12-15")
    doc = documents["fx:" + dates[0]]
    entry = _observation(source, doc, FX, cutoff)
    for row in source["rows"]:
        day = row["trade_date"]
        _check(date.fromisoformat(day) < cutoff.date() and row["timing"] == "SESSION_REVIEW")
        value = _fx_value("USD/CNY", row["usd_cny"], 1)
        if day in review["fx"]:
            normalized = documents["fx:" + day]
            _observation(source, normalized, FX, cutoff)
            _check(json.loads(normalized["body"]) == {"USD_CNY": row["usd_cny"], "date": day}
                   and value == _positive(review["fx"][day]))
    _check(set(review["fx"]) <= set(dates) and dates[0] in review["fx"])
    return {**entry, "source": FX, "unit": "CNY per USD", "fields": ["trade_date", "usd_cny"],
            "first": dates[-1], "last": dates[0], "rows": len(dates), "checked_dates": sorted(review["fx"]),
            "official_search_hint": FX_HINT, "hint_matches": _positive(FX_HINT["usd_cny"]) == _positive(
                source["rows"][0]["usd_cny"]), "scope": "只核日值与报价单位，未确认 12 月 16 日估值汇率。"}


def _filing_fields(raw):
    # 限定这一份内联财报的身份标签。遇缺失、重复、修订或其他报表期时停下，不猜测。
    expected = {"DocumentType": "10-Q", "DocumentPeriodEndDate": "October 25, 2026",
                "EntityCentralIndexKey": "0001045810", "TradingSymbol": "NVDA", "AmendmentFlag": "FALSE",
                "DocumentFiscalPeriodFocus": "Q3", "DocumentFiscalYearFocus": "2027"}
    tags = re.findall(r'<ix:nonNumeric\b[^>]*?\bname="dei:([A-Za-z]+)"[^>]*>([^<]{1,100})</ix:nonNumeric>',
                      raw.decode("utf-8"), re.I)
    for name, value in expected.items():
        _check([" ".join(unescape(v).split()) for k, v in tags if k == name] == [value], "F01_FILING_IDENTITY")
    return expected


def _filing(doc, review, sample):
    request = review["original_receipts"]["nvda-10q"]
    _check(doc["url"] == FILING + SEC_INDEX["file"] and _identities(doc["url"], "html", None, None)[1] == request)
    small = _load(BATCH / "supplement-original-receipts" / (request + ".json"))
    _check(set(small) == {"file", "request_hash", "byte_count", "sha256"})
    _check(Path(doc["raw_path"]) == ROOT / small["file"] and doc["raw_sha256"] == small["sha256"])
    raw, receipt = read_original_receipt(request, "html", 2_000_000)
    _check(all(receipt[k] == v for k, v in small.items()) and receipt["received_at"] == doc["available_at"])
    _check(doc["published_date"] == SEC_INDEX["filing_date"] and sha256(raw).hexdigest() == small["sha256"])
    ids = _filing_fields(raw)
    rows = [r for r in sample["rows"] if r["symbol"] == "NVDA" and r["REPORT_TYPE"] == "2027/Q3"
            and r["REPORT_DATE"][:10] == SEC_INDEX["period"] and r["notice_date"] == SEC_INDEX["filing_date"]]
    _check(len(rows) == 1)
    scripts = [len(m[0]) for m in re.finditer(rb"<(script|noscript)\b[^>]*>.*?</\1>", raw, re.I | re.S)]
    return {"index": SEC_INDEX, "fields": ids, "receipt": {k: v for k, v in receipt.items() if k != "file"},
            "original_url": doc["url"], "index_size_difference": len(raw) - SEC_INDEX["size_listed"],
            "script_elements": len(scripts), "script_element_bytes": sum(scripts), "published_at": None,
            "other_source": "datacenter-web.eastmoney.com", "period_and_notice_day_match": True,
            "scope": "原件及本地回执摘要、长度相符。SEC 目录长度与本地文件有差异。仅统计脚本及备用标签长度，"
                     "不改原件，不据此认定字节完全一致。接收时间不等于公开时间，未验后续修订和整表财务数字。"}


def review():
    discovery, material, checked, ledger, calendar = [_load(p, h) for p, h in INPUTS.items()]
    cutoff = scheduled_information_cutoff(ledger["window"], "017437")
    _check(all(v["fund_code"] == "017437" for v in (discovery, material, checked, ledger)))
    _check(discovery["cutoff"] == checked["information_cutoff"] == cutoff.isoformat()
           and discovery["evidence_eligible"] is False)
    close = latest_us_close(cutoff)
    _check(str(close.date()) == checked["last_closed_us_session"])
    samples = discovery["details"]["samples"]
    docs = {doc["id"]: doc for doc in material["documents"]}
    _check(len(docs) == len(material["documents"]))
    return {"fund_code": "017437", "cutoff": cutoff.isoformat(), "new_york": cutoff.astimezone(NEW_YORK).isoformat(),
            "last_close": close.isoformat(), "last_close_beijing": close.astimezone(ZONE).isoformat(),
            "calendar": calendar["calendar_id"], "input_sha256": {p.name: h for p, h in INPUTS.items()},
            "market": _prices(samples, material, docs, cutoff), "fx": _fx(samples["fx"], docs, checked, cutoff),
            "filing": _filing(docs["nvda-10q"], checked, samples["us_financials"]),
            "production_accepted": 0, "market_originals_verified": 0,
            "scope": "旧轮的行情和汇率均指向目录快照，未持有对应原始响应的可核引用。"
                     "不能据此断言截点前尚未公开。外部目录及搜索线索为人工记录，重演只核本地，不接入业务。"}


def main():
    since = now().replace(hour=0, minute=0, second=0, microsecond=0).isoformat()
    storage_check(since)
    result = review()
    path = BASE / "f01-overseas.json"
    raw = canonical(result).encode("utf-8")
    _check(path.resolve() == path and len(raw) < 20000)
    storage_check(since)
    if not path.exists():
        with path.open("xb") as stream:
            stream.write(raw)
    _check(path.stat().st_size == len(raw) and path.read_bytes() == raw, "F01_OVERSEAS_REPORT_CHANGED")
    print(canonical({"sha256": sha256(raw).hexdigest(), "bytes": len(raw), "production_accepted": 0}))


if __name__ == "__main__":
    main()
