"""017437 取件资格小样本。财政部单月公共数据只作核对，不改变业务来源授权。"""

from datetime import datetime
from decimal import Decimal
from hashlib import sha256
from xml.etree import ElementTree

import httpx

from app.integrations.fund_pilot_markets import REAL
from app.services.direction_1d_protocol import ZONE
from app.services.fund_ready_overseas_sources import PARSERS, RULE
from app.services.original_downloads import fetch_original, lookup_original, read_original_receipt

LIMIT = 128 * 1024
ROOT = "https://home.treasury.gov/"
CATALOG = "https://catalog.data.gov/dataset/daily-treasury-real-yield-curve-rates"
METADATA = {
    "catalog": CATALOG,
    "license": "http://creativecommons.org/publicdomain/zero/1.0/",
    "api": ROOT + "treasury-daily-interest-rate-xml-feed",
    "method": ROOT + "policy-issues/financing-the-government/interest-rate-statistics/treasury-yield-curve-methodology",
    "provider": "U.S. Treasury",
    "series": "daily_treasury_real_yield_curve",
    "column": "TC_10YEAR",
    "basis": "10-year real constant maturity, TIPS",
    "unit": "percent",
    "access": "CC0_PUBLIC_DATA",
    "automated_month_query": "DOCUMENTED_API",
    "local_research_and_storage": "CC0_DATA",
    "local_production_grant": "CHECK_SEPARATELY",
    "checked_on": "2026-12-17",
    "license_expiry": None,
    "publication_rule": "通常美东18时前可用，可能延迟。冬令时对应次日北京时间07时，不能推定准点可用。",
}
# 同一月的一次请求覆盖普通交易日、感恩节休市及次日提前收市。不是当轮行情。
MONTH = "202611"
URL = REAL + MONTH
FEED_ID = REAL.split("?", 1)[0] + "-item?data=daily_treasury_real_yield_curve"
NORMAL, HOLIDAY, EARLY = "2026-11-25", "2026-11-26", "2026-11-27"
# 限量核样后锁定实收原件和联储公开对照。重新运行时仅复用同版回执。
OBSERVED = "4a54f7c622e14b3fb87104cdbb15be473e766c3b91a2fb496d7364033fcafc84"
CONTROL = {NORMAL: "2.73", HOLIDAY: None, EARLY: "2.79"}


def validate_xml(raw):
    if not 0 < len(raw) <= LIMIT or b"<!DOCTYPE" in raw.upper() or b"<!ENTITY" in raw.upper():
        raise ValueError("UNSAFE_XML")
    try:
        root = ElementTree.fromstring(raw)
    except ElementTree.ParseError:
        raise ValueError("INVALID_XML") from None
    if root.tag != "{http://www.w3.org/2005/Atom}feed" or any(
        element.get("rel") == "next" for element in root.findall("{*}link")
    ):
        raise ValueError("NOT_COMPLETE_FEED")
    if root.findtext("{*}id") != FEED_ID or root.findtext("{*}title") != "DailyTreasuryRealYieldCurveRateData":
        raise ValueError("WRONG_TREASURY_SERIES")
    seen = set()
    for entry in root.findall("{*}entry"):
        row_id = entry.findtext("{*}id", "").removeprefix(FEED_ID + "&id=")
        if not row_id.isascii() or not row_id.isdecimal() or row_id in seen:
            raise ValueError("WRONG_TREASURY_SERIES")
        if entry.findtext("{*}id", "") != FEED_ID + "&id=" + row_id:
            raise ValueError("WRONG_TREASURY_SERIES")
        seen.add(row_id)
        days = entry.findall(".//{*}NEW_DATE")
        if len(days) != 1 or not str(days[0].text).startswith("2026-11-"):
            raise ValueError("WRONG_TREASURY_MONTH")
    values = PARSERS["REAL_10Y_V1", RULE](raw)
    return {row["as_of"]: row for row in values.values()}


def _download():
    with httpx.stream(
        "GET",
        URL,
        timeout=8,
        follow_redirects=False,
        headers={"Accept": "application/xml", "User-Agent": "FundRadar-Research/1.0"},
    ) as result:
        result.raise_for_status()
        data = bytearray()
        for chunk in result.iter_bytes(8192):
            if len(data) + len(chunk) > LIMIT:
                raise ValueError("FEED_SIZE_LIMIT")
            data.extend(chunk)
        return bytes(data)


def review_treasury(*, probe=False):
    audit = {
        "metadata": METADATA,
        "url": URL,
        "market_requests": 0,
        "production_accepted": False,
        "publication_at": None,
        "before_cutoff_proven": False,
        "parser": "REAL_10Y_V1",
        "next": "按实际授权期核当地登记、同版公开时刻及首次实收。本次仅试单月数据入口。",
    }

    def download():
        audit["market_requests"] += 1
        audit["requested_at"] = datetime.now(ZONE).isoformat()
        return _download()

    try:
        found = lookup_original(URL, "xml", LIMIT)
        if found is None:
            if not probe:
                return {**audit, "status": "SAMPLE_NOT_REQUESTED"}
            found = fetch_original(URL, "xml", LIMIT, download, validate=validate_xml)
        raw, receipt = found
        reread, archived = read_original_receipt(receipt["request_hash"], "xml", LIMIT)
        if (
            raw != reread
            or archived["sha256"] != sha256(raw).hexdigest()
            or receipt["byte_count"] != len(raw)
            or any(archived[k] != receipt[k] for k in ("request_hash", "received_at", "sha256", "byte_count"))
        ):
            raise ValueError("TREASURY_READBACK_CHANGED")
        rows = validate_xml(raw)
        captured = datetime.fromisoformat(receipt["received_at"])
        if captured.tzinfo is None:
            raise ValueError("RECEIPT_TIMEZONE")
        examples = {day: rows.get(day) for day in (NORMAL, HOLIDAY, EARLY)}
        boundaries = NORMAL in rows and EARLY in rows and HOLIDAY not in rows
        matches = boundaries and all(Decimal(rows[day]["value"]) == Decimal(CONTROL[day]) for day in (NORMAL, EARLY))
        status = (
            "DATE_COVERAGE_MISMATCH"
            if not boundaries
            else "VALUE_CONFLICT"
            if not matches
            else "REVISION_REVIEW_REQUIRED"
            if receipt["sha256"] != OBSERVED
            else "SAMPLE_VERIFIED"
        )
        return {
            **audit,
            "status": status,
            "control": {
                "url": "https://fred.stlouisfed.org/data/DFII10",
                "checked_on": "2026-12-17",
                "manual": CONTROL,
                "matches": matches,
                "independent_price_source": False,
            },
            "examples": examples,
            "count": len(rows),
            "first": min(rows),
            "last": max(rows),
            "receipt": {key: receipt[key] for key in ("request_hash", "sha256", "received_at", "byte_count")},
            "version_variants": len({row["updated_at"] for row in rows.values()}),
            "note": "updated 仅为响应内版本时间。未据此证明首发时刻。节日未列值不补零，提前收市另核股票交易所。",
        }
    except httpx.HTTPStatusError as exc:
        code = exc.response.status_code
        return {
            **audit,
            "status": "ACCESS_DENIED" if code in {401, 403} else "RATE_LIMITED" if code == 429 else "HTTP_FAILURE",
            "status_code": code,
        }
    except httpx.RequestError as exc:
        return {**audit, "status": "NETWORK_FAILURE", "exception": type(exc).__name__}
    except (ValueError, TypeError, KeyError) as exc:
        return {
            **audit,
            "status": "REVIEW_REQUIRED",
            "exception": type(exc).__name__,
            "reason": str(exc) if str(exc).isidentifier() and str(exc).isupper() else "SCHEMA_OR_DIGEST",
        }
