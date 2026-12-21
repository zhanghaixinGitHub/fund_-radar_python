"""只追查 2026-12-16 旧批次五份行情响应的同版时间依据，不写业务或验收回执。"""

import json
from collections import Counter, defaultdict
from datetime import datetime
from hashlib import sha256

from sqlalchemy import text

from app.commands import fund_daily_candidate_check as candidate
from app.commands.fund_daily_inventory_audit import DAY, PROJECT, _load
from app.db.session import get_nav_preview_engine
from app.services.direction_1d_protocol import canonical, digest
from app.services.fund_exposure_common import ROOT, now
from app.services.fund_prediction_market_recovery import FIELDS
from app.services.prediction_daily_guidance import scheduled_information_cutoff
from app.services.prediction_trial_v2 import storage_check

CUTOFF = datetime.fromisoformat("2026-12-16T00:30:00+08:00")
TRADE_DATE = "2026-12-15"
MARKET = PROJECT / "data/fund-insights/market-workflow"
REFERENCES = {"000300.SH": "index_daily", "000905.SH": "index_daily",
              "159995.SZ": "fund_daily", "980017.SZ": "index_daily"}
QUERIES = {
    "registration": "SELECT created_at FROM material_extracted_content WHERE source_hash=:h LIMIT 1",
    "location": "SELECT verified_at FROM material_source_location WHERE source_hash=:h LIMIT 6",
}


def _stamp(value):
    stamp = datetime.fromisoformat(value)
    if stamp.tzinfo is None:
        raise ValueError("MARKET_TIME_ZONE_REQUIRED")
    return stamp


def _timing(receipt):
    # 旧公司行情在等候限速和发请求之前已取时。无论早晚，均不能算响应收妥。
    recorded = _stamp(receipt["received_at"])
    if receipt["api"] == "daily" and "request_started_at" not in receipt:
        return {"pre_request_recorded_at": recorded.isoformat(), "received_at": None}
    if "request_started_at" in receipt and _stamp(receipt["request_started_at"]) > recorded:
        raise ValueError("MARKET_RECEIPT_TIME_REVERSED")
    return {"received_at": recorded.isoformat()}


def _receipt(request, checksum, available_at):
    stock = request["api"] == "daily"
    root = MARKET if stock else ROOT
    current = root / ("queries" if stock else "quote-receipts") / (digest(request) + ".json")
    receipt = _load(current)
    version = digest(receipt)
    archive = root / ("query-attempts" if stock else "quote-receipt-versions") / (version + ".json")
    if (_load(archive) != receipt or receipt["sha256"] != checksum or receipt["api"] != request["api"]
            or receipt["params"] != request["params"] or receipt["received_at"] != available_at
            or receipt["file"] != ("sources/" if stock else "raw/") + checksum + ".json"
            or (not stock and receipt["fields"] != request["fields"])):
        raise ValueError("MARKET_RECEIPT_CHANGED")
    return version, _timing(receipt)


def _indexed(plan):
    # 只接受按摘要点查，执行计划改变时拒绝退回顺序扫描。
    if plan["Node Type"] == "Limit" and len(plan["Plans"]) == 1:
        return _indexed(plan["Plans"][0])
    return plan["Node Type"] in ("Index Scan", "Index Only Scan") and "source_hash" in plan.get("Index Cond", "")


def _registrations(conn, checksum):
    result = {}
    for name, sql in QUERIES.items():
        params = {"h": checksum}
        plan = conn.execute(text("EXPLAIN (FORMAT JSON) " + sql), params).scalar_one()[0]["Plan"]
        if not _indexed(plan):
            raise ValueError("MARKET_INDEX_REQUIRED")
        stamps = conn.execute(text(sql), params).scalars().all()
        if len(stamps) > 5:
            raise ValueError("MARKET_LOCATION_LIMIT")
        # 数据库登记/核验时刻仅作线索，不能据此判定来源公开或实际收到的时刻。
        result[name] = {"matches": len(stamps), "by_cutoff": sum(t <= CUTOFF for t in stamps)}
    return result


def _group():
    path = candidate.BASE / "candidate-integrity.json"
    if path.resolve() != path or path.stat().st_size > 100_000:
        raise ValueError("MARKET_INDEX_INVALID")
    index = json.loads(path.read_bytes())
    groups = defaultdict(list)
    for code, count in (("002112", 21), ("008888", 79)):
        folder = PROJECT / ".local-runs" / f"daily-prediction-20261216-fund-{code}"
        ledger = _load(folder / "supplement-funds" / (code + ".json"))
        if (ledger["day"] != DAY or ledger["fund_code"] != code or digest(ledger) != index["input_hashes"][code]
                or scheduled_information_cutoff(ledger["window"], code) != CUTOFF):
            raise ValueError("MARKET_WRONG_BATCH")
        fields = set()
        for row in ledger["items"]:
            if row["status"] != "REUSED_VERIFIED" or not row["field"].startswith("CLOSE:"):
                continue
            if row["fund_code"] != code or row["required_date"] != TRADE_DATE or row["field"] in fields:
                raise ValueError("MARKET_WRONG_ROW")
            fields.add(row["field"])
            groups[row["observations"]["source"]["raw_sha256"]].append(row)
        if len(fields) != count:
            raise ValueError("MARKET_ROWS_CHANGED")
    if len(groups) != 5 or set(groups) != {s["sha256"] for s in index["sources"] if s["market"]}:
        raise ValueError("MARKET_SCOPE_CHANGED")
    return groups


def _inspect(checksum, rows):
    first = rows[0]
    src = first["observations"]["source"]
    path, _, _ = candidate._path(first, src)
    if not 0 < path.stat().st_size <= candidate.MAX_SIZE:
        raise ValueError("MARKET_RESPONSE_SIZE")
    raw = path.read_bytes()
    if sha256(raw).hexdigest() != checksum:
        raise ValueError("MARKET_RESPONSE_CHANGED")
    quotes = candidate._quotes(raw)
    body = json.loads(raw)
    if body["data"]["fields"] != FIELDS or set(body) - {"request_id", "code", "data", "msg", "detail"}:
        raise ValueError("MARKET_RESPONSE_REVIEW_REQUIRED")
    stock = path.parent == MARKET / "sources"
    symbol = first["field"].split(":", 1)[1]
    params = {"trade_date": TRADE_DATE.replace("-", "")}
    if not stock:
        params["ts_code"] = symbol
    api = "daily" if stock else REFERENCES[symbol]
    request = {"api": api, "params": params, "fields": FIELDS}
    for row in rows:
        source = row["observations"]["source"]
        if (candidate._path(row, source)[0] != path or source["available_at"] != src["available_at"]
                or source.get("published_at") or source.get("published_date") != TRADE_DATE
                or not candidate._match(row, quotes)):
            raise ValueError("MARKET_SOURCE_CHANGED")
    if (stock and len(rows) != 96) or (not stock and (len(rows) != 1 or len(quotes) != 1)):
        raise ValueError("MARKET_QUOTE_COUNT")
    version, times = _receipt(request, checksum, src["available_at"])
    return {"sha256": checksum, "request_hash": digest(request), "receipt_hash": version,
            "api": api, "rows": dict(Counter(row["fund_code"] for row in rows)), **times,
            "published_at": None, "bytes": len(raw)}


def review():
    sources = [_inspect(h, rows) for h, rows in sorted(_group().items())]
    with get_nav_preview_engine().connect() as conn:
        conn.execute(text("SET TRANSACTION READ ONLY"))
        conn.execute(text("SET LOCAL statement_timeout = 1000"))
        conn.execute(text("SET LOCAL lock_timeout = 250"))
        if conn.execute(text("SHOW transaction_read_only")).scalar_one() != "on":
            raise ValueError("MARKET_READ_ONLY_REQUIRED")
        for source in sources:
            source["indexes"] = _registrations(conn, source["sha256"])
        conn.rollback()
    observed = sum(sum(s["rows"].values()) for s in sources
                   if s["received_at"] and _stamp(s["received_at"]) <= CUTOFF)
    return {"day": DAY, "trade_date": TRADE_DATE, "cutoff": CUTOFF.isoformat(), "sources": sources,
            "rows": 100, "received_by_cutoff": observed, "exact_public_time_verified": 0, "production_accepted": 0,
            "scope": "只查五份原件、对应请求和同版回执留档、资料库摘要及位置索引。"
                     "旧股票回执为请求前记时。其余为本地收取时间。未证实准确公开时刻，不能断言当时未公开。"
                     "没有按文件时间、交易日或一般更新时间推断，未扫描其他版本、核权限或修改验收。"}


def main():
    since = now().replace(hour=0, minute=0, second=0, microsecond=0).isoformat()
    storage_check(since)
    result = review()
    path = candidate.BASE / "market-timing-review.json"
    if path.resolve() != path:
        raise ValueError("MARKET_OUTPUT_PATH")
    raw = canonical(result).encode("utf-8")
    storage_check(since)
    if not path.exists():
        with path.open("xb") as stream:
            stream.write(raw)
    if path.stat().st_size != len(raw) or path.read_bytes() != raw:
        raise ValueError("MARKET_OUTPUT_CHANGED")
    print(canonical({k: v for k, v in result.items() if k != "sources"}))


if __name__ == "__main__":
    main()
