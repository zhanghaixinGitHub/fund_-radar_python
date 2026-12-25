"""只读本地行情和版本。008888 模拟结算另核本人账户起点及本地凭证，不获取外部行情。"""

import hashlib
import json
from datetime import date, datetime
from typing import Literal
from zoneinfo import ZoneInfo

from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import select, text
from sqlalchemy.orm import Session

from app.db.session import get_engine
from app.models.fund import NavDaily
from app.repositories.fund_sync import TUSHARE_SOURCE_CODE
from app.services.official_fund_nav import DBFUND_SOURCE_CODE, OFFICIAL_NAV_CODES
from app.services.trading_calendar import load_current_calendar


class RevisionQuery(BaseModel):
    model_config = ConfigDict(extra="forbid")
    key: str = Field(min_length=1, max_length=64)
    fund_code: str = Field(pattern=r"^[0-9]{6}$")
    start_date: date
    end_date: date
    # SIMULATION 检查结算区间；LABEL 只检查原预测的基准日、目标日与目标日权益事件。
    kind: Literal["SIMULATION", "LABEL"]

    @model_validator(mode="after")
    def valid_range(self):
        today = datetime.now(ZoneInfo("Asia/Shanghai")).date()
        if not self.start_date <= self.end_date <= today or (self.end_date - self.start_date).days > 3660:
            raise ValueError("行情版本查询范围不合法")
        return self


class RevisionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    items: list[RevisionQuery] = Field(min_length=1, max_length=50)

    @model_validator(mode="after")
    def unique_keys(self):
        if len({q.key for q in self.items}) != len(self.items):
            raise ValueError("查询标识不能重复")
        return self


# 由数据库在有界区间内聚合，每个查询只返回一行摘要。使用内容而非更新时间，
# 相同数据重新同步不会导致复盘；旧日期修正、删除、公告日变化均会改变版本。
# 参数绑定的 JSON 表限定 50 项；净值按基金、来源、日期定位，避免逐条 HTTP 查询。
REVISION_SQL = text("""
    WITH requested AS (
      SELECT * FROM jsonb_to_recordset(CAST(:queries AS jsonb))
      AS q(key text, fund_code text, start_date date, end_date date, kind text)
    )
    SELECT q.key, n.version AS nav_version, d.version AS dividend_version,
      (n.ready AND s.enabled AND s.authorized_api_names ? 'fund_nav') AS ready,
      jsonb_build_array(s.source_id,s.enabled,s.authorized_api_names,s.retention_days) AS source_version,
      CASE WHEN q.kind='SIMULATION' THEN jsonb_build_array(
        f.source_code,f.fund_name,r.status,r.dividends_verified_at,r.message) END AS settlement_version
    FROM requested q
    LEFT JOIN source_registry s ON s.source_code=:source
    LEFT JOIN fund_share_class f ON f.fund_code=q.fund_code
    LEFT JOIN simulation_market_refresh r ON r.fund_code=q.fund_code
    LEFT JOIN LATERAL (
      SELECT md5(COALESCE(string_agg(jsonb_build_array(nav_date,unit_nav,accumulated_nav,
                 ann_date,content_hash)::text, '|' ORDER BY nav_date),'')) AS version,
        COALESCE(bool_or(nav_date=q.end_date AND unit_nav>0
                 AND (ann_date IS NULL OR ann_date<=:today)),false) AS ready
      FROM nav_daily WHERE fund_code=q.fund_code AND source_id=s.source_id
        AND nav_date BETWEEN q.start_date AND q.end_date
        AND (q.kind='SIMULATION' OR nav_date IN (q.start_date,q.end_date))
    ) n ON true
    LEFT JOIN LATERAL (
      SELECT md5(COALESCE(string_agg(jsonb_build_array(source_event_key,record_date,ex_date,
                 nav_ex_date,pay_date,cash_dividend,process_status,content_hash)::text,
                 '|' ORDER BY source_event_key),'')) AS version
      FROM fund_dividend WHERE fund_code=q.fund_code AND source_id=s.source_id
        AND (q.kind='SIMULATION' OR ex_date=q.end_date OR nav_ex_date=q.end_date)
    ) d ON true
    ORDER BY q.key
""")


OFFICIAL_REVISION_SQL = text("""
    WITH requested AS (
      SELECT * FROM jsonb_to_recordset(CAST(:queries AS jsonb))
      AS q(key text, fund_code text, start_date date, end_date date, kind text)
    )
    SELECT q.key, n.version AS official_nav_version,
      (n.ready AND s.enabled AND s.authorized_api_names ? 'fund_nav') AS official_ready,
      jsonb_build_array(s.source_id,s.enabled,s.authorized_api_names,s.retention_days) AS official_source_version
    FROM requested q
    LEFT JOIN source_registry s ON s.source_code=:source
    LEFT JOIN LATERAL (
      SELECT md5(COALESCE(string_agg(jsonb_build_array(nav_date,unit_nav,accumulated_nav,
                 ann_date,content_hash)::text, '|' ORDER BY nav_date),'')) AS version,
        COALESCE(bool_or(nav_date=q.end_date AND unit_nav>0
                 AND (ann_date IS NULL OR ann_date<=:today)),false) AS ready
      FROM nav_daily WHERE fund_code=q.fund_code AND source_id=s.source_id
        AND nav_date BETWEEN q.start_date AND q.end_date
        AND (q.kind='SIMULATION' OR nav_date IN (q.start_date,q.end_date))
    ) n ON true
    ORDER BY q.key
""")


def revision_of(row: dict) -> str:
    """就绪状态也属于版本：未来公告到达可用日期时，未修改的净值仍能触发首次核对。"""
    value = {key: value for key, value in row.items() if key != "key"}
    return hashlib.sha256(json.dumps(value, sort_keys=True, default=str).encode()).hexdigest()


def _eid_revisions(connection, items, rows, at):
    """只唤醒 008888 的账本复核。公告检索不能把到期标签或分红证明改成已齐。"""
    queries = {q.key: q for q in items if q.kind == "SIMULATION" and q.fund_code == "008888"}
    if not queries:
        return
    from app.services.simulation_dividend_eid import signed_revision
    from app.services.simulation_market import _eid_source, _eid_visible

    with Session(connection) as session:
        source = _eid_source(session)
        if source is None:
            return
        # 一次查询合并相同基金的多个区间。沿用账本读价条件，日线失效时版本同步变化。
        statement = select(NavDaily).where(
            NavDaily.fund_code == "008888", NavDaily.source_id == source.source_id, NavDaily.unit_nav > 0,
            NavDaily.nav_date.between(min(q.start_date for q in queries.values()),
                                      max(q.end_date for q in queries.values())),
        ).order_by(NavDaily.nav_date)
        prices = [(n.nav_date, n.content_hash, n.source_published_at) for n in session.scalars(statement)
                  if _eid_visible(n, source, at)]
        interval = signed_revision(session) if prices else None
        for row in rows:
            query = queries.get(row["key"])
            if query is None:
                continue
            points = [p for p in prices if query.start_date <= p[0] <= query.end_date]
            if points:
                row["eid_nav_version"] = [source.source_id, source.authorization_verified_at, points]
                if interval:
                    row["eid_interval_proof"] = interval
                row["ready"] = bool(row["ready"] or points[-1][0] == query.end_date)


def read_revisions(request: RevisionRequest) -> dict:
    at = datetime.now(ZoneInfo("Asia/Shanghai"))
    today = at.date()
    with get_engine().connect() as connection:
        rows = [dict(row) for row in (
            connection.execute(
                REVISION_SQL,
                {
                    "queries": json.dumps([q.model_dump(mode="json") for q in request.items]),
                    "source": TUSHARE_SOURCE_CODE,
                    "today": today,
                },
            )
            .mappings()
            .all()
        )]
        from app.services.simulation_dividend_coverage import add_revisions

        add_revisions(connection, request.items, rows)
        _eid_revisions(connection, request.items, rows, at)
        official_items = [q for q in request.items if q.fund_code in OFFICIAL_NAV_CODES]
        if official_items:
            official_rows = connection.execute(
                OFFICIAL_REVISION_SQL,
                {
                    "queries": json.dumps([q.model_dump(mode="json") for q in official_items]),
                    "source": DBFUND_SOURCE_CODE,
                    "today": today,
                },
            ).mappings().all()
            official_by_key = {row["key"]: dict(row) for row in official_rows}
            for row in rows:
                official = official_by_key.get(row["key"])
                if official is not None:
                    official_ready = bool(official.pop("official_ready"))
                    row.update(official)
                    row["ready"] = bool(row["ready"] or official_ready)
    return {
        "calendar_revision": load_current_calendar().content_hash,
        "items": [{"key": row["key"], "revision": revision_of(dict(row)), "ready": bool(row["ready"])} for row in rows],
    }
