"""基金管理人官网净值同步；以来源身份入库，不冒充第三方供应商。"""

import json
from datetime import UTC, date, datetime
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db.session import get_engine
from app.integrations.dbfund_supplement import NAV_URL, client, fetch, parse_nav_page
from app.models.fund import NavDaily, SourceRegistry
from app.repositories.fund_sync import (
    TUSHARE_SOURCE_CODE,
    NavDailyUpsert,
    upsert_nav_daily_batch,
)
from app.services.direction_1d_protocol import digest

DBFUND_SOURCE_CODE = "DBFUND_OFFICIAL_NAV"
OFFICIAL_NAV_CODES = frozenset({"002112"})


def ensure_dbfund_source(session: Session) -> SourceRegistry:
    source = session.scalar(select(SourceRegistry).where(SourceRegistry.source_code == DBFUND_SOURCE_CODE))
    if source is None:
        source = SourceRegistry(source_code=DBFUND_SOURCE_CODE, rate_limit_per_minute=30, retention_days=365)
        session.add(source)
    source.display_name = "德邦基金官网公开净值"
    source.source_kind = "FUND_PUBLISHER"
    source.license_scope = "德邦基金官网公开基金份额净值；仅用于本机基金雷达展示、分析和模拟账本。"
    source.rate_limit_per_minute = 30
    source.retention_days = 365
    source.enabled = True
    source.authorized_api_names = ["fund_nav"]
    source.authorization_verified_at = datetime.now(UTC)
    session.flush()
    return source


def official_nav_records(raw: bytes, *, cutoff: date) -> tuple[NavDailyUpsert, ...]:
    value = json.loads(raw)
    rows = parse_nav_page(value, 1, cutoff)
    if int(value["totalCount"]) != len(rows) or int(value["totalPage"]) != 1:
        raise ValueError("OFFICIAL_NAV_INCOMPLETE")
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


def sync_official_nav(code: str, start: date, end: date) -> dict | None:
    if code not in OFFICIAL_NAV_CODES:
        return None
    if start > end:
        raise ValueError("OFFICIAL_NAV_DATE_RANGE_INVALID")
    with client() as http:
        raw, receipt = fetch(
            http,
            NAV_URL,
            params={"fundcode": code, "from": str(start), "to": str(end), "pages": "1-100"},
            reuse=False,
        )
    records = official_nav_records(raw, cutoff=end)
    with Session(get_engine()) as session, session.begin():
        source = ensure_dbfund_source(session)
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
        stats = upsert_nav_daily_batch(session, source_id=source.source_id, records=records)
    return {
        "fund_code": code,
        "source": DBFUND_SOURCE_CODE,
        "fetched_count": len(records),
        "created_count": stats.created_count,
        "updated_count": stats.updated_count,
        "skipped_count": stats.skipped_count,
        "latest_nav_date": max((record.nav_date for record in records), default=None),
        "receipt_sha256": receipt["sha256"],
    }
