"""中证 000171 仅用核准范围内的同日留存原件复核显示精度，不推断舍入规则。"""

import json
from datetime import datetime, time, timedelta
from decimal import Decimal
from hashlib import sha256

from sqlalchemy import inspect, select

from app.integrations.fund_publisher_samples import PAGES, csindex_000171
from app.models.fund import SourceRegistry
from app.services import original_downloads as originals
from app.services.direction_1d_protocol import ZONE, calendar, digest
from app.services.fund_evidence_index import hashed, stamp
from app.services.fund_evidence_quotes import CSI_CODE, CSI_KEY, parse_csi_response
from app.services.fund_exposure_common import PROJECT, read
from app.services.fund_f03_sources import Unavailable
from app.services.fund_ready_sources_receipts import check, original, permission, request, validate
from app.services.material_content import location_exists

PROVIDER, RESOURCE = "CSINDEX", "index-perf"
LIMIT = 512 * 1024


def owner_id():
    path = PROJECT / ".local-runs/automation-owner/account.json"
    check(path.resolve() == path and 0 < path.stat().st_size <= 4096, "DENIED")
    owner = json.loads(path.read_bytes())["owner_user_id"]
    check(owner and isinstance(owner, str), "DENIED")
    return owner


def _registered(conn):
    if conn.dialect.name == "sqlite" and not inspect(conn).has_table(SourceRegistry.__tablename__):
        return None
    return conn.execute(select(SourceRegistry.__table__).where(
        SourceRegistry.source_code == PROVIDER)).mappings().first()


def _grant(conn, owner, purpose, period, cutoff, current):
    row = _registered(conn)
    check(row and row["enabled"] is True and row["source_code"] == PROVIDER
          and isinstance(row["authorized_api_names"], list) and RESOURCE in row["authorized_api_names"]
          and row["rate_limit_per_minute"] > 0 and row["retention_days"] > 0
          and row["authorization_verified_at"], "NO_PERMISSION")
    expected = dict(fund_code="002112", purpose=purpose, resource=RESOURCE, entity="index:" + CSI_KEY,
                    market="CN", field="CLOSE:" + CSI_KEY, basis="PRICE")
    try:
        scope = json.loads(row["license_scope"])
        valid = (scope["use"] == "AUTHORIZED_RESEARCH_REPLAY" and scope["store_original"] is True
                 and scope["recheck"] is True and scope["owner_hash"] == hashed(owner)
                 and isinstance(scope["permissions"], list) and expected in scope["permissions"]
                 and scope["period_from"] <= period <= scope["period_through"])
        verified = stamp(row["authorization_verified_at"])
        start, end = stamp(scope["valid_from"]), stamp(scope["expires_at"])
    except (ValueError, TypeError, KeyError):
        raise Unavailable("NO_PERMISSION") from None
    check(valid and verified <= start <= min(cutoff, current) and max(cutoff, current) < end, "DENIED")
    version = digest([PROVIDER, str(row["source_id"]), verified, row["retention_days"],
                      row["rate_limit_per_minute"], scope])
    return start, end, row["retention_days"], version


def _official(params):
    # 旧的无版本号原件可能早于后来登记的更正。只要相同请求出现异版，不取旧版作核准依据。
    source, _ = originals._identities(PAGES[CSI_KEY], "json", params, None)
    path = originals._receipt_path("original-download-sources", source)
    known = read(path) if location_exists(path) else None
    if known is not None:
        check(known["multiple_contents"] is False, "AMBIGUOUS")
    found = originals.lookup_original(PAGES[CSI_KEY], "json", LIMIT, params=params)
    if found and known is not None:
        check(known["sha256"] == found[1]["sha256"], "VERSION_CHANGED")
    return found


def compare(vendor, raw, previous, day):
    entry, = parse_csi_response(vendor).values()
    check(entry["ts_code"] == CSI_CODE and entry["trade_date"] == day.strftime("%Y%m%d"), "WRONG_BASIS")
    # 先拒绝重复字段，避免不同解析器对同一原件选择不同收盘。
    def unique(pairs):
        check(len(dict(pairs)) == len(pairs), "WRONG_BASIS")
        return dict(pairs)

    json.loads(raw, object_pairs_hook=unique)
    reference = csindex_000171(raw, previous, day)
    checks = {}
    for name in ("close", "pre_close", "pct_chg"):
        a, b = Decimal(entry[name]), Decimal(reference[name])
        step = Decimal(1).scaleb(max(a.as_tuple().exponent, b.as_tuple().exponent))
        checks[name] = dict(identical=a == b, coarser_decimals=-step.as_tuple().exponent,
                            within_half_last_digit=abs(a - b) <= step / 2)
    status = "MATCH" if all(v["identical"] for v in checks.values()) else (
        "ROUNDING_REVIEW" if all(v["within_half_last_digit"] for v in checks.values()) else "CONFLICT")
    return dict(status=status, checks=checks)


def precision(conn, item, cutoff, *, current, owner_hash=None, purpose="RATING"):
    """仅查共享原件索引。收盘样本截图、事后测通、许可文本和自报差值都不能代替当日凭据。"""
    try:
        check(purpose in {"PREDICTION", "RATING"}, "DENIED")
        through, now = stamp(cutoff), stamp(current)
        day = datetime.strptime(item["params"]["trade_date"], "%Y%m%d").date()
        period = day.isoformat()
        sessions, _ = calendar()
        check(day in sessions and day != sessions[0], "WRONG_BASIS")
        previous = sessions[sessions.index(day) - 1]
        grant = permission(conn, min(through, now))
        validate(item, request(CSI_KEY, period), grant, now)
        check(stamp(item["received_at"]) <= through, "LATE")
        start, end, retention, version = _grant(conn, owner_hash or digest(owner_id()), purpose, period, through, now)
        params = dict(indexCode="000171", startDate=previous.strftime("%Y%m%d"), endDate=day.strftime("%Y%m%d"))
        found = _official(params)
        if not found:
            return dict(status="PRECISION_REVIEW", reason="MISSING_CSINDEX_ORIGINAL")
        raw, meta = found
        check(0 < len(raw) == meta["byte_count"] <= LIMIT and sha256(raw).hexdigest() == meta["sha256"],
              "VERSION_CHANGED")
        received = stamp(meta["received_at"])
        check(max(start, stamp(datetime.combine(day, time(15), ZONE))) <= received <= min(through, now), "LATE")
        expires = min(end, stamp(datetime.fromisoformat(received) + timedelta(days=retention)))
        check(max(through, now) < expires, "EXPIRED")
        result = compare(original(item), raw, previous, day)
        return dict(**result, period=period, previous=previous.isoformat(), purpose=purpose,
                    vendor_sha256=item["sha256"], received_at=received, official_sha256=meta["sha256"],
                    official_receipt=hashed(meta["request_hash"]), grant=version, expires_at=expires,
                    independent_sources=1)
    except Unavailable as exc:
        return dict(status=str(exc))
    except (ValueError, LookupError, TypeError, AttributeError, ArithmeticError, FileNotFoundError):
        return dict(status="PRECISION_REVIEW", reason="UNVERIFIED_CSINDEX_ORIGINAL")
