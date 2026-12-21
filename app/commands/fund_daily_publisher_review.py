"""F01 只读对照。默认不联网，指定 --probe-public 仅核两处当前净值和一次指数。"""

import argparse
import hashlib
from collections import Counter
from datetime import date
from decimal import Decimal

import httpx
from sqlalchemy import text

from app.commands.fund_daily_inventory_audit import DAY, PROJECT, _load
from app.commands.fund_daily_source_probe import save_report
from app.db.session import get_nav_preview_engine
from app.integrations.fund_publisher_samples import PAGES, csindex_000171, publisher_nav
from app.repositories.fund_sync import TUSHARE_SOURCE_CODE as TS
from app.services.direction_1d_protocol import canonical, digest
from app.services.fund_daily_budget import GATE_ROOT
from app.services.fund_exposure_common import now
from app.services.official_fund_nav import DBFUND_SOURCE_CODE as DB
from app.services.prediction_trial_v2 import storage_check

PREVIOUS = date(2026, 12, 14)
TARGET = date(2026, 12, 15)
CODES = ("002112", "008888", "017437")
INDEX = "000171.SH"
LIMIT = 512 * 1024


def inspect_public(http, code):
    params = {"indexCode": "000171", "startDate": "20261214", "endDate": "20261215"} if code == INDEX else {}
    report = {"url": PAGES[code], "params": params, "started_at": now().isoformat(), "published_at": None}
    try:
        with http.stream("GET", PAGES[code], params=params) as resp:
            report["http"] = resp.status_code
            if resp.status_code != 200:
                return report | {"status": "DENIED" if resp.status_code in {401, 403, 429} else "HTTP_FAILURE"}
            raw = bytearray()
            for block in resp.iter_bytes(chunk_size=8192):
                if len(raw) + len(block) > LIMIT:
                    return report | {"status": "RESPONSE_LIMIT"}
                raw.extend(block)
        received = now()
        report.update(received_at=received.isoformat(), sha256=hashlib.sha256(raw).hexdigest(), size=len(raw))
        if report["received_at"] < report["started_at"]:
            return report | {"status": "CLOCK_REVERSED"}
        value = (csindex_000171(bytes(raw), PREVIOUS, TARGET) if code == INDEX else publisher_nav(bytes(raw), code))
        if code != INDEX:
            if date.fromisoformat(value["nav_date"]) > received.date():
                return report | {"status": "FUTURE_NAV_DATE"}
            # 复查时网页已经更新属于正常现象，不能回填历史日期。
            if value["nav_date"] != str(TARGET):
                return report | {"status": "OTHER_NAV_DATE", "nav_date": value["nav_date"]}
        return report | {"status": "SAMPLE", "sample": value}
    except httpx.HTTPError:
        return report | {"status": "NETWORK_ERROR"}
    except (ArithmeticError, ValueError, TypeError) as error:
        reason = str(error)
        return report | {"status": "NEEDS_REVIEW",
                         "reason": reason if reason.startswith(("CSINDEX_", "PUBLISHER_")) else "INVALID_FORMAT"}


def nav_records():
    with get_nav_preview_engine().connect() as conn:
        conn.execute(text("SET TRANSACTION READ ONLY"))
        conn.execute(text("SET LOCAL statement_timeout=1200"))
        if conn.execute(text("SHOW transaction_read_only")).scalar_one() != "on":
            raise ValueError("READ_ONLY_REQUIRED")
        rows = conn.execute(text("""
            SELECT n.fund_code, n.nav_date, s.source_code, n.ann_date, n.unit_nav, n.accumulated_nav
              FROM nav_daily n JOIN source_registry s USING (source_id)
             WHERE n.fund_code IN ('002112','008888','017437') AND n.nav_date BETWEEN :first AND :last
               AND s.source_code IN (:a,:b) LIMIT 13
        """), {"first": PREVIOUS, "last": TARGET, "a": DB, "b": TS}).mappings().all()
        conn.rollback()
    entries = {}
    for row in rows:
        key = row["fund_code"], str(row["nav_date"]), row["source_code"]
        if key in entries or (key[2] == DB and key[0] != "002112"):
            raise ValueError("NAV_DUPLICATE_OR_FOREIGN")
        entries[key] = {field: str(val) if val is not None else None for field, val in row.items()}
    return entries


def compare(code, day, manager, vendor):
    """同份额、同估值日、同净值口径才对照。这个结果绝不代表原截点通过。"""
    if not manager and not vendor:
        return "NO_SAMPLE"
    for item in (manager, vendor):
        if item and (item["fund_code"], item["nav_date"]) != (code, day):
            return "WRONG_SHARE_OR_DAY"
    if not manager:
        return "MANAGER_UNCHECKED"
    if not vendor:
        return "VENDOR_DATE_MISSING"
    for field in ("unit_nav", "accumulated_nav"):
        values = [r.get(field) for r in (manager, vendor)]
        if None in values:
            return "UNIT_ONLY" if field == "accumulated_nav" else "FIELD_MISSING"
        pair = [Decimal(str(v)) for v in values]
        if any(not v.is_finite() or v <= 0 for v in pair):
            return "INVALID_VALUE"
        if pair[0] != pair[1]:
            return "CONFLICT"
    return "MATCH"


def review(live=False, transport=None):
    records = nav_records()
    refresh = {}
    for code in CODES:
        folder = PROJECT / ".local-runs" / f"daily-prediction-20261216-fund-{code}"
        original = _load(folder / "simulation-market-refresh.json")
        item, = original["items"]
        if item["fund_code"] != code or item["status"] != "SUCCEEDED":
            raise ValueError("REFRESH_IDENTITY")
        refresh[code] = {"checked_at": original["checked_at"], "receipt_hash": digest(original),
                         "source": item["source"], "latest_nav_date": item["latest_nav_date"]}
    public = {}
    if live:
        with httpx.Client(timeout=httpx.Timeout(6.0, connect=3.0), transport=transport, follow_redirects=False) as http:
            for key in PAGES:
                public[key] = inspect_public(http, key)
    checks = []
    for code in CODES:
        for day in map(str, (PREVIOUS, TARGET)):
            manager = records.get((code, day, DB)) if code == "002112" else (
                public.get(code, {}).get("sample") if day == str(TARGET) else None)
            vendor = records.get((code, day, TS))
            checks.append({"fund_code": code, "day": day, "status": compare(code, day, manager, vendor),
                           "manager_hash": digest(manager) if manager else None,
                           "vendor_hash": digest(vendor) if vendor else None,
                           "vendor_announcement_date": vendor.get("ann_date") if vendor else None})
    return {"day": DAY, "checked_at": now().isoformat(), "live": live, "refresh": refresh, "public": public,
            "nav_checks": checks, "nav_counts": dict(Counter(c["status"] for c in checks)),
            "production_accepted": 0, "scope": "当前样本和库内两日对照。无原截点的精确公开证明，禁止回填或发布。"}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--probe-public", action="store_true")
    args = parser.parse_args()
    start = now()
    since = start.replace(hour=0, minute=0, second=0, microsecond=0).isoformat()
    storage_check(since)
    report = review(args.probe_public)
    storage_check(since)
    path = GATE_ROOT / "reports" / str(start.date()) / f"publisher-review-{start:%H%M%S}.json"
    save_report(report, path)
    print(canonical({"path": str(path), "counts": report["nav_counts"],
                     "public": {k: v.get("reason", v["status"]) for k, v in report["public"].items()}}))


if __name__ == "__main__":
    main()
