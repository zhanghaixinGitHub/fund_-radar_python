"""F01 同口径来源判定。只返回候选和拒绝原因，不能写入业务或作为正式验收。"""

import re
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal


@dataclass(frozen=True)
class Need:
    code: str
    field: str
    day: date
    unit: str
    cutoff: datetime
    close: datetime | None = None
    session: str | None = None


@dataclass(frozen=True)
class Sample:
    source: str
    origin: str
    status: str
    allowed: bool
    code: str = ""
    field: str = ""
    day: date | None = None
    unit: str = ""
    value: Decimal | str | None = None
    observed: datetime | None = None
    published: datetime | None = None
    received_version: str = ""
    checked_version: str = ""
    publication_version: str = ""
    valid_until: datetime | None = None
    pages: tuple[int, ...] = ()
    last_page: int | None = None
    total: int | None = None
    unique_rows: int | None = None
    revised: bool = False
    session: str | None = None


def page_check(pages, last, total, unique):
    """明确页数的目录须从第一页连续到尾页，且不能靠重复条目凑够返回总数。"""
    if not pages and last is None and total is None and unique is None:
        return "NOT_PAGED"
    if (type(last) is not int or type(total) is not int or type(unique) is not int or total < 0
            or last < 1 or len(pages) != last or any(type(v) is not int or v != i for i, v in enumerate(pages, 1))
            or unique != total):
        return "TRUNCATED"
    return "COMPLETE" if total else "EMPTY"


def assess_sample(need: Need, sample: Sample):
    if sample.allowed is not True:
        return "NO_PERMISSION"
    if not sample.origin or not sample.source:
        return "MISSING_IDENTITY"
    if sample.status != "SAMPLE":
        return sample.status if sample.status in {
            "EMPTY", "DENIED", "NETWORK_ERROR", "TRUNCATED", "SUSPENDED", "NOT_PUBLISHED",
            "NEEDS_REVIEW", "CONFIG_UNAVAILABLE", "FORMAT_CHANGED", "RATE_LIMITED", "RESPONSE_LIMIT"
        } else "UNKNOWN"
    if need.code != sample.code:
        return "WRONG_SHARE_OR_SECURITY"
    if (sample.field, sample.unit) != (need.field, need.unit):
        return "WRONG_BASIS"
    if sample.day != need.day:
        return "WRONG_DAY"
    if need.session and sample.session != need.session:
        return "WRONG_SESSION"
    if sample.revised:
        return "REVISION_PENDING"
    pages = page_check(sample.pages, sample.last_page, sample.total, sample.unique_rows)
    if pages not in ("NOT_PAGED", "COMPLETE"):
        return pages
    if not re.fullmatch("[0-9a-f]{64}", sample.received_version) or sample.received_version != sample.checked_version:
        return "VERSION_UNVERIFIED"
    times = (need.cutoff, need.close, sample.observed, sample.published, sample.valid_until)
    if not sample.observed or any(d is not None and (d.tzinfo is None or d.utcoffset() is None) for d in times):
        return "TIME_UNVERIFIED"
    if sample.valid_until and sample.valid_until <= max(need.cutoff, sample.observed):
        return "EXPIRED"
    at = sample.observed
    if sample.published:
        if sample.published > sample.observed or sample.published > need.cutoff:
            return "PUBLICATION_CONFLICT" if sample.published > sample.observed else "LATE"
        if sample.publication_version != sample.checked_version:
            return "PUBLICATION_VERSION_UNVERIFIED"
        at = sample.published
    if at > need.cutoff:
        return "LATE"
    if need.close and (at < need.close or need.close > need.cutoff):
        return "NOT_CLOSED"
    value = sample.value
    if isinstance(value, Decimal):
        if not value.is_finite() or (need.field in {"close", "unit_nav", "usd_cny"} and value <= 0):
            return "INVALID_VALUE"
    elif not isinstance(value, str) or not value.strip() or need.field in {"close", "unit_nav", "usd_cny"}:
        return "INVALID_VALUE"
    return "CANDIDATE"


def choose(need: Need, primary: Sample, backup: Sample | None = None):
    """按优先顺序做核查，拒绝冲突和转发冒充独立来源。每次换源都重新验权和时点。"""
    attempts = [primary] if backup is None else [primary, backup]
    checks = [assess_sample(need, point) for point in attempts]
    accepted = [s for s, status in zip(attempts, checks, strict=True) if status == "CANDIDATE"]
    record = {"checks": [{"source": s.source, "reason": reason}
                         for s, reason in zip(attempts, checks, strict=True)],
              "selected": None, "independent": 0}
    if {"REVISION_PENDING", "PUBLICATION_CONFLICT"} & set(checks) or (
            accepted and {"SUSPENDED", "NOT_PUBLISHED"} & set(checks)):
        return record | {"decision": "QUARANTINE"}
    if not accepted:
        return record | {"decision": "WAIT"}
    if len({s.value for s in accepted}) > 1:
        return record | {"decision": "CONFLICT"}
    pick = accepted[0]
    if pick is not primary and primary.origin == pick.origin:
        return record | {"decision": "SAME_ORIGIN_REVIEW"}
    count = min(len({s.origin for s in accepted}), len({s.checked_version for s in accepted}))
    return record | {"decision": "PRIMARY" if pick is primary else "FALLBACK",
                     "selected": pick.source, "independent": count}
