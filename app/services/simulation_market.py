"""为 Java 模拟账本提供同源、带版本的行情；刷新只覆盖已登记基金。"""

import re
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from sqlalchemy import select, text
from sqlalchemy.orm import Session

from app.core.logging import get_logger
from app.core.market_observability import market_stage, observe_market_connection, observe_market_read
from app.db.session import get_engine
from app.integrations import tushare_access
from app.models.fund import FundDividend, FundShareClass, NavDaily, SourceRegistry
from app.repositories.fund_sync import TUSHARE_SOURCE_CODE
from app.schemas.simulation_market import SimulationDividend, SimulationMarket, SimulationNav
from app.services.fund_catalog_read import get_fund
from app.services.official_fund_nav import DBFUND_SOURCE_CODE, OFFICIAL_NAV_CODES, _official_grant, sync_official_nav
from app.services.tushare_fund_sync import TushareFundSyncService

logger = get_logger(__name__)
SHANGHAI = ZoneInfo("Asia/Shanghai")


def unsupported_reason(fund, *, eid_source=None) -> str | None:
    """所有已登记基金统一按净值模拟，只校验计算所需的行情基础。

    类型、场内外、存续状态和资料同步状态不再决定模拟资格；这些属性不能
    代表真实渠道是否允许交易。保留同源正净值校验，防止用演示值或零值算份额。
    """
    approved_source = fund.data_source == TUSHARE_SOURCE_CODE or (
        fund.data_source == DBFUND_SOURCE_CODE and getattr(fund, "fund_code", None) in OFFICIAL_NAV_CODES
    ) or (
        eid_source is not None and getattr(fund, "fund_code", None) == "008888"
        and fund.data_source == eid_source.source_code
    )
    if not approved_source or not fund.unit_nav or fund.unit_nav <= 0:
        return "尚无可核验的同源单位净值。"
    return None


def _eid_source(session):
    """目录可读到所有来源，账本只允许本人核准的 008888 披露净值。"""
    from app.services import fund_008888_eid as eid

    row = session.scalar(select(SourceRegistry).where(SourceRegistry.source_code == eid.SOURCE))
    if row is not None and eid.valid(row) and "fund_nav" in row.authorized_api_names:
        return row
    return None


def _eid_visible(nav, source, at):
    # 只有官网收件上界，不虚构公告日。过期、晚到、登记前资料不进入当前净值核算。
    received = nav.source_published_at
    return (nav.fund_code == "008888" and nav.source_id == source.source_id
            and received is not None and source.authorization_verified_at <= received <= at
            and nav.nav_date <= received.astimezone(SHANGHAI).date()
            and source.authorization_verified_at <= nav.created_at <= at and nav.updated_at <= at
            and at < received + timedelta(days=source.retention_days)
            and (nav.ann_date is None or nav.nav_date <= nav.ann_date <= at.date())
            and nav.accumulated_nav is not None and nav.accumulated_nav > 0)


def merge_nav_sources(rows):
    from app.services.fund_008888_eid import SOURCE as eid_source

    selected = {}
    for nav, source_code in rows:
        if source_code == eid_source and nav.fund_code != "008888":
            raise ValueError("OFFICIAL_NAV_SHARE_MISMATCH")
        current = selected.get(nav.nav_date)
        if current is not None:
            previous, _ = current
            if previous.unit_nav != nav.unit_nav or (
                previous.accumulated_nav is not None
                and nav.accumulated_nav is not None
                and previous.accumulated_nav != nav.accumulated_nav
            ):
                raise ValueError("OFFICIAL_NAV_PROVIDER_CONFLICT")
        if current is None or source_code in (DBFUND_SOURCE_CODE, eid_source):
            selected[nav.nav_date] = (nav, source_code)
    return [selected[day] for day in sorted(selected)]


@observe_market_read
def read_market(fund_code: str, start: date, end: date, settlement: bool = False) -> SimulationMarket | None:
    """查询来源原值及版本，不把旧缓存、演示行情或全市场同步状态作为结算凭证。"""
    with market_stage("fund_detail"):
        fund = get_fund(fund_code)
    if fund is None:
        return None
    with Session(get_engine()) as session:
        # 提前借出本来首条查询就要使用的连接，把池等待/建连与查询耗时分开。
        observe_market_connection(session, "market_connection")
        with market_stage("source_registry"):
            source = session.scalar(
                select(SourceRegistry.source_id).where(
                    SourceRegistry.source_code == TUSHARE_SOURCE_CODE,
                )
            )
            source_codes = {TUSHARE_SOURCE_CODE}
            if fund_code in OFFICIAL_NAV_CODES:
                # 目录详情可选中管理人原值。读取时复核授权，仍由下方合并逻辑拦截同日冲突。
                _official_grant(session)
                source_codes.add(DBFUND_SOURCE_CODE)
            sources = dict(
                session.execute(
                    select(SourceRegistry.source_code, SourceRegistry.source_id).where(
                        SourceRegistry.source_code.in_(source_codes)
                    )
                ).all()
            )
            eid = _eid_source(session) if fund_code == "008888" else None
            if eid is not None:
                sources[eid.source_code] = eid.source_id
        with market_stage("nav_history"):
            candidates = session.execute(
                select(NavDaily, SourceRegistry.source_code)
                .join(SourceRegistry, NavDaily.source_id == SourceRegistry.source_id)
                .where(
                    NavDaily.fund_code == fund_code,
                    NavDaily.source_id.in_(tuple(sources.values())),
                    NavDaily.nav_date >= start,
                    NavDaily.nav_date <= end,
                    NavDaily.unit_nav > 0,
                )
                .order_by(NavDaily.nav_date)
            ).all()
            at = datetime.now(SHANGHAI)
            navs = merge_nav_sources((row, src) for row, src in candidates
                                     if eid is None or src != eid.source_code or _eid_visible(row, eid, at))
        with market_stage("dividends"):
            dividends = session.scalars(
                select(FundDividend)
                .where(
                    FundDividend.fund_code == fund_code,
                    FundDividend.source_id == source,
                )
                .order_by(FundDividend.ex_date, FundDividend.source_event_key)
                .limit(1001)
            ).all()
        with market_stage("refresh_state"):
            state = (
                session.execute(
                    text(
                        "SELECT status, dividends_verified_at, message "
                        "FROM simulation_market_refresh WHERE fund_code=:code"
                    ),
                    {"code": fund_code},
                )
                .mappings()
                .first()
            )
        if len(dividends) > 1000:
            raise ValueError("分红记录超过核验上限，需要分页核验后才能结算。")
        coverage = None
        official_interval = None
        if settlement and fund_code == "008888":
            from app.services import simulation_dividend_eid

            if eid is not None:
                official_interval = simulation_dividend_eid.for_market(session, fund_code, navs, dividends, state)
                if official_interval:
                    coverage, navs = official_interval
        elif settlement:
            from app.services.simulation_dividend_coverage import for_market

            coverage = for_market(session, fund_code, navs, dividends, state)
        reason = unsupported_reason(fund, eid_source=eid)
        return SimulationMarket(
            fund_code=fund_code,
            fund_name=fund.fund_name,
            supported=reason is None,
            reason=reason,
            source="+".join(sorted({source_code for _, source_code in navs})) or TUSHARE_SOURCE_CODE,
            navs=tuple(
                SimulationNav(
                    nav_date=n.nav_date,
                    unit_nav=n.unit_nav,
                    accumulated_nav=n.accumulated_nav,
                    announced_on=n.ann_date,
                    revision=n.content_hash,
                    source_code=src if official_interval else None,
                    received_at=n.source_published_at if official_interval and src == eid.source_code else None,
                )
                for n, src in navs
            ),
            dividends=tuple(
                SimulationDividend(
                    event_key=d.source_event_key,
                    record_date=d.record_date,
                    ex_date=d.ex_date,
                    pay_date=d.pay_date,
                    cash_per_unit=d.cash_dividend,
                    implemented=d.process_status == "实施",
                    revision=d.content_hash,
                )
                for d in dividends
            ),
            dividends_verified_at=state["dividends_verified_at"] if state else None,
            refresh_status="INTERVAL_VERIFIED" if coverage else state["status"] if state else "NOT_SYNCED",
            refresh_message=coverage["basis"] if coverage else state["message"] if state else "等待后台核验分红资料。",
            dividend_coverage=coverage,
        )


def validate_registered_codes(codes: list[str]) -> tuple[str, ...]:
    codes = tuple(sorted(set(codes)))
    if not codes or len(codes) > 50 or any(not re.fullmatch(r"[0-9]{6}", code) for code in codes):
        raise ValueError("基金代码格式或数量不合法。")
    with Session(get_engine()) as session:
        registered = set(
            session.scalars(
                select(FundShareClass.fund_code).where(
                    FundShareClass.fund_code.in_(codes),
                    FundShareClass.source_code == TUSHARE_SOURCE_CODE,
                )
            )
        )
    if registered != set(codes):
        raise ValueError("刷新范围仅限已登记的基金，不自动扩展目录。")
    return codes


def refresh_market(codes: tuple[str, ...]) -> None:
    """按基金跨进程加锁、限频，复用已授权净值/分红适配器，不读取任何个人数据。"""
    for code in codes:
        with get_engine().connect() as lock_connection:
            # 固定命名空间 + 基金代码，连接关闭自动释放；数据库状态同时提供跨重启水位。
            locked = lock_connection.execute(
                text("SELECT pg_try_advisory_lock(721104, :code)"), {"code": int(code)}
            ).scalar()
            if not locked:
                continue
            try:
                _refresh_one(code)
            finally:
                lock_connection.execute(text("SELECT pg_advisory_unlock(721104, :code)"), {"code": int(code)})


def _refresh_one(code: str) -> None:
    paid_disabled = not (tushare_access.is_free("fund_nav") and tushare_access.is_free("fund_div"))
    if paid_disabled and code not in OFFICIAL_NAV_CODES:
        # 未发出请求时保留原核验状态及分红时间，不用一次空转覆盖读回依据。
        return
    now = datetime.now(SHANGHAI)
    with Session(get_engine()) as session, session.begin():
        previous = session.execute(
            text("SELECT attempted_at FROM simulation_market_refresh WHERE fund_code=:code"), {"code": code}
        ).scalar()
        if previous and now - previous < timedelta(minutes=30):
            return
        ts_code = session.scalar(select(FundShareClass.source_fund_code).where(FundShareClass.fund_code == code))
        # 目录登记的 .OF / .SH / .SZ 等来源代码均交给既有适配器处理，
        # 避免场内基金放开下单后，因刷新被跳过而一直无法完成分红核验。
        if not ts_code:
            return
        source_codes = {TUSHARE_SOURCE_CODE}
        if code in OFFICIAL_NAV_CODES:
            source_codes.add(DBFUND_SOURCE_CODE)
        last = session.scalar(
            select(NavDaily.nav_date)
            .join(SourceRegistry)
            .where(
                NavDaily.fund_code == code,
                SourceRegistry.source_code.in_(source_codes),
            )
            .order_by(NavDaily.nav_date.desc())
            .limit(1)
        )
        session.execute(
            text("""
            INSERT INTO simulation_market_refresh (fund_code,status,attempted_at,message)
            VALUES (:code,'RUNNING',:now,'正在核验净值和分红。')
            ON CONFLICT (fund_code) DO UPDATE SET status='RUNNING',attempted_at=:now,message=EXCLUDED.message
        """),
            {"code": code, "now": now},
        )
    service = None
    try:
        # 留出重叠窗口以发现近七天来源修正；缺失基线仅回填一年，仍由提交端校验支持范围。
        start = (last - timedelta(days=7)) if last else now.date() - timedelta(days=365)
        if code in OFFICIAL_NAV_CODES:
            try:
                official = sync_official_nav(code, start, now.date())
            except Exception:
                if paid_disabled:
                    raise
                logger.exception("simulation_market.refresh_market >>> official NAV failed, fund_code=%s", code)
            if paid_disabled:
                # 原汇总状态只支持整组成功或失败。净值独立入库，不冒充已核分红。
                message = ("德邦官网净值已同步" if official and official["fetched_count"] else "德邦官网净值待披露")
                with Session(get_engine()) as session, session.begin():
                    session.execute(text(
                        "UPDATE simulation_market_refresh SET status='FAILED',message=:message WHERE fund_code=:code"
                    ), {"code": code, "message": message + "，付费分红接口已停用，分红待核。"})
                return
        service = TushareFundSyncService()
        nav = service.sync_market_nav_history((ts_code,), start_date=start, end_date=now.date())
        dividend = service.sync_market_dividends((ts_code,))
        # 供应端逐基金失败也可能正常返回。分红时间仅由实际写入事件的同一事务推进。
        if nav.status != "SUCCEEDED" or dividend.status != "SUCCEEDED" or not dividend.fetched_count:
            raise ValueError("SIMULATION_MARKET_INCOMPLETE")
    except Exception:
        logger.exception("simulation_market.refresh_market >>> refresh failed, fund_code=%s", code)
        with Session(get_engine()) as session, session.begin():
            session.execute(
                text("""
                UPDATE simulation_market_refresh SET status='FAILED',message='行情更新失败，等待重试；保留已有数据。'
                WHERE fund_code=:code
            """),
                {"code": code},
            )
    finally:
        if service is not None:
            service.close()
