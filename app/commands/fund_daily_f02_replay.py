"""F02 只读核查 2026-12-16 国内旧复用。独立生成诊断回执，禁止作为业务放行凭据。"""

import json
import re
from collections import Counter
from contextlib import contextmanager
from datetime import datetime
from decimal import Decimal
from hashlib import sha256

from sqlalchemy import text

from app.commands import fund_daily_calendar_ledger_review as business
from app.commands import fund_daily_candidate_check as original
from app.commands.fund_daily_candidate_check import BASE
from app.commands.fund_daily_f01_review import REPORTS
from app.commands.fund_daily_inventory_audit import DAY, PROJECT, _load
from app.commands.fund_daily_market_timing import CUTOFF, MARKET, REFERENCES, TRADE_DATE
from app.db.session import get_nav_preview_engine
from app.services.direction_1d_protocol import canonical, digest
from app.services.fund_exposure_common import ROOT, now
from app.services.fund_prediction_market_recovery import FIELDS
from app.services.material_content import MaterialRepository
from app.services.prediction_daily_guidance import scheduled_information_cutoff
from app.services.prediction_trial_v2 import storage_check
from app.services.prediction_window_v2 import window

AUDITS = {
    "inventory-audit": "6ca040302730925f96eb3cc91efcf2616b4914e7feeb05e18093855dbfb2b573",
    "candidate-integrity": "03517871815532c0bf78600d7f3216a43701cca7cb02a250540bd0f728d4cdfb",
    "market-timing-review": "690b8025d7f4c4c3483da848746b5da346cdc67185b541b9b7c845d43ace34d3",
    "calendar-ledger-review": "2fd9f73abe0d01082cb0261ae51ad35f61515a264e4a57e6b1c177664e60eb20",
}
DISCOVERY = {"002112": "70abc21662b2ec3acce983bc2589853d0ec8936d5e2170a6820c48c684a3ecad",
             "008888": "7964245d289a0fa8d8e0f62502cfce3decccd0bdde3debb8c90575bcdca613de"}
INDEXES = {"000300.SH": "3682a2efcad2d670178c2249208225896d78dd045a726b027708200f24fb3ef6",
           "000905.SH": "6271bd9c49d78254012c131c93058d22060ff90c1f5f100d4c28bb06a5682d1e"}
TS = "https://api.tushare.pro"
VERSION = "F02_DOMESTIC_REPLAY_1"
PROFILES = {"002112": "966fcc5eeca6f3e962983edafecfab7525ccd8c8c8d4da3f77cb2fafb8c3c450",
            "008888": "e9e7cc3bbb8e7d7ca65c8d7c51214a00f1158c2bd425ac44fd1424455008f2b9"}


def _check(ok, issue="F02_REPLAY_INPUT_MISMATCH"):
    if not ok:
        raise ValueError(issue)


def _instant(value):
    stamp = datetime.fromisoformat(value)
    _check(stamp.tzinfo is not None, "F02_REPLAY_TIMEZONE_REQUIRED")
    return stamp


def _audit(name):
    p = BASE / (name + ".json")
    _check(p.resolve() == p and 0 < p.stat().st_size <= 100_000)
    raw = p.read_bytes()
    _check(sha256(raw).hexdigest() == AUDITS[name])
    return json.loads(raw)


def _folder(code):
    _check(code in DISCOVERY)
    return PROJECT / ".local-runs" / f"daily-prediction-20261216-fund-{code}"


def _ledger(code, inventory):
    ledger = _load(_folder(code) / "supplement-funds" / (code + ".json"))
    _check(ledger["fund_code"] == code and ledger["day"] == inventory["day"] == DAY
           and digest(ledger) == inventory["inputs"][code]["receipt_hash"]
           and scheduled_information_cutoff(ledger["window"], code) == CUTOFF)
    return ledger


def read_index_bytes(sha256: str) -> bytes:
    """T11 只允许这两份历史原件。不能按传入文件名、当前缓存或同证券其他版本读取。"""
    _check(sha256 in INDEXES.values(), "F02_INDEX_NOT_ALLOWED")
    path = ROOT / "raw" / (sha256 + ".json")
    _check(path.resolve() == path and 0 < path.stat().st_size <= 4096, "F02_INDEX_PATH")
    return original._fetch(path, sha256, None)[0]


def _quote_meta(row, raw, timing):
    src = row["observations"]["source"]
    checksum = sha256(raw).hexdigest()
    _check(checksum == src["raw_sha256"] == timing["sha256"] and len(raw) == timing["bytes"])
    api = timing["api"]
    stock = api == "daily"
    params = {"trade_date": TRADE_DATE.replace("-", "")}
    if not stock:
        symbol = row["field"].split(":", 1)[1]
        _check(api == REFERENCES[symbol])
        params["ts_code"] = symbol
    request = {"api": api, "params": params, "fields": FIELDS}
    _check(digest(request) == timing["request_hash"])
    # 固定历史回执摘要，不依赖后来可替换的请求缓存。
    version = timing["receipt_hash"]
    _check(re.fullmatch("[a-f0-9]{64}", version))
    folder = MARKET / "query-attempts" if stock else ROOT / "quote-receipt-versions"
    receipt = _load(folder / (version + ".json"))
    _check(digest(receipt) == version and receipt["api"] == api and receipt["params"] == params
           and receipt["file"] == ("sources/" if stock else "raw/") + checksum + ".json"
           and receipt["sha256"] == checksum and (stock or receipt["fields"] == FIELDS))
    recorded = receipt["received_at"]
    _check(timing.get("pre_request_recorded_at", timing["received_at"]) == recorded == src["available_at"])
    _check(_instant(recorded) > CUTOFF and _instant(recorded) < _instant(receipt["expires_at"]))
    _check(json.loads(raw)["data"]["fields"] == FIELDS)
    return {"source": "TUSHARE_PRO_FUND", "api": api, "url": TS, "sha256": checksum, "size": len(raw),
            "request_hash": timing["request_hash"], "receipt_hash": version,
            "received_at": timing["received_at"], "available_at": None if stock else recorded,
            "pre_request_at": recorded if stock else None, "published_at": None, "expires_at": receipt["expires_at"],
            "authorization_verified": False, "change_verified": False}


def _quote_facts(row, quotes, meta):
    symbol = row["field"].split(":", 1)[1]
    src = row["observations"]["source"]
    recorded = meta["pre_request_at"] or meta["received_at"]
    expected_ref = (f"daily-quote:{symbol}:{TRADE_DATE}" if meta["api"] == "daily"
                    else f"reference-quote:{symbol}:" + meta["sha256"])
    _check(row["required_date"] == src["published_date"] == TRADE_DATE and src["url"] == TS
           and src["raw_sha256"] == meta["sha256"] and src["available_at"] == recorded
           and not src.get("published_at") and src["id"] == expected_ref and original._match(row, quotes),
           "F02_QUOTE_MISMATCH")
    quote = quotes[symbol, TRADE_DATE.replace("-", "")]
    amount = quote.get("amount")
    if not meta["pre_request_at"]:
        _check(len(quotes) == 1 and Decimal(str(row["observations"]["quote"]["turnover_thousand_cny"]))
               == Decimal(str(amount)), "F02_AMOUNT_MISMATCH")
    _check(not isinstance(amount, bool) and Decimal(str(amount)).is_finite() and Decimal(str(amount)) >= 0)
    return {k: str(quote[k]) for k in FIELDS}


def index_evidence() -> list[dict]:
    """T11 原始对照。返回独立核过的证据及事实，公开时间、授权和查变仍未核准。"""
    inventory = _audit("inventory-audit")
    donor = _ledger("008888", inventory)
    target = _ledger("002112", inventory)
    timing = {v["sha256"]: v for v in _audit("market-timing-review")["sources"]}
    result = []
    for symbol, checksum in INDEXES.items():
        field = "CLOSE:" + symbol
        row, = [r for r in donor["items"] if r["field"] == field]
        pending, = [r for r in target["items"] if r["field"] == field]
        _check(row["status"] == "REUSED_VERIFIED" and pending["status"] == "REVIEW_REQUIRED"
               and pending["required_date"] == row["required_date"] == TRADE_DATE)
        path, h, market = original._path(row, row["observations"]["source"])
        _check(market and h == checksum and path == ROOT / "raw" / (checksum + ".json"))
        raw = read_index_bytes(checksum)
        meta = _quote_meta(row, raw, timing[checksum])
        facts = _quote_facts(row, original._quotes(raw), meta)
        result.append({**meta, "fund_code": "008888", "target_fund_code": "002112", "symbol": symbol,
                       "field": field, "required_date": TRADE_DATE, "cutoff": CUTOFF.isoformat(),
                       "facts": facts, "fact_hash": digest(facts)})
    return result


@contextmanager
def _readonly(engine):
    with engine.connect() as conn:
        conn.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
        conn.execute(text("SET LOCAL statement_timeout = 1000"))
        conn.execute(text("SET LOCAL lock_timeout = 250"))
        conn.execute(text("SET LOCAL enable_seqscan = off"))
        _check(conn.execute(text("SHOW transaction_read_only")).scalar_one() == "on", "F02_READ_ONLY_REQUIRED")
        try:
            yield conn
        finally:
            conn.rollback()


def _pinned(path, checksum):
    _check(path.resolve() == path and 0 < path.stat().st_size <= 512 * 1024)
    raw = path.read_bytes()
    _check(sha256(raw).hexdigest() == checksum)
    wrapped = json.loads(raw)
    _check(set(wrapped) == {"hash", "payload"} and digest(wrapped["payload"]) == wrapped["hash"])
    return wrapped["payload"]


def _internal(ledgers, profiles):
    # 只复算两个原窗口、查询指定账号和原建议版本。沿用原只读 SQL 的执行计划检查。
    prior = _audit("calendar-ledger-review")
    expected = {(r["code"], r["field"]): r for r in prior["rows"] if r["code"] in ledgers}
    result = {}
    owner = None
    engine = business.core_engine()
    try:
        with _readonly(engine) as conn:
            for code, ledger in ledgers.items():
                folder = _folder(code)
                run = _load(folder / "run.json")
                state = _load(folder / "fund-business" / code / "business-status.json")
                owner = owner or run["owner_user_id"]
                scope = {"day": DAY, "scope": [code], "job_id": ledger["job_id"], "owner_hash": digest(owner),
                         "window": window(CUTOFF)}
                _check(owner and owner == run["owner_user_id"] and run["scope"] == [code]
                       and run["scope_hash"] == digest([code]) and state["identity"] == scope
                       and state["fund_code"] == code and run["supplement_run_id"] == ledger["job_id"]
                       and scope["window"] == run["window"] == ledger["window"]
                       and ledger["window"]["calendar_version"] == prior["calendar_version"], "F02_ACCOUNT_WINDOW")
                calendar = business._calendar(folder, ledger, profiles[code], state, CUTOFF)
                for item in [calendar, *business._internal(conn, folder, ledger, owner, CUTOFF)]:
                    key = code, item["field"]
                    _check(item == expected[key], "F02_BUSINESS_VERSION_REVIEW")
                    result[key] = item
    finally:
        engine.dispose()
    _check(len(result) == len(expected) == 6)
    return result


def _report_content(raw, src, security):
    doc = json.loads(raw)
    data = doc["data"]
    body = re.sub(r"\s+", "", data["notice_content"])
    _check(doc["success"] == 1 and data["art_code"] == src["article_id"] == src["params"]["art_code"]
           and src["params"]["show_all"] == 1 and data["notice_title"] == src["title"]
           and data["notice_date"][:10] == src["published_on"] == "2026-10-27"
           and src["url"] == "https://np-cnotice-fund.eastmoney.com/api/content/ann"
           and "2026年第3季度报告2026年9月30日" in body[:160], "F02_REPORT_IDENTITY")
    listing = [s for s in data["security"] if s["stock"] == security]
    _check(len(listing) == 1, "F02_REPORT_SCOPE")
    if security == "159995":
        _check("基金主代码159995" in body[:1800], "F02_TARGET_CODE")
    else:
        pair = {"002112": "001412002112", "008888": "008887008888"}[security]
        _check(listing[0]["short_name"].endswith("C") and "下属分级基金的交易代码" + pair in body[:1800],
               "F02_REPORT_SHARE")
        if security == "008888":
            _check("基金主代码159995" in body[:1800], "F02_TARGET_LINK")
    return {"body_sha256": sha256(data["notice_content"].encode()).hexdigest(),
            "subject": security, "share": "ETF" if security == "159995" else "C", "period_end": "2026-09-30"}


def _report(row, raw, discovery, profile):
    code = row["fund_code"]
    obs, field = row["observations"], row["field"]
    src = obs["source"]
    checksum = sha256(raw).hexdigest()
    security = code if field == "MATERIALS" else "159995"
    _check(checksum == REPORTS[code, field] == src["sha256"])
    if field == "MATERIALS":
        _check(obs["report_id"] == checksum and obs["report"]["id"] == src["article_id"]
               and obs["report"]["published"] == src["published_on"] and obs["report"]["end"] == "2026-09-30")
    else:
        _check(code == "008888" and security in profile["target_funds"] and obs["report"] == checksum)
    fields = _report_content(raw, src, security)
    report = discovery["details"]["portfolio"]["reports"][security]
    _check(report["id"] == checksum and report["endDate"] == fields["period_end"]
           and report["publishedDate"] == src["published_on"])
    sample = discovery["details"]["samples"]["notice_catalog_" + security]
    hits = [r for r in sample["rows"] if r["article_id"] == src["article_id"]]
    _check(sample["status"] == "SAMPLE" and len(hits) == 1 and hits[0]["fund"] == security
           and hits[0]["title_hint"] == src["title"] and hits[0]["published_date"] == src["published_on"]
           and _instant(sample["observed_at"]) > CUTOFF and _instant(src["received_at"]) <= CUTOFF)
    # 标题及公告号相符不证明未更正。eitime 并非已核实的首次公开时间。
    return {**fields, "source": "EASTMONEY_NOTICE", "url": src["url"], "article_id": src["article_id"],
            "received_at": src["received_at"], "available_at": None, "published_on": src["published_on"],
            "published_at": None, "expires_at": None, "authorization_verified": False, "change_verified": False,
            "catalog": {"observed_at": sample["observed_at"], "sample_rows": len(sample["rows"]),
                        "total": hits[0]["catalog_total"], "reported_sha256": sample["response_sha256"],
                        "result": "ARTICLE_TITLE_DAY_MATCH_ONLY"},
            "request_hash": digest([src["url"], src["params"]]), "receipt_hash": digest(src)}


def _read_sources(rows, profiles, directories):
    timing = {v["sha256"]: v for v in _audit("market-timing-review")["sources"]}
    prior = _audit("candidate-integrity")
    files = {v["sha256"]: v for v in prior["sources"]}
    versions = {(r["code"], r["field"], r["required_date"]): r.get("sha256") for r in prior["rows"]}
    _check(len(versions) == len(rows) == 109 and len(files) == 8 and len(timing) == 5)
    sources, quotes, allowed = {}, {}, {}
    with _readonly(get_nav_preview_engine()) as conn:
        repo = MaterialRepository(conn)
        for key, row in rows.items():
            code, field, _ = key
            if field in ("advice_ledger", "advice_funding", "VALUATION_CALENDAR"):
                _check(versions[key] is None)
                continue
            p, h, market = original._path(row, row["observations"]["source"])
            _check(h == versions[key] and files[h]["market"] == market)
            if h in sources:
                _check(market and allowed[h] == p)
                continue
            raw, mode = original._fetch(p, h, repo)
            _check(len(raw) == files[h]["bytes"] and mode == files[h]["mode"])
            if market:
                meta = _quote_meta(row, raw, timing[h])
                quotes[h] = original._quotes(raw)
            else:
                meta = _report(row, raw, directories[code], profiles[code])
            allowed[h] = p
            sources[h] = {**meta, "sha256": h, "mode": mode, "size": len(raw)}
    _check(set(sources) == set(files) and set(quotes) == set(timing))
    return sources, quotes


def _row_result(row, sources, quotes, profile, directory, internal):
    code, field = row["fund_code"], row["field"]
    if (code, field) in internal:
        evidence = internal[code, field]
        return {"type": "CALENDAR" if field == "VALUATION_CALENDAR" else "PRIVATE_VERSION",
                "verification": evidence, "fact_hash": digest(evidence), "cross_fund": False}
    src = row["observations"]["source"]
    h = src.get("raw_sha256") or src["sha256"]
    meta = sources[h]
    common = {"sha256": h, "source_check_hash": digest(meta)}
    if not field.startswith("CLOSE:"):
        return {**common, "type": "REPORT", "scope": "C_SHARE" if field == "MATERIALS" else "TARGET_ETF",
                "fact_hash": digest([meta["subject"], meta["period_end"], meta["body_sha256"]]),
                "time": "RECEIVED_BEFORE_CUTOFF_PUBLIC_TIME_UNKNOWN", "retention": "UNKNOWN"}
    facts = _quote_facts(row, quotes[h], meta)
    symbol = facts["ts_code"]
    attempted = _instant(row["attempted_at"])
    _check(_instant(meta["received_at"] or meta["pre_request_at"]) <= attempted, "F02_TIME_SEQUENCE")
    watch = {w["security"] for w in directory["details"]["portfolio"]["watch"]}
    scope = ("DISCLOSED_WATCH" if symbol in watch else "FUND_REFERENCE" if symbol in profile["market_references"]
             else "REQUESTED_ONLY")
    return {**common, "type": "QUOTE", "scope": scope, "fact_hash": digest(facts),
            "time": "LATE_RECEIPT" if meta["received_at"] else "LATE_PRE_REQUEST_ONLY",
            "retention": "WITHIN_AT_ATTEMPT" if attempted < _instant(meta["expires_at"]) else "EXPIRED_AT_ATTEMPT"}


def _rows(ledgers, inventory):
    expected = {(r["fund_code"], r["field"], r["required_date"]): i
                for i, r in enumerate(inventory["rows"], 1) if r["old_status"] == "REUSED_VERIFIED"}
    rows = {}
    for code, ledger in ledgers.items():
        for row in ledger["items"]:
            if row["status"] != "REUSED_VERIFIED":
                continue
            key = row["fund_code"], row["field"], row["required_date"]
            _check(key not in rows and key[0] == code and key in expected, "F02_REPLAY_KEY")
            rows[key] = row
    _check(len(expected) == len(rows) == 109 and rows.keys() == expected.keys())
    return rows, expected


def _seal(item):
    return {**item, "evidence_sha256": digest(item)}


def verify(report):
    _check(report["version"] == VERSION and report["production_accepted"] == 0)
    _check(report["input_sha256"] == AUDITS and report["cutoff"] == CUTOFF.isoformat())
    _check(_instant(report["checked_at"]) > CUTOFF, "F02_VERIFICATION_TIME")
    rows = report["rows"]
    _check(len(rows) == len({row["ordinal"] for row in rows}) == 109)
    _check(len({(r["fund_code"], r["field"], r["required_date"]) for r in rows}) == 109, "F02_REPLAY_KEY")
    _check(Counter(r["type"] for r in rows) == {"QUOTE": 100, "REPORT": 3, "PRIVATE_VERSION": 4, "CALENDAR": 2})
    for receipt in rows:
        base = {k: v for k, v in receipt.items() if k != "evidence_sha256"}
        _check(digest(base) == receipt["evidence_sha256"] and receipt["accepted"] is False, "F02_RECEIPT_CHANGED")
        code = receipt["fund_code"]
        context = report["contexts"][code]
        _check(context["fund_code"] == code and context["cutoff"] == report["cutoff"]
               and context["checked_at"] == report["checked_at"]
               and receipt["context_hash"] == digest(context), "F02_CONTEXT_CHANGED")
        if receipt["type"] in {"QUOTE", "REPORT"}:
            source = report["sources"][receipt["sha256"]]
            _check(receipt["source_check_hash"] == digest(source) and source["sha256"] == receipt["sha256"]
                   and not source["authorization_verified"] and not source["change_verified"], "F02_SOURCE_CHANGED")
    return True


def review(checked_at=None):
    inventory = _audit("inventory-audit")
    ledgers = {code: _ledger(code, inventory) for code in DISCOVERY}
    profiles, directories = {}, {}
    for code in ledgers:
        folder = _folder(code)
        profiles[code] = _pinned(folder / "fund-profiles.json", PROFILES[code])[code]
        directory = _pinned(folder / f"worker-evidence/{code}/observations/discovery.json", DISCOVERY[code])
        _check(profiles[code]["name"].endswith("-C") and directory["fund_code"] == code
               and directory["cutoff"] == CUTOFF.isoformat() and directory["evidence_eligible"] is False)
        directories[code] = directory
    rows, ordinal = _rows(ledgers, inventory)
    internal = _internal(ledgers, profiles)
    sources, quotes = _read_sources(rows, profiles, directories)
    # 只在同一个诊断文件内按摘要引用共享层，不复制响应或交易原文。
    checked_at = checked_at or now().isoformat()
    contexts = {code: {"fund_code": code, "share": "C", "window": ledger["window"],
                       "ledger_sha256": digest(ledger), "directory_sha256": DISCOVERY[code],
                       "profile_sha256": PROFILES[code], "cutoff": CUTOFF.isoformat(), "checked_at": checked_at,
                       "version": VERSION} for code, ledger in ledgers.items()}
    receipts = []
    for key, row in rows.items():
        code, field, day = key
        finding = _row_result(row, sources, quotes, profiles[code], directories[code], internal)
        receipts.append(_seal({"ordinal": ordinal[key], "fund_code": code, "field": field, "required_date": day,
                               "context_hash": digest(contexts[code]), "attempted_at": row["attempted_at"],
                               "accepted": False, **finding}))
    result = {"version": VERSION, "day": DAY, "checked_at": checked_at, "cutoff": CUTOFF.isoformat(),
              "input_sha256": AUDITS, "sources": sources, "contexts": contexts, "rows": receipts,
              "counts": dict(Counter(i["type"] for i in receipts)), "production_accepted": 0,
              "scope": "按原键核查。每行摘要绑定该基金的窗口、核实时间及共享来源检查。历史授权和更正未核准。"
                       "行情回执的保留期限只在原尝试时比较，不代表许可生效期。仅请求或跟踪名单不证明实际持仓。"
                       "三份报告仅核归档公告正文、报告期及适用份额，目录命中不能排除更正。"
                       "私有版本只核原账号下的指定建议快照和资金版本，日历只复算原窗口，不核临时安排。"}
    verify(result)
    return result


def main():
    since = now().replace(hour=0, minute=0, second=0, microsecond=0).isoformat()
    storage_check(since)
    path = BASE / "f02-replay.json"
    _check(path.resolve() == path)
    checked_at = None
    if path.exists():
        _check(0 < path.stat().st_size < 150_000)
        previous = json.loads(path.read_bytes())
        verify(previous)
        checked_at = previous["checked_at"]
    result = review(checked_at)
    raw = canonical(result).encode("utf-8")
    _check(len(raw) < 150_000)
    storage_check(since)
    if not path.exists():
        with path.open("xb") as stream:
            stream.write(raw)
    _check(path.stat().st_size == len(raw) and path.read_bytes() == raw, "F02_REPLAY_REPORT_CHANGED")
    print(canonical({"sha256": sha256(raw).hexdigest(), "size": len(raw), "counts": result["counts"],
                     "rechecked_at": now().isoformat(), "production_accepted": 0}))


if __name__ == "__main__":
    main()
