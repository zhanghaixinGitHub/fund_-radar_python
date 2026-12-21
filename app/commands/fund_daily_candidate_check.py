"""仅验证 12 月 16 日旧复用条目的本地原件与行情对应关系。禁止作为生产补件回执。"""

import json
import re
from collections import Counter
from datetime import datetime
from decimal import Decimal
from hashlib import sha256
from pathlib import Path

from sqlalchemy import text

from app.commands.fund_daily_inventory_audit import DAY, PROJECT, _load
from app.core.config import get_settings
from app.db.session import get_nav_preview_engine
from app.services.direction_1d_protocol import canonical, digest
from app.services.material_content import MaterialRepository
from app.services.material_file_access import original_bytes
from app.services.prediction_daily_guidance import scheduled_information_cutoff
from app.services.prediction_trial_v2 import storage_check

MAX_SIZE = 512 * 1024
MAX_FILES = 8
FIELDS = {"ts_code", "trade_date", "close", "pre_close", "pct_chg"}
BASE = PROJECT / ".local-runs" / "daily-recovery" / "reports" / DAY


def _path(row, src):
    obs = row["observations"]
    quote = row["field"].startswith("CLOSE:")
    checksum = src["raw_sha256" if quote else "sha256"]
    if not re.fullmatch("[0-9a-f]{64}", checksum):
        raise ValueError("CANDIDATE_HASH_INVALID")
    name = checksum + ".json"
    if quote:
        target = Path(src["raw_path"])
        valid = {PROJECT / "data/fund-insights/market-workflow/sources" / name,
                 PROJECT / ".local-runs/fund-exposure-002112/raw" / name}
    else:
        key = {"MATERIALS": "market-maintenance", "TARGET:159995": "prediction-lookthrough"}[row["field"]]
        target = Path(obs["raw_path"])
        valid = {Path(get_settings().fund_material_directory) / key / "sources" / name}
        if Path(src["file"]) != Path("sources") / name:
            raise ValueError("CANDIDATE_REFERENCE_INVALID")
    if (target not in valid or ".." in target.parts or not target.is_relative_to(PROJECT)
            or target.resolve() != target):
        raise ValueError("CANDIDATE_PATH_INVALID")
    return target, checksum, quote


def _quotes(raw):
    body = json.loads(raw, parse_float=Decimal)
    data = body["data"]
    columns = data["fields"]
    if body["code"] != 0 or data["has_more"] is not False or not FIELDS.issubset(columns):
        raise ValueError("CANDIDATE_RESPONSE_INCOMPLETE")
    if len(set(columns)) != len(columns) or not isinstance(data["items"], list):
        raise ValueError("CANDIDATE_COLUMNS_INVALID")
    quotes = {}
    for values in data["items"]:
        item = dict(zip(columns, values, strict=True))
        key = (item["ts_code"], item["trade_date"])
        if key in quotes:
            raise ValueError("CANDIDATE_DUPLICATE_QUOTE")
        quotes[key] = item
    return quotes


def _match(row, quotes):
    obs = row["observations"]
    expected = obs["quote"]
    day = row["required_date"]
    quote = quotes.get((row["field"].split(":", 1)[1], day.replace("-", "")))
    if not quote or expected["date"] != day or expected["source_ref"] != obs["source"]["id"]:
        return False
    for source, field in (("close", "close"), ("pre_close", "previous_close"), ("pct_chg", "change_pct")):
        a, b = quote.get(source), expected.get(field)
        if isinstance(a, bool) or isinstance(b, bool) or a is None or b is None:
            return False
        try:
            actual, recorded = Decimal(str(a)), Decimal(str(b))
        except ArithmeticError:
            return False
        if not actual.is_finite() or actual != recorded or (source != "pct_chg" and actual <= 0):
            return False
    return True


def _timing(src, cutoff):
    # 交易日、网页标注的日期和确切的公开时刻是不同信息。晚抓不能自行推断早已公开。
    seen = src.get("available_at") or src.get("received_at")
    public = src.get("published_at")
    seen = datetime.fromisoformat(seen) if seen else None
    public = datetime.fromisoformat(public) if public else None
    if any(stamp.tzinfo is None for stamp in (seen, public) if stamp):
        return "TIME_UNKNOWN"
    if public and (public > cutoff or seen and public > seen):
        return "TIME_CONFLICT"
    if seen and seen <= cutoff:
        return "OBSERVED_BY_CUTOFF"
    if public and public <= cutoff:
        return "PUBLIC_TIME_TO_VERIFY"
    return "LATE_WITHOUT_EXACT_PUBLIC_TIME" if seen else "TIME_UNKNOWN"


def _fetch(path, checksum, repo):
    try:
        size = path.stat().st_size
        meta = None
    except FileNotFoundError:
        meta = repo.metadata(path=path)
        if not meta or meta.source_hash != checksum:
            raise ValueError("CANDIDATE_ORIGINAL_UNKNOWN") from None
        size = meta.source_size
    if not 0 < size <= MAX_SIZE:
        raise ValueError("CANDIDATE_SIZE_LIMIT")
    raw = original_bytes(path, expected_hash=checksum, repo=repo, metadata=meta)
    if len(raw) != size or sha256(raw).hexdigest() != checksum:
        raise ValueError("CANDIDATE_BYTES_CHANGED")
    return raw, "archive" if meta else "file"


def inspect(ledgers, repo):
    cache, sources, results = {}, [], []
    for code, ledger in ledgers.items():
        cutoff = scheduled_information_cutoff(ledger["window"], code)
        if ledger["fund_code"] != code or str(cutoff.date()) != DAY or ledger["day"] != DAY:
            raise ValueError("CANDIDATE_WRONG_BATCH")
        for row in ledger["items"]:
            if row["status"] != "REUSED_VERIFIED":
                continue
            if row["fund_code"] != code:
                raise ValueError("CANDIDATE_WRONG_FUND")
            check = {"code": code, "field": row["field"], "required_date": row.get("required_date")}
            results.append(check)
            if row["field"] in {"advice_ledger", "advice_funding", "VALUATION_CALENDAR"}:
                check["result"] = "CALENDAR_PENDING" if row["field"] == "VALUATION_CALENDAR" else "INTERNAL_PENDING"
                continue
            src = row["observations"]["source"]
            path, checksum, quote = _path(row, src)
            key = path, checksum, quote
            if key not in cache:
                if len(cache) >= MAX_FILES:
                    raise ValueError("CANDIDATE_FILE_LIMIT")
                raw, mode = _fetch(path, checksum, repo)
                cache[key] = _quotes(raw) if quote else {}
                sources.append({"sha256": checksum, "bytes": len(raw), "mode": mode, "market": quote})
            check.update(sha256=checksum, timing=_timing(src, cutoff))
            if quote:
                check["result"] = "QUOTE_MATCH" if _match(row, cache[key]) else "QUOTE_DIFFERENCE"
            else:
                check["result"] = "REPORT_BYTES_ONLY"
    return {"day": DAY, "sources": sources, "input_hashes": {k: digest(v) for k, v in ledgers.items()},
            "rows": results, "counts": dict(Counter(r["result"] for r in results)),
            "timing": dict(Counter(r["timing"] for r in results if "timing" in r)), "production_accepted": 0,
            "scope": "只核原件摘要、行情代码及日期、收盘、前收和涨跌幅。报告只核原始字节。"
                     "未核授权、公告适用范围、完整公开依据或账户版本，未变更旧状态。"}


def main():
    from app.services.fund_exposure_common import now

    at = now()
    storage_check(at.replace(hour=0, minute=0, second=0, microsecond=0).isoformat())
    index = json.loads((BASE / "inventory-audit.json").read_bytes())
    ledgers = {}
    for code in ("002112", "008888"):
        folder = PROJECT / ".local-runs" / f"daily-prediction-{DAY.replace('-', '')}-fund-{code}"
        ledger = _load(folder / "supplement-funds" / (code + ".json"))
        if digest(ledger) != index["inputs"][code]["receipt_hash"]:
            raise ValueError("CANDIDATE_LEDGER_CHANGED")
        ledgers[code] = ledger
    with get_nav_preview_engine().connect() as conn:
        conn.execute(text("SET TRANSACTION READ ONLY"))
        conn.execute(text("SET LOCAL statement_timeout = 1000"))
        conn.execute(text("SET LOCAL lock_timeout = 250"))
        if conn.execute(text("SHOW transaction_read_only")).scalar_one() != "on":
            raise ValueError("CANDIDATE_DB_NOT_READ_ONLY")
        result = inspect(ledgers, MaterialRepository(conn))
        conn.rollback()
    path = BASE / "candidate-integrity.json"
    if path.absolute() != path.resolve():
        raise ValueError("CANDIDATE_OUTPUT_PATH")
    raw = canonical(result).encode("utf-8")
    if not path.exists():
        with path.open("xb") as stream:
            stream.write(raw)
    if path.read_bytes() != raw:
        raise ValueError("CANDIDATE_REPORT_CHANGED")
    print(canonical({"files": len(result["sources"]), "bytes": sum(s["bytes"] for s in result["sources"]),
                     "counts": result["counts"], "timing": result["timing"]}))


if __name__ == "__main__":
    main()
