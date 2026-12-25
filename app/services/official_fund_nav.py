"""基金管理人官网净值同步；以来源身份入库，不冒充第三方供应商。"""

import json
import time
from datetime import UTC, date, datetime
from decimal import Decimal, InvalidOperation
from hashlib import sha256

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db.session import get_engine
from app.integrations.dbfund_supplement import NAV_URL, client, fetch, parse_nav_page
from app.models.fund import NavDaily, SourceRegistry
from app.repositories.fund_sync import (
    TUSHARE_SOURCE_CODE,
    NavDailyUpsert,
    upsert_nav_daily_batch,
    valid_source_grant,
)
from app.services.direction_1d_protocol import digest

DBFUND_SOURCE_CODE = "DBFUND_OFFICIAL_NAV"
DBFUND_LICENSE_SCOPE = "德邦基金官网公开基金份额净值；仅用于本机基金雷达展示、分析和模拟账本。"
OFFICIAL_NAV_CODES = frozenset({"002112"})


def ensure_dbfund_source(session: Session) -> SourceRegistry:
    """仅供明确的首次登记。日常净值请求只能使用已有授权。"""
    source = session.scalar(select(SourceRegistry).where(SourceRegistry.source_code == DBFUND_SOURCE_CODE))
    if source is None:
        source = SourceRegistry(
            source_code=DBFUND_SOURCE_CODE,
            display_name="德邦基金官网公开净值",
            source_kind="FUND_PUBLISHER",
            license_scope=DBFUND_LICENSE_SCOPE,
            rate_limit_per_minute=30,
            retention_days=365,
            enabled=True,
            authorized_api_names=["fund_nav"],
            authorization_verified_at=datetime.now(UTC),
        )
        session.add(source)
        session.flush()
    return source


def _official_grant(session: Session, *, lock: bool = False):
    query = select(SourceRegistry).where(SourceRegistry.source_code == DBFUND_SOURCE_CODE)
    source = session.scalar(query.with_for_update(read=True) if lock else query)
    if (
        source is None
        or not valid_source_grant(source, code=DBFUND_SOURCE_CODE, scope=DBFUND_LICENSE_SCOPE)
        or "fund_nav" not in source.authorized_api_names
    ):
        raise PermissionError("OFFICIAL_NAV_NOT_AUTHORIZED")
    return (
        source.source_id,
        source.rate_limit_per_minute,
        source.retention_days,
        source.authorization_verified_at,
        tuple(source.authorized_api_names),
    )


def official_nav_records(raw: bytes, *, cutoff: date) -> tuple[NavDailyUpsert, ...]:
    count, pages, rows = _official_page(raw, 1, cutoff)
    if count != len(rows) or pages not in (0, 1):
        raise ValueError("OFFICIAL_NAV_INCOMPLETE")
    return _nav_records(rows)


def _nav_records(rows):
    return tuple(
        NavDailyUpsert(
            fund_code="002112",
            nav_date=date.fromisoformat(row["date"]),
            unit_nav=Decimal(row["unit_nav"]),
            accumulated_nav=Decimal(row["accum_nav"]),
            ann_date=None,
            content_hash=digest(row),
        )
        for row in rows
    )


class OfficialNavResponseError(ValueError):
    """只表示收到的官网内容不合格，读取回执或预算检查失败须原样中断。"""


def _official_page(raw, page, end):
    try:
        value = json.loads(raw)
        if not isinstance(value, dict) or type(value.get("currentPage")) is not int:
            raise ValueError("OFFICIAL_NAV_PAGE_INVALID")
        count, total = value["totalCount"], value["totalPage"]
        # 德邦未公布指定日净值时，第一页返回总页数 0。只认可实收的完整空表结构。
        if (page == value["currentPage"] == 1 and type(count) is int and type(total) is int
                and count == total == 0 and value.get("dataList") == [] and value.get("isHb") is False
                and set(value) == {"currentPage", "totalPage", "totalCount", "dataList", "isHb"}):
            return 0, 0, []
        if type(count) is not int or type(total) is not int or not (0 <= count <= 10000 and 1 <= total <= 100):
            raise ValueError("OFFICIAL_NAV_PAGE_INVALID")
        return count, total, parse_nav_page(value, page, end)
    except (KeyError, ValueError, TypeError, InvalidOperation, AttributeError) as error:
        raise OfficialNavResponseError(str(error)) from error


def official_nav_pages(code: str, start: date, end: date, get_page) -> tuple[NavDailyUpsert, ...]:
    """逐页核对固定查询。总数变化、错页或重复日期均不得提交已取的前几页。"""
    if code not in OFFICIAL_NAV_CODES or start > end:
        raise ValueError("OFFICIAL_NAV_SCOPE_INVALID")
    days, rows = set(), []
    expected, pages, page = None, 1, 1
    while page <= pages:
        raw = get_page({"fundcode": code, "from": str(start), "to": str(end), "pages": f"{page}-100"})
        count, total, parsed = _official_page(raw, page, end)
        if expected is None:
            expected, pages = count, total
        if (expected, pages) != (count, total):
            raise OfficialNavResponseError("OFFICIAL_NAV_INCOMPLETE")
        if len(parsed) > 100 or (not parsed and (count or pages > 1)):
            raise OfficialNavResponseError("OFFICIAL_NAV_INCOMPLETE")
        for row in parsed:
            if row["date"] < str(start) or row["date"] in days:
                raise OfficialNavResponseError("OFFICIAL_NAV_INCOMPLETE")
            days.add(row["date"])
            rows.append(row)
        page += 1
    if len(rows) != expected:
        raise OfficialNavResponseError("OFFICIAL_NAV_INCOMPLETE")
    return _nav_records(rows)


def sync_official_nav(code: str, start: date, end: date) -> dict | None:
    if code not in OFFICIAL_NAV_CODES:
        return None
    if start > end:
        raise ValueError("OFFICIAL_NAV_DATE_RANGE_INVALID")
    engine = get_engine()
    with Session(engine) as session:
        grant = _official_grant(session)
    source_id, rate, *_ = grant
    last_request = None

    def check_request(_request):
        nonlocal last_request
        if last_request is not None:
            # 后续页和重试均限速、重验授权。等待期间不持有数据库连接。
            time.sleep(max(0, 60 / rate - (time.monotonic() - last_request)))
            with Session(engine) as session:
                if _official_grant(session) != grant:
                    raise PermissionError("OFFICIAL_NAV_GRANT_CHANGED")
        last_request = time.monotonic()

    page_hashes = []
    with client() as http:
        http.event_hooks["request"].append(check_request)

        def get_page(params):
            raw, receipt = fetch(http, NAV_URL, params=params, reuse=False)
            if sha256(raw).hexdigest() != receipt["sha256"]:
                raise RuntimeError("OFFICIAL_NAV_RECEIPT_CHANGED")
            page_hashes.append(receipt["sha256"])
            return raw

        records = official_nav_pages(code, start, end, get_page)
    with Session(engine) as session, session.begin():
        if _official_grant(session, lock=True) != grant:
            raise PermissionError("OFFICIAL_NAV_GRANT_CHANGED")
        provider_id = session.scalar(
            select(SourceRegistry.source_id).where(SourceRegistry.source_code == TUSHARE_SOURCE_CODE)
        )
        if provider_id is not None and records:
            provider_rows = session.scalars(
                select(NavDaily).where(
                    NavDaily.source_id == provider_id,
                    NavDaily.fund_code == code,
                    NavDaily.nav_date.in_(tuple(record.nav_date for record in records)),
                )
            ).all()
            for row in provider_rows:
                official = next(record for record in records if record.nav_date == row.nav_date)
                if row.unit_nav != official.unit_nav or (
                    row.accumulated_nav is not None and row.accumulated_nav != official.accumulated_nav
                ):
                    raise ValueError("OFFICIAL_NAV_PROVIDER_CONFLICT")
        stats = upsert_nav_daily_batch(session, source_id=source_id, records=records)
    return {
        "fund_code": code,
        "source": DBFUND_SOURCE_CODE,
        "fetched_count": len(records),
        "created_count": stats.created_count,
        "updated_count": stats.updated_count,
        "skipped_count": stats.skipped_count,
        "latest_nav_date": max((record.nav_date for record in records), default=None),
        "receipt_sha256": page_hashes[0] if len(page_hashes) == 1 else None,
        "page_sha256s": page_hashes,
    }
