"""Tushare 公募基金目录与日净值同步编排服务。"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, timedelta
from typing import Protocol
from uuid import UUID
from zoneinfo import ZoneInfo

from sqlalchemy import Engine, func, select, text
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.core.logging import get_logger
from app.db.session import get_engine
from app.integrations.tushare import (
    _FUND_BASIC_DETAIL_FIELDS,
    _FUND_DIVIDEND_FIELDS,
    _FUND_MANAGER_FIELDS,
    _FUND_NAV_FIELDS,
    TushareFundBasic,
    TushareFundClient,
    TushareFundCompany,
    TushareFundDividend,
    TushareFundManager,
    TushareFundNav,
    TushareFundShare,
    TushareIntegrationError,
    require_free_sync,
)
from app.repositories.fund_sync import (
    TUSHARE_SOURCE_CODE,
    FundCatalogUpsert,
    FundDividendUpsert,
    FundManagerAssignmentUpsert,
    FundProfileUpsert,
    FundShareSnapshotUpsert,
    MarketSyncTarget,
    NavDailyUpsert,
    WriteStats,
    assign_source_fund_codes,
    complete_sync_run,
    create_sync_run,
    ensure_tushare_source,
    fail_sync_run,
    get_latest_nav_dates,
    list_active_market_sync_targets,
    upsert_fund_catalog_batch,
    upsert_fund_dividends_batch,
    upsert_fund_manager_assignments_batch,
    upsert_fund_profiles_batch,
    upsert_fund_share_snapshots_batch,
    upsert_nav_daily_batch,
)
from app.repositories.market_reference_sync import require_tushare_source_capabilities

logger = get_logger(__name__)

_MARKET_NAV_INCREMENTAL_LOCK_KEY = 7_089_123_006
_MARKET_DETAIL_HISTORY_START_DATE = date(1990, 1, 1)
_CATALOG_APIS = ("fund_company", "fund_basic")
# 回执和实发请求共用字段定义，避免两处单独维护导致原件身份与实际字段不符。
MARKET_PAGE_FIELDS = {
    "fund_nav": _FUND_NAV_FIELDS, "fund_div": _FUND_DIVIDEND_FIELDS,
    "fund_manager": _FUND_MANAGER_FIELDS, "fund_basic": _FUND_BASIC_DETAIL_FIELDS,
}
_SYNC_APIS = {
    "CATALOG": _CATALOG_APIS,
    "MARKET_CATALOG": _CATALOG_APIS,
    "NAV_DAILY": ("fund_nav",),
    "MARKET_NAV_HISTORY": ("fund_nav",),
    "MARKET_NAV_INCREMENTAL": ("fund_nav",),
    "MARKET_DETAIL": (*_CATALOG_APIS, "fund_nav", "fund_manager", "fund_share", "fund_div"),
    "MARKET_DETAIL_PROFILE": _CATALOG_APIS,
    "MARKET_DETAIL_NAV": ("fund_nav",),
    "MARKET_DETAIL_MANAGER": ("fund_manager",),
    "MARKET_DETAIL_SHARE": ("fund_share",),
    "MARKET_DETAIL_DIVIDEND": ("fund_div",),
}


class TushareFundProvider(Protocol):
    """同步服务依赖的最小外部数据源契约，便于以假实现覆盖自动化测试。"""

    def list_fund_companies(self) -> tuple[TushareFundCompany, ...]:
        """返回基金公司名称映射数据。"""

    def list_fund_basics(self) -> tuple[TushareFundBasic, ...]:
        """返回全市场基金目录分片合并后的数据。"""

    def list_fund_basics_by_ts_codes(self, ts_codes: tuple[str, ...]) -> tuple[TushareFundBasic, ...]:
        """返回指定完整 Tushare 代码的基金目录。"""

    def resolve_fund_basics_by_fund_codes(self, fund_codes: tuple[str, ...]) -> tuple[TushareFundBasic, ...]:
        """返回指定六位展示代码经来源验证后的唯一完整 Tushare 目录。"""

    def list_nav_daily(self, nav_date: date) -> tuple[TushareFundNav, ...]:
        """返回指定净值日期的批量净值。"""

    def list_nav_history(
        self, ts_code: str, *, start_date: date | None = None, end_date: date | None = None
    ) -> tuple[TushareFundNav, ...]:
        """返回指定基金份额的历史净值。"""

    def list_fund_detail_basics_by_ts_codes(self, ts_codes: tuple[str, ...]) -> tuple[TushareFundBasic, ...]:
        """返回指定完整 Tushare 代码的完整基础资料。"""

    def list_fund_managers(self, ts_code: str) -> tuple[TushareFundManager, ...]:
        """返回指定基金份额的经理任职历史。"""

    def list_fund_share_history(
        self, ts_code: str, *, start_date: date, end_date: date
    ) -> tuple[TushareFundShare, ...]:
        """返回指定日期窗口内的基金份额规模历史。"""

    def list_fund_dividends(self, ts_code: str) -> tuple[TushareFundDividend, ...]:
        """返回指定基金份额的结构化分红事件。"""


@dataclass(frozen=True)
class SyncOutcome:
    """单次同步的脱敏结果摘要，可安全写入 Celery 返回值或命令行。"""

    sync_run_id: UUID
    sync_type: str
    requested_nav_date: date | None
    fetched_count: int
    created_count: int
    updated_count: int
    skipped_count: int
    # 聚合状态只在全部基金所需净值齐全时成功；issues保存脱敏的逐基金未完成原因。
    status: str = "SUCCEEDED"
    issues: tuple[str, ...] = ()

    def to_payload(self) -> dict[str, object]:
        """转换为 JSON 可序列化的任务结果，不携带外部原始数据。"""
        return {
            "sync_run_id": str(self.sync_run_id),
            "sync_type": self.sync_type,
            "requested_nav_date": self.requested_nav_date.isoformat() if self.requested_nav_date else None,
            "fetched_count": self.fetched_count,
            "created_count": self.created_count,
            "updated_count": self.updated_count,
            "skipped_count": self.skipped_count,
            "status": self.status,
            "issues": list(self.issues),
        }


class MarketNavIncrementalPreconditionError(ValueError):
    """基金市场范围未完成同源基线或来源代码映射时拒绝启动日常增量同步。"""


class MarketNavIncrementalInProgressError(RuntimeError):
    """同一环境已有基金市场增量同步运行时拒绝重复启动。"""


MarketNavProgressReporter = Callable[[int, int, str | None, str], None]
MarketDetailProgressReporter = MarketNavProgressReporter


@dataclass(frozen=True)
class MarketDetailSyncResult:
    """完整资料同步的父任务与五个可追溯阶段结果。"""

    overall_outcome: SyncOutcome
    outcomes: tuple[SyncOutcome, ...]


@dataclass(frozen=True)
class MarketNavIncrementalWindow:
    """一只基金市场份额本轮需从本地水位后补齐的净值日期窗口。"""

    ts_code: str
    fund_code: str
    start_date: date
    end_date: date


class TushareFundSyncService:
    """将已授权 Tushare 基金数据批量规范化并幂等落库。

    目录同步从不删除历史行；净值同步必须指定交易日，按日期一次请求并
    只写入目录中存在的基金份额。读取接口不调用本服务。
    """

    def __init__(
        self,
        *,
        provider: TushareFundProvider | None = None,
        engine: Engine | None = None,
        batch_size: int | None = None,
    ) -> None:
        settings = get_settings()
        self._engine = engine or get_engine()
        self._batch_size = batch_size or settings.tushare_sync_batch_size
        if self._batch_size < 1:
            raise ValueError("batch_size must be positive.")
        self._owns_provider = provider is None
        self._provider = provider or TushareFundClient(
            token=settings.tushare_token.get_secret_value(),
            api_url=settings.tushare_api_url,
            connect_timeout_seconds=settings.tushare_connect_timeout_seconds,
            read_timeout_seconds=settings.tushare_read_timeout_seconds,
            max_retries=settings.tushare_max_retries,
            catalog_max_rows_per_query=settings.tushare_catalog_max_rows_per_query,
            nav_max_rows_per_query=settings.tushare_market_nav_max_rows_per_query,
        )

    @staticmethod
    def _held_targets(targets, fund_codes):
        """显式空持仓绝不回退市场；缺少份额映射时明确失败。"""
        if fund_codes is None:
            return targets
        from app.services.fund_market_preparation import validate_codes

        codes = set(validate_codes(fund_codes))
        if codes - {target.fund_code for target in targets}:
            raise ValueError("HELD_FUND_SOURCE_MAPPING_MISSING")
        return [target for target in targets if target.fund_code in codes]

    def close(self) -> None:
        """关闭本服务创建的外部 HTTP 客户端。"""
        if self._owns_provider and isinstance(self._provider, TushareFundClient):
            self._provider.close()

    def read_market_page(self, api, params, *, rate, before_request):
        """按原客户端的预算、重试和超时取一页。入库前由调用方合并核对所有原始响应。"""
        fields = MARKET_PAGE_FIELDS[api]
        provider = self._provider
        if not isinstance(provider, TushareFundClient) or not 1 <= rate <= 200:
            raise ValueError("INVALID_MARKET_PAGE_CLIENT")
        responses = []

        def capture(response):
            raw = response.read()
            received_at = datetime.now(UTC)
            if len(raw) > 2_000_000 or provider._token.encode() in raw:
                raise RuntimeError("MARKET_RAW_NOT_SAFE_TO_ARCHIVE")
            responses.append((raw, response.status_code, received_at))

        def guard(request):
            before_request()

        hooks = provider._client.event_hooks
        rate_before = provider._request_rate_limit
        provider._request_rate_limit = min(rate_before, rate)
        hooks["request"].append(guard)
        hooks["response"].append(capture)
        try:
            try:
                provider._query(api, params=params, fields=fields)
            except TushareIntegrationError:
                # 仍保存供应商拒绝、限流及结构异常的原始回执，不能伪装成成功空表。
                if not responses:
                    raise
            return responses[-1]
        finally:
            hooks["request"].remove(guard)
            hooks["response"].remove(capture)
            provider._request_rate_limit = rate_before

    def sync_catalog(self) -> SyncOutcome:
        """同步基金公司映射和基金目录，异常时记录失败运行并向调用方抛出。

        Returns:
            成功运行的新增、更新、跳过数量。

        Raises:
            TushareIntegrationError: 外部接口、字段或数据完整性校验失败。
        """
        source_id, sync_run_id = self._start_run(sync_type="CATALOG", requested_nav_date=None)
        try:
            companies = self._provider.list_fund_companies()
            basics = self._provider.list_fund_basics()
            records, invalid_count = _normalize_catalog_records(companies, basics)
            write_stats = WriteStats(skipped_count=invalid_count)
            for batch in _chunked(records, self._batch_size):
                with Session(self._engine) as session, session.begin():
                    write_stats = write_stats.combine(upsert_fund_catalog_batch(session, batch))
            outcome = SyncOutcome(
                sync_run_id=sync_run_id,
                sync_type="CATALOG",
                requested_nav_date=None,
                fetched_count=len(basics),
                created_count=write_stats.created_count,
                updated_count=write_stats.updated_count,
                skipped_count=write_stats.skipped_count,
            )
            self._complete_run(source_id, outcome, write_stats)
            logger.info(
                "tushare_fund_sync.sync_catalog >>> completed run_id=%s fetched=%s created=%s updated=%s skipped=%s",
                sync_run_id,
                outcome.fetched_count,
                outcome.created_count,
                outcome.updated_count,
                outcome.skipped_count,
            )
            return outcome
        except Exception as error:
            self._record_failure(source_id, sync_run_id, error)
            logger.exception("tushare_fund_sync.sync_catalog >>> failed run_id=%s", sync_run_id)
            raise

    def sync_nav_daily(self, nav_date: date) -> SyncOutcome:
        """同步指定日期的批量净值，不对每只基金发起单独远程请求。

        Args:
            nav_date: 需要同步的基金净值日期。

        Returns:
            成功运行的新增、更新、跳过数量。

        Raises:
            TushareIntegrationError: 外部接口、字段或数据完整性校验失败。
        """
        source_id, sync_run_id = self._start_run(sync_type="NAV_DAILY", requested_nav_date=nav_date)
        try:
            navs = self._provider.list_nav_daily(nav_date)
            records, invalid_count = _normalize_nav_records(navs, nav_date)
            if not records:
                raise TushareIntegrationError(
                    "fund_nav", f"no valid NAV records returned for nav_date={nav_date.isoformat()}"
                )
            write_stats = WriteStats(skipped_count=invalid_count)
            for batch in _chunked(records, self._batch_size):
                with Session(self._engine) as session, session.begin():
                    write_stats = write_stats.combine(
                        upsert_nav_daily_batch(session, source_id=source_id, records=batch)
                    )
            outcome = SyncOutcome(
                sync_run_id=sync_run_id,
                sync_type="NAV_DAILY",
                requested_nav_date=nav_date,
                fetched_count=len(navs),
                created_count=write_stats.created_count,
                updated_count=write_stats.updated_count,
                skipped_count=write_stats.skipped_count,
            )
            self._complete_run(source_id, outcome, write_stats)
            logger.info(
                "tushare_fund_sync.sync_nav_daily >>> completed run_id=%s nav_date=%s "
                "fetched=%s created=%s updated=%s skipped=%s",
                sync_run_id,
                nav_date.isoformat(),
                outcome.fetched_count,
                outcome.created_count,
                outcome.updated_count,
                outcome.skipped_count,
            )
            return outcome
        except Exception as error:
            self._record_failure(source_id, sync_run_id, error)
            logger.exception(
                "tushare_fund_sync.sync_nav_daily >>> failed run_id=%s nav_date=%s",
                sync_run_id,
                nav_date.isoformat(),
            )
            raise

    def sync_market_catalog(self, ts_codes: tuple[str, ...]) -> SyncOutcome:
        """将指定的来源基金目录纳入基金市场。

        Args:
            ts_codes: 带交易标识的完整 Tushare 基金代码，必须全部唯一且可查询。

        Raises:
            TushareIntegrationError: 任一指定基金缺失、错配或目录字段无效时抛出。
        """
        source_id, sync_run_id = self._start_run(sync_type="MARKET_CATALOG", requested_nav_date=None)
        try:
            companies = self._provider.list_fund_companies()
            basics = self._provider.list_fund_basics_by_ts_codes(ts_codes)
            _ensure_market_catalog_complete(ts_codes, basics)
            records, invalid_count = _normalize_catalog_records(companies, basics)
            if invalid_count or len(records) != len(ts_codes):
                raise TushareIntegrationError("fund_basic", "market catalog contains invalid records")
            write_stats = WriteStats()
            for batch in _chunked(records, self._batch_size):
                with Session(self._engine) as session, session.begin():
                    write_stats = write_stats.combine(upsert_fund_catalog_batch(session, batch))
            outcome = SyncOutcome(
                sync_run_id=sync_run_id,
                sync_type="MARKET_CATALOG",
                requested_nav_date=None,
                fetched_count=len(basics),
                created_count=write_stats.created_count,
                updated_count=write_stats.updated_count,
                skipped_count=write_stats.skipped_count,
            )
            self._complete_run(source_id, outcome, write_stats)
            logger.info(
                "tushare_fund_sync.sync_market_catalog >>> completed run_id=%s fund_count=%s created=%s updated=%s",
                sync_run_id,
                len(ts_codes),
                outcome.created_count,
                outcome.updated_count,
            )
            return outcome
        except Exception as error:
            self._record_failure(source_id, sync_run_id, error)
            logger.exception("tushare_fund_sync.sync_market_catalog >>> failed run_id=%s", sync_run_id)
            raise

    def sync_market_nav_history(
        self, ts_codes: tuple[str, ...], *, start_date: date | None = None, end_date: date | None = None
    ) -> SyncOutcome:
        """回填已纳入基金市场份额的完整历史净值；响应校验通过后才开始写库。"""
        return self._sync_market_nav_history(
            ts_codes,
            start_date=start_date,
            end_date=end_date,
            sync_type="MARKET_NAV_HISTORY",
        )

    def _sync_market_nav_history(
        self,
        ts_codes: tuple[str, ...],
        *,
        start_date: date | None,
        end_date: date | None,
        sync_type: str,
    ) -> SyncOutcome:
        """按指定运行类型同步全市场历史净值，供详情基线与既有历史回填共用。"""
        if start_date and end_date and start_date > end_date:
            raise ValueError("start_date must not be after end_date.")

        def normalize(values, code):
            records, invalid = _normalize_market_nav_history_records(
                values,
                ts_codes=(code,),
                start_date=start_date,
                end_date=end_date,
            )
            _ensure_market_nav_history_complete((code,), records)
            return records, invalid

        return self._sync_detail_funds(
            ts_codes,
            sync_type=sync_type,
            fetch=lambda code: self._provider.list_nav_history(code, start_date=start_date, end_date=end_date),
            normalize=normalize,
            write=upsert_nav_daily_batch,
        )

    def sync_market_details(
        self,
        *,
        history_start_date: date = _MARKET_DETAIL_HISTORY_START_DATE,
        history_end_date: date | None = None,
        progress_reporter: MarketDetailProgressReporter | None = None,
        fund_codes: tuple[str, ...] | None = None,
    ) -> MarketDetailSyncResult:
        """手工补齐当前基金市场的完整详情基线并回传真实阶段进度。

        同步范围只读取 `ACTIVE + TUSHARE_PRO_FUND` 的市场份额，不读取任何
        用户关注关系。五类来源接口独立形成运行记录，父运行记录只会在五类资料
        全部成功后标记成功，避免将部分完成误报为完整详情已同步。
        """
        target_end_date = history_end_date or date.today()
        if history_start_date > target_end_date:
            raise ValueError("history_start_date must not be after history_end_date.")
        with _market_nav_incremental_lock(self._engine):
            source_id, parent_run_id = self._start_run(sync_type="MARKET_DETAIL", requested_nav_date=target_end_date)
            try:
                _report_market_nav_progress(progress_reporter, 0, 0, None, "正在读取基金市场同步范围")
                with Session(self._engine) as session:
                    targets = list_active_market_sync_targets(session)
                targets = self._held_targets(targets, fund_codes)
                ts_codes, mapping_issues = self._resolve_detail_source_codes(targets)
                total_steps = 3 + 3 * len(ts_codes)
                _report_market_nav_progress(progress_reporter, 0, total_steps, None, "正在读取基金基础资料")

                profile_outcome = self._detail_stage(
                    "MARKET_DETAIL_PROFILE", lambda: self._sync_market_detail_profiles(ts_codes)
                )

                _report_market_nav_progress(progress_reporter, 1, total_steps, None, "基金基础资料检查结束")

                nav_outcome = self._detail_stage(
                    "MARKET_DETAIL_NAV",
                    lambda: self._sync_market_nav_history(
                        ts_codes,
                        start_date=history_start_date,
                        end_date=target_end_date,
                        sync_type="MARKET_DETAIL_NAV",
                    ),
                )

                _report_market_nav_progress(progress_reporter, 2, total_steps, None, "扩展净值资料检查结束")

                manager_outcome = self._detail_stage(
                    "MARKET_DETAIL_MANAGER",
                    lambda: self._sync_market_detail_managers(
                        ts_codes,
                        progress_reporter=lambda completed, ts_code: _report_market_nav_progress(
                            progress_reporter,
                            2 + completed,
                            total_steps,
                            ts_code,
                            f"已读取 {ts_code} 的基金经理资料",
                        ),
                    ),
                )

                share_outcome = self._detail_stage(
                    "MARKET_DETAIL_SHARE",
                    lambda: self._sync_market_detail_shares(
                        ts_codes,
                        start_date=history_start_date,
                        end_date=target_end_date,
                        progress_reporter=lambda completed, ts_code: _report_market_nav_progress(
                            progress_reporter,
                            2 + len(ts_codes) + completed,
                            total_steps,
                            ts_code,
                            f"已读取 {ts_code} 的基金份额规模",
                        ),
                    ),
                )

                dividend_outcome = self._detail_stage(
                    "MARKET_DETAIL_DIVIDEND",
                    lambda: self._sync_market_detail_dividends(
                        ts_codes,
                        progress_reporter=lambda completed, ts_code: _report_market_nav_progress(
                            progress_reporter,
                            2 + 2 * len(ts_codes) + completed,
                            total_steps,
                            ts_code,
                            f"已读取 {ts_code} 的分红记录",
                        ),
                    ),
                )
                outcomes = (
                    profile_outcome,
                    nav_outcome,
                    manager_outcome,
                    share_outcome,
                    dividend_outcome,
                )
                write_stats = WriteStats(
                    created_count=sum(outcome.created_count for outcome in outcomes),
                    updated_count=sum(outcome.updated_count for outcome in outcomes),
                    skipped_count=sum(outcome.skipped_count for outcome in outcomes),
                )
                overall_outcome = SyncOutcome(
                    sync_run_id=parent_run_id,
                    sync_type="MARKET_DETAIL",
                    requested_nav_date=target_end_date,
                    fetched_count=sum(outcome.fetched_count for outcome in outcomes),
                    created_count=write_stats.created_count,
                    updated_count=write_stats.updated_count,
                    skipped_count=write_stats.skipped_count,
                    status="SUCCEEDED"
                    if not mapping_issues and all(o.status == "SUCCEEDED" for o in outcomes)
                    else "PARTIAL_SUCCESS"
                    if ts_codes and any(o.status != "FAILED" for o in outcomes)
                    else "FAILED",
                    issues=tuple(mapping_issues) + tuple(issue for o in outcomes for issue in o.issues),
                )
                self._complete_run(source_id, overall_outcome, write_stats)
                _report_market_nav_progress(progress_reporter, total_steps, total_steps, None, "基金资料检查结束")
                return MarketDetailSyncResult(overall_outcome=overall_outcome, outcomes=outcomes)
            except Exception as error:
                self._record_failure(source_id, parent_run_id, error)
                logger.exception("tushare_fund_sync.sync_market_details >>> failed run_id=%s", parent_run_id)
                raise

    def _resolve_detail_source_codes(self, targets):
        """基础资料不依赖净值；已有准确代码直接使用，缺映射仅隔离对应基金。"""
        if not targets or len({t.fund_code for t in targets}) != len(targets):
            raise MarketNavIncrementalPreconditionError("market scope is empty or duplicated")
        resolved = {t.fund_code: t.source_fund_code for t in targets if t.source_fund_code}
        if len(set(resolved.values())) != len(resolved):
            raise MarketNavIncrementalPreconditionError("fund market source code mapping is not unique")
        missing = {t.fund_code for t in targets if not t.source_fund_code}
        issues = []
        if missing:
            try:
                basics = self._provider.resolve_fund_basics_by_fund_codes(tuple(sorted(missing)))
                candidates = {}
                for basic in basics:
                    code = _require_normalized_fund_code(basic.ts_code)
                    if code not in missing or (code in candidates and candidates[code] != basic.ts_code):
                        raise TushareIntegrationError(
                            "fund_basic", "source code mapping is conflicting or outside scope"
                        )
                    candidates[code] = basic.ts_code
            except Exception:
                logger.exception("tushare_fund_sync._resolve_detail_source_codes >>> missing_count=%s", len(missing))
                candidates = {}
            for code in sorted(missing):
                try:
                    if code not in candidates:
                        raise MarketNavIncrementalPreconditionError("source identity unresolved")
                    with Session(self._engine) as session, session.begin():
                        assign_source_fund_codes(session, {code: candidates[code]})
                    resolved[code] = candidates[code]
                except Exception:
                    issues.append(f"{code}/来源身份：资料范围尚未核实")
                    logger.exception("tushare_fund_sync._resolve_detail_source_codes >>> fund=%s", code)
        return tuple(resolved[t.fund_code] for t in targets if t.fund_code in resolved), tuple(issues)

    def _sync_detail_funds(self, ts_codes, *, sync_type, fetch, normalize, write, progress_reporter=None):
        """逐基金获取、校验并原子提交；提交后才统计，失败基金保留旧版，重试按内容哈希复用。"""
        source_id, run_id = self._start_run(sync_type=sync_type, requested_nav_date=None)
        stats, fetched, completed, issues = WriteStats(), 0, 0, []
        for index, code in enumerate(ts_codes, 1):
            try:
                values = fetch(code)
                fetched += len(values)
                records, invalid = normalize(values, code)
                if invalid:
                    raise TushareIntegrationError(sync_type, "fund records contain invalid values")
                if sync_type == "MARKET_DETAIL_DIVIDEND" and not records:
                    # 事件接口没有返回记录，不能据此声称覆盖了整个持有期。
                    issues.append(f"{code}/fund_div：空表，分红范围待核。")
                    _report_market_detail_fund_progress(progress_reporter, index, code)
                    continue
                fund_stats = WriteStats()
                # 一个基金所有分块属于同一事务；中途写入失败不得留下半份资料。
                with Session(self._engine) as session, session.begin():
                    for batch in _chunked(tuple(records), self._batch_size):
                        fund_stats = fund_stats.combine(write(session, source_id=source_id, records=batch))
                    if sync_type == "MARKET_DETAIL_DIVIDEND":
                        # 有可核对的事件才推进核验时刻，与分红写入同事务。
                        # 模拟结算随后读取此证据，无需定时重复抓取；失败或回滚不推进水位。
                        session.execute(text("""
                            INSERT INTO simulation_market_refresh
                                (fund_code,status,attempted_at,dividends_verified_at,message)
                            SELECT fund_code,'SUCCEEDED',clock_timestamp(),clock_timestamp(),NULL
                            FROM fund_share_class WHERE source_fund_code=:code
                            ON CONFLICT(fund_code) DO UPDATE SET status='SUCCEEDED',
                                attempted_at=EXCLUDED.attempted_at,
                                dividends_verified_at=EXCLUDED.dividends_verified_at,message=NULL
                        """), {"code": code})
                stats = stats.combine(fund_stats)
                completed += 1
            except Exception as error:
                issues.append(f"{code}/{sync_type}：资料未完成（{type(error).__name__}）")
                logger.exception(
                    "tushare_fund_sync._sync_detail_funds >>> run_id=%s fund=%s stage=%s",
                    run_id,
                    code,
                    sync_type,
                )
            _report_market_detail_fund_progress(progress_reporter, index, code)
        outcome = SyncOutcome(
            run_id,
            sync_type,
            None,
            fetched,
            stats.created_count,
            stats.updated_count,
            stats.skipped_count,
            status="SUCCEEDED" if not issues else "PARTIAL_SUCCESS" if completed else "FAILED",
            issues=tuple(issues),
        )
        try:
            self._complete_run(source_id, outcome, stats)
        except Exception as exc:
            self._record_failure(source_id, run_id, exc)
            raise
        return outcome

    def _sync_market_detail_profiles(self, ts_codes: tuple[str, ...]) -> SyncOutcome:
        # 公司目录是名称规范化的公共前置；目录失败仅影响资料阶段，不影响经理/净值等步骤。
        companies = self._provider.list_fund_companies()

        def normalize(values, code):
            _ensure_market_catalog_complete((code,), values)
            records, invalid = _normalize_market_profile_records(companies, values)
            return records, invalid + int(len(records) != 1)

        return self._sync_detail_funds(
            ts_codes,
            sync_type="MARKET_DETAIL_PROFILE",
            fetch=lambda code: self._provider.list_fund_detail_basics_by_ts_codes((code,)),
            normalize=normalize,
            write=upsert_fund_profiles_batch,
        )

    def _sync_market_detail_managers(self, ts_codes, *, progress_reporter=None) -> SyncOutcome:
        return self._sync_detail_funds(
            ts_codes,
            sync_type="MARKET_DETAIL_MANAGER",
            fetch=self._provider.list_fund_managers,
            normalize=lambda values, code: _normalize_market_manager_records(values, ts_codes=(code,)),
            write=upsert_fund_manager_assignments_batch,
            progress_reporter=progress_reporter,
        )

    def _sync_market_detail_shares(self, ts_codes, *, start_date, end_date, progress_reporter=None) -> SyncOutcome:
        return self._sync_detail_funds(
            ts_codes,
            sync_type="MARKET_DETAIL_SHARE",
            fetch=lambda code: self._provider.list_fund_share_history(code, start_date=start_date, end_date=end_date),
            normalize=lambda values, code: _normalize_market_share_records(
                values,
                ts_codes=(code,),
                start_date=start_date,
                end_date=end_date,
            ),
            write=upsert_fund_share_snapshots_batch,
            progress_reporter=progress_reporter,
        )

    def sync_market_dividends(self, ts_codes: tuple[str, ...]) -> SyncOutcome:
        """刷新已登记范围的公共分红，逐基金隔离。"""
        return self._sync_market_detail_dividends(ts_codes)

    def _sync_market_detail_dividends(self, ts_codes, *, progress_reporter=None) -> SyncOutcome:
        return self._sync_detail_funds(
            ts_codes,
            sync_type="MARKET_DETAIL_DIVIDEND",
            fetch=self._provider.list_fund_dividends,
            normalize=lambda values, code: _normalize_market_dividend_records(values, ts_codes=(code,)),
            write=upsert_fund_dividends_batch,
            progress_reporter=progress_reporter,
        )

    def _detail_stage(self, sync_type, action):
        """阶段级前置/来源失败仍记录终态，后续不依赖该阶段的资料继续处理。"""
        try:
            return action()
        except Exception as error:
            logger.exception("tushare_fund_sync._detail_stage >>> stage=%s", sync_type)
            source_id, run_id = self._start_run(sync_type=sync_type, requested_nav_date=None)
            self._record_failure(source_id, run_id, error)
            return SyncOutcome(
                run_id,
                sync_type,
                None,
                0,
                0,
                0,
                0,
                "FAILED",
                (f"{sync_type}：该项资料暂未完成（{type(error).__name__}）",),
            )

    def sync_market_nav_incremental(
        self,
        *,
        as_of_date: date | None = None,
        progress_reporter: MarketNavProgressReporter | None = None,
        automatic: bool = False,
        fund_codes: tuple[str, ...] | None = None,
    ) -> SyncOutcome:
        """补齐基金市场中所有启用份额的缺失净值日期。

        同步范围只由数据库中的基金市场决定，与任何用户的关注列表无关。每只
        基金都必须具有可校验的精确 Tushare 代码和同源历史基线，避免猜测交易所后缀。
        """
        target_date = as_of_date or datetime.now(ZoneInfo("Asia/Shanghai")).date()
        with _market_nav_incremental_lock(self._engine):
            return self._run_market_nav_incremental(
                target_date=target_date, progress_reporter=progress_reporter, automatic=automatic, fund_codes=fund_codes
            )

    def _run_market_nav_incremental(
        self,
        *,
        target_date: date,
        progress_reporter: MarketNavProgressReporter | None,
        automatic: bool = False,
        fund_codes: tuple[str, ...] | None = None,
    ) -> SyncOutcome:
        """按基金独立取数、校验和提交；持久缺口驱动后续补拉，单只错误不影响其余基金。"""
        from app.repositories.nav_repair import read_inputs, save_state
        from app.services.direction_1d_protocol import calendar
        from app.services.nav_repair import contiguous_ranges, domestic_calendar_supported, expected_dates

        source_id, sync_run_id = self._start_run(sync_type="MARKET_NAV_INCREMENTAL", requested_nav_date=target_date)
        try:
            with Session(self._engine) as session:
                targets = list_active_market_sync_targets(session)
            targets = self._held_targets(targets, fund_codes)
            if not targets:
                raise MarketNavIncrementalPreconditionError("fund market has no active Tushare fund shares")
            sessions, _ = calendar()
            total, done, fetched, complete = len(targets), 0, 0, 0
            write_stats, issues = WriteStats(), []
            for group in _chunked(targets, 200):
                codes = tuple(t.fund_code for t in group)
                with Session(self._engine) as session:
                    metadata, dates = read_inputs(session, source_id, codes, sessions[0], target_date)
                    latest = get_latest_nav_dates(session, source_id=source_id, fund_codes=codes)
                for target in group:
                    code, missing = target.fund_code, ()
                    try:
                        meta = metadata[code]
                        if (
                            automatic
                            and meta.get("repair_status")
                            and (meta["next_retry_at"] is None or meta["next_retry_at"] > datetime.now(UTC))
                        ):
                            if meta["repair_status"] != "SUCCEEDED":
                                issues.append(f"{code}：{meta['repair_status']}，等待重试或修正配置")
                            else:
                                complete += 1
                            continue
                        # 只有缺映射的单只基金需要反查，错误不能使其他已知映射停止。
                        ts_code = (
                            target.source_fund_code or self._resolve_market_source_fund_codes(source_id, (target,))[0]
                        )
                        domestic = domestic_calendar_supported(meta)
                        if domestic:
                            expected = expected_dates(
                                sessions,
                                dates[code],
                                target_date,
                                found_date=meta.get("found_date"),
                                purchase_start_date=meta.get("purchase_start_date"),
                                redemption_start_date=meta.get("redemption_start_date"),
                            )
                            missing = tuple(d for d in expected if d not in dates[code])
                            ranges = contiguous_ranges(missing, sessions)
                        else:
                            # 本轮不为境外/特殊基金猜测日历，维持原按最新日期增量的范围。
                            if code not in latest:
                                raise ValueError("HISTORICAL_BASELINE_REQUIRED")
                            ranges = (
                                ((latest[code] + timedelta(days=1), target_date),) if latest[code] < target_date else ()
                            )
                        obtained = set(dates[code])
                        for first, last in ranges:
                            navs = self._provider.list_nav_history(ts_code, start_date=first, end_date=last)
                            fetched += len(navs)
                            window = MarketNavIncrementalWindow(
                                ts_code=ts_code, fund_code=code, start_date=first, end_date=last
                            )
                            records, invalid = _normalize_market_nav_incremental_records(navs, windows=(window,))
                            if invalid:
                                raise ValueError("INVALID_NAV_RESPONSE")
                            for batch in _chunked(records, self._batch_size):
                                with Session(self._engine) as session, session.begin():
                                    stats = upsert_nav_daily_batch(session, source_id=source_id, records=batch)
                                write_stats = write_stats.combine(stats)
                                obtained.update(r.nav_date for r in batch)
                        missing = tuple(d for d in missing if d not in obtained)
                        state = "STATUS_UNKNOWN" if missing else "SUCCEEDED"
                        reason = (
                            f"未取得{len(missing)}个估值日净值（最早{missing[0]}）；接口未证明来源尚未公布，将继续补拉"
                            if missing
                            else "本次应有净值已齐全"
                        )
                        with Session(self._engine) as session, session.begin():
                            save_state(
                                session,
                                source_id=source_id,
                                code=code,
                                run_id=sync_run_id,
                                status=state,
                                missing=missing,
                                reason=reason,
                            )
                        if missing:
                            issues.append(f"{code}：{reason}")
                        else:
                            complete += 1
                    except Exception as error:
                        retryable = getattr(error, "retryable", not isinstance(error, ValueError))
                        reason = f"同步失败（{type(error).__name__}）；" + (
                            "稍后自动重试" if retryable else "请修正来源授权、配置或历史基线后手动重试"
                        )
                        # 只保存脱敏原因；此前成功提交的其他基金和当前基金已完成批次都保留。
                        with Session(self._engine) as session, session.begin():
                            save_state(
                                session,
                                source_id=source_id,
                                code=code,
                                run_id=sync_run_id,
                                status="SYNC_FAILED",
                                missing=missing,
                                reason=reason,
                                retryable=retryable,
                            )
                        issues.append(f"{code}：{reason}")
                        logger.exception(
                            "tushare_fund_sync._run_market_nav_incremental >>> run_id=%s fund_code=%s failed",
                            sync_run_id,
                            code,
                        )
                    finally:
                        done += 1
                        _report_market_nav_progress(
                            progress_reporter,
                            done,
                            total,
                            code,
                            f"已检查{done}/{total}只，净值齐全{complete}只，待处理{len(issues)}只",
                        )
            outcome = SyncOutcome(
                sync_run_id,
                "MARKET_NAV_INCREMENTAL",
                target_date,
                fetched,
                write_stats.created_count,
                write_stats.updated_count,
                write_stats.skipped_count,
                "SUCCEEDED"
                if not issues
                else "PARTIAL_SUCCESS"
                if complete or write_stats.created_count or write_stats.updated_count
                else "FAILED",
                tuple(issues),
            )
            self._complete_run(source_id, outcome, write_stats)
            logger.info(
                "tushare_fund_sync._run_market_nav_incremental >>> run_id=%s status=%s "
                "funds=%s pending=%s created=%s updated=%s",
                sync_run_id,
                outcome.status,
                total,
                len(issues),
                outcome.created_count,
                outcome.updated_count,
            )
            return outcome
        except Exception as error:
            self._record_failure(source_id, sync_run_id, error)
            raise

    def _resolve_market_source_fund_codes(
        self, source_id: UUID, targets: tuple[MarketSyncTarget, ...]
    ) -> tuple[str, ...]:
        """返回基金市场的精确来源代码，必要时从已同步日期批量反查并原子补全。"""
        if not targets:
            raise MarketNavIncrementalPreconditionError("fund market has no active Tushare fund shares")
        target_by_fund_code = {target.fund_code: target for target in targets}
        if len(target_by_fund_code) != len(targets):
            raise MarketNavIncrementalPreconditionError("fund market contains duplicate active fund codes")
        source_code_by_fund_code = {
            target.fund_code: target.source_fund_code for target in targets if target.source_fund_code is not None
        }
        missing_fund_codes = tuple(target.fund_code for target in targets if target.source_fund_code is None)
        if missing_fund_codes:
            with Session(self._engine) as session:
                latest_nav_dates = get_latest_nav_dates(session, source_id=source_id, fund_codes=missing_fund_codes)
            no_baseline = sorted(set(missing_fund_codes) - set(latest_nav_dates))
            if no_baseline:
                raise MarketNavIncrementalPreconditionError(
                    "market NAV baseline is missing for fund_code=" + ",".join(no_baseline)
                )
            for nav_date in sorted(set(latest_nav_dates.values())):
                for nav in self._provider.list_nav_daily(nav_date):
                    fund_code = _normalize_fund_code(nav.ts_code)
                    if fund_code not in target_by_fund_code or fund_code not in missing_fund_codes:
                        continue
                    existing = source_code_by_fund_code.get(fund_code)
                    if existing is not None and existing != nav.ts_code:
                        raise TushareIntegrationError("fund_nav", f"conflicting source code for fund_code={fund_code}")
                    source_code_by_fund_code[fund_code] = nav.ts_code
            unresolved = sorted(set(missing_fund_codes) - set(source_code_by_fund_code))
            if unresolved:
                # 已有精确代码的净值同步无须 fund_basic，只有补查映射时才校验它。
                with Session(self._engine) as session:
                    self._require_apis(session, ("fund_basic",))
                basics = self._provider.resolve_fund_basics_by_fund_codes(tuple(unresolved))
                for basic in basics:
                    fund_code = _require_normalized_fund_code(basic.ts_code)
                    if fund_code not in unresolved:
                        raise TushareIntegrationError(
                            "fund_basic", f"resolved source code is outside market scope: {basic.ts_code}"
                        )
                    existing = source_code_by_fund_code.get(fund_code)
                    if existing is not None and existing != basic.ts_code:
                        raise TushareIntegrationError(
                            "fund_basic", f"conflicting source code for fund_code={fund_code}"
                        )
                    source_code_by_fund_code[fund_code] = basic.ts_code
                unresolved = sorted(set(missing_fund_codes) - set(source_code_by_fund_code))
                if unresolved:
                    raise MarketNavIncrementalPreconditionError(
                        "could not resolve exact Tushare source code for fund_code=" + ",".join(unresolved)
                    )
            with Session(self._engine) as session, session.begin():
                assign_source_fund_codes(
                    session,
                    {fund_code: source_code_by_fund_code[fund_code] for fund_code in missing_fund_codes},
                )
        ts_codes = tuple(source_code_by_fund_code[target.fund_code] for target in targets)
        if len(set(ts_codes)) != len(ts_codes):
            raise MarketNavIncrementalPreconditionError("fund market source code mapping is not unique")
        return ts_codes

    def _require_apis(self, session: Session, apis: tuple[str, ...]):
        source = require_tushare_source_capabilities(session, apis)
        if isinstance(self._provider, TushareFundClient):
            self._provider._request_rate_limit = min(self._provider._request_rate_limit, source.rate_limit_per_minute)
        return source

    def _start_run(self, *, sync_type: str, requested_nav_date: date | None) -> tuple[UUID, UUID]:
        require_free_sync(_SYNC_APIS[sync_type])
        with Session(self._engine) as session, session.begin():
            # 首次目录初始化可登记已核准的来源。日常增量、分红和备用补拉不能补建授权。
            if sync_type in ("CATALOG", "MARKET_CATALOG"):
                ensure_tushare_source(session)
            source = self._require_apis(session, _SYNC_APIS[sync_type])
            run = create_sync_run(
                session,
                source_id=source.source_id,
                sync_type=sync_type,
                requested_nav_date=requested_nav_date,
            )
            return source.source_id, run.sync_run_id

    def _complete_run(self, source_id: UUID, outcome: SyncOutcome, write_stats: WriteStats) -> None:
        with Session(self._engine) as session, session.begin():
            complete_sync_run(
                session,
                source_id=source_id,
                sync_run_id=outcome.sync_run_id,
                fetched_count=outcome.fetched_count,
                write_stats=write_stats,
                status=outcome.status,
                error_summary="；".join(outcome.issues)[:512] or None,
            )

    def _record_failure(self, source_id: UUID, sync_run_id: UUID, error: Exception) -> None:
        try:
            with Session(self._engine) as session, session.begin():
                fail_sync_run(
                    session,
                    source_id=source_id,
                    sync_run_id=sync_run_id,
                    error_summary=_safe_error_summary(error),
                )
        except Exception:
            logger.exception("tushare_fund_sync._record_failure >>> unable to persist failed run_id=%s", sync_run_id)


@contextmanager
def _market_nav_incremental_lock(engine: Engine) -> Iterator[None]:
    """使用 PostgreSQL 会话级咨询锁串行化手动和 Celery 增量同步。"""
    with engine.connect() as connection:
        acquired = bool(connection.scalar(select(func.pg_try_advisory_lock(_MARKET_NAV_INCREMENTAL_LOCK_KEY))))
        if not acquired:
            raise MarketNavIncrementalInProgressError("market NAV incremental sync is already running")
        try:
            yield
        finally:
            released = bool(connection.scalar(select(func.pg_advisory_unlock(_MARKET_NAV_INCREMENTAL_LOCK_KEY))))
            if not released:
                logger.error("tushare_fund_sync._market_nav_incremental_lock >>> advisory lock release failed")


def _report_market_nav_progress(
    reporter: MarketNavProgressReporter | None,
    completed_count: int,
    total_count: int,
    current_fund_code: str | None,
    message: str,
) -> None:
    """安全上报同步进度；展示层故障不能影响真实数据写入。"""
    if reporter is None:
        return
    try:
        reporter(completed_count, total_count, current_fund_code, message)
    except Exception:
        logger.warning("tushare_fund_sync._report_market_nav_progress >>> progress callback failed", exc_info=True)


def _report_market_detail_fund_progress(
    reporter: Callable[[int, str], None] | None, completed_count: int, ts_code: str
) -> None:
    """安全上报完整资料同步的逐基金读取进度。"""
    if reporter is None:
        return
    try:
        reporter(completed_count, ts_code)
    except Exception:
        logger.warning(
            "tushare_fund_sync._report_market_detail_fund_progress >>> progress callback failed",
            exc_info=True,
        )


def _normalize_catalog_records(
    companies: tuple[TushareFundCompany, ...], basics: tuple[TushareFundBasic, ...]
) -> tuple[tuple[FundCatalogUpsert, ...], int]:
    """规范化管理人、代码、分类和状态；无关键字段的目录记录只计数跳过。"""
    company_name_by_short_name = _build_company_name_mapping(companies)
    records: list[FundCatalogUpsert] = []
    source_ts_code_by_fund_code: dict[str, str] = {}
    invalid_count = 0
    for basic in basics:
        fund_code = _normalize_fund_code(basic.ts_code)
        manager_name = _normalize_manager_name(basic.management, company_name_by_short_name)
        if fund_code is None or manager_name is None or not basic.name.strip():
            invalid_count += 1
            continue
        previous_ts_code = source_ts_code_by_fund_code.get(fund_code)
        if previous_ts_code is not None and previous_ts_code != basic.ts_code:
            raise TushareIntegrationError(
                "fund_basic", f"normalized fund_code collision for {fund_code}: {previous_ts_code} vs {basic.ts_code}"
            )
        source_ts_code_by_fund_code[fund_code] = basic.ts_code
        records.append(
            FundCatalogUpsert(
                fund_code=fund_code,
                manager_name=manager_name,
                # Tushare fund_basic 没有稳定的主产品键；以份额简称作为新主实体的保守回退。
                master_name=basic.name.strip(),
                fund_name=basic.name.strip(),
                fund_type=_normalize_fund_type(basic.fund_type),
                status=_normalize_fund_status(basic.status),
                share_class=_derive_share_class(basic.name),
                established_date=basic.found_date,
                source_fund_code=basic.ts_code,
            )
        )
    return tuple(records), invalid_count


def _normalize_nav_records(
    navs: tuple[TushareFundNav, ...], requested_nav_date: date
) -> tuple[tuple[NavDailyUpsert, ...], int]:
    """校验请求日期与返回日期一致，并计算不含审计字段的净值内容哈希。"""
    by_key: dict[tuple[str, date], NavDailyUpsert] = {}
    invalid_count = 0
    for nav in navs:
        fund_code = _normalize_fund_code(nav.ts_code)
        if fund_code is None or nav.nav_date != requested_nav_date:
            invalid_count += 1
            continue
        record = _to_nav_daily_upsert(fund_code, nav)
        key = (record.fund_code, record.nav_date)
        existing = by_key.get(key)
        if existing is not None and existing.content_hash != record.content_hash:
            raise TushareIntegrationError("fund_nav", f"conflicting duplicate NAV for fund_code={fund_code}")
        by_key[key] = record
    return tuple(by_key[key] for key in sorted(by_key)), invalid_count


def _normalize_market_nav_history_records(
    navs: tuple[TushareFundNav, ...],
    *,
    ts_codes: tuple[str, ...],
    start_date: date | None,
    end_date: date | None,
) -> tuple[tuple[NavDailyUpsert, ...], int]:
    """规范化指定基金的历史净值，拒绝窗口外记录和互相冲突的重复值。"""
    expected_fund_codes = {_normalize_fund_code(ts_code) for ts_code in ts_codes}
    if None in expected_fund_codes:
        raise ValueError("ts_codes must contain normalizable fund codes.")
    by_key: dict[tuple[str, date], NavDailyUpsert] = {}
    invalid_count = 0
    for nav in navs:
        fund_code = _normalize_fund_code(nav.ts_code)
        if (
            fund_code not in expected_fund_codes
            or (start_date is not None and nav.nav_date < start_date)
            or (end_date is not None and nav.nav_date > end_date)
        ):
            invalid_count += 1
            continue
        record = _to_nav_daily_upsert(fund_code, nav)
        key = (record.fund_code, record.nav_date)
        existing = by_key.get(key)
        if existing is not None and existing.content_hash != record.content_hash:
            raise TushareIntegrationError("fund_nav", f"conflicting duplicate NAV for fund_code={fund_code}")
        by_key[key] = record
    return tuple(by_key[key] for key in sorted(by_key)), invalid_count


def _normalize_market_profile_records(
    companies: tuple[TushareFundCompany, ...], basics: tuple[TushareFundBasic, ...]
) -> tuple[tuple[FundProfileUpsert, ...], int]:
    """将 `fund_basic` 的可展示资料规范化为当前快照。"""
    company_name_by_short_name = _build_company_name_mapping(companies)
    by_fund_code: dict[str, FundProfileUpsert] = {}
    invalid_count = 0
    for basic in basics:
        fund_code = _normalize_fund_code(basic.ts_code)
        if fund_code is None or not basic.name.strip():
            invalid_count += 1
            continue
        management_company_name = _normalize_manager_name(basic.management, company_name_by_short_name)
        record = FundProfileUpsert(
            fund_code=fund_code,
            management_company_name=management_company_name,
            custodian_name=_normalized_optional_text(basic.custodian),
            found_date=basic.found_date,
            due_date=basic.due_date,
            list_date=basic.list_date,
            issue_date=basic.issue_date,
            delist_date=basic.delist_date,
            issue_amount=basic.issue_amount,
            management_fee=basic.management_fee,
            custodian_fee=basic.custodian_fee,
            duration_year=basic.duration_year,
            par_value=basic.par_value,
            min_purchase_amount=basic.min_purchase_amount,
            expected_return=basic.expected_return,
            benchmark=_normalized_optional_text(basic.benchmark),
            invest_type=_normalized_optional_text(basic.invest_type),
            source_fund_type=_normalized_optional_text(basic.source_fund_type),
            trustee_name=_normalized_optional_text(basic.trustee),
            purchase_start_date=basic.purchase_start_date,
            redemption_start_date=basic.redemption_start_date,
            market=_normalized_optional_text(basic.market),
            content_hash=_content_hash(
                {
                    "fund_code": fund_code,
                    "management_company_name": management_company_name,
                    "custodian_name": _normalized_optional_text(basic.custodian),
                    "found_date": basic.found_date,
                    "due_date": basic.due_date,
                    "list_date": basic.list_date,
                    "issue_date": basic.issue_date,
                    "delist_date": basic.delist_date,
                    "issue_amount": basic.issue_amount,
                    "management_fee": basic.management_fee,
                    "custodian_fee": basic.custodian_fee,
                    "duration_year": basic.duration_year,
                    "par_value": basic.par_value,
                    "min_purchase_amount": basic.min_purchase_amount,
                    "expected_return": basic.expected_return,
                    "benchmark": _normalized_optional_text(basic.benchmark),
                    "invest_type": _normalized_optional_text(basic.invest_type),
                    "source_fund_type": _normalized_optional_text(basic.source_fund_type),
                    "trustee_name": _normalized_optional_text(basic.trustee),
                    "purchase_start_date": basic.purchase_start_date,
                    "redemption_start_date": basic.redemption_start_date,
                    "market": _normalized_optional_text(basic.market),
                    "source_code": TUSHARE_SOURCE_CODE,
                }
            ),
        )
        existing = by_fund_code.get(fund_code)
        if existing is not None and existing.content_hash != record.content_hash:
            raise TushareIntegrationError("fund_basic", f"conflicting profile for fund_code={fund_code}")
        by_fund_code[fund_code] = record
    return tuple(by_fund_code[fund_code] for fund_code in sorted(by_fund_code)), invalid_count


def _normalize_market_manager_records(
    managers: tuple[TushareFundManager, ...], *, ts_codes: tuple[str, ...]
) -> tuple[tuple[FundManagerAssignmentUpsert, ...], int]:
    """校验经理记录只属于目标市场范围，并生成不含简历文本的稳定来源键。"""
    expected_fund_codes = {_require_normalized_fund_code(ts_code) for ts_code in ts_codes}
    by_key: dict[tuple[str, str], FundManagerAssignmentUpsert] = {}
    invalid_count = 0
    for manager in managers:
        fund_code = _normalize_fund_code(manager.ts_code)
        manager_name = _normalized_optional_text(manager.name)
        if fund_code not in expected_fund_codes or manager_name is None:
            invalid_count += 1
            continue
        source_record_key = _content_hash(
            {
                "fund_code": fund_code,
                "manager_name": manager_name,
                "ann_date": manager.ann_date,
                "begin_date": manager.begin_date,
                "end_date": manager.end_date,
            }
        )
        record = FundManagerAssignmentUpsert(
            fund_code=fund_code,
            source_record_key=source_record_key,
            manager_name=manager_name,
            ann_date=manager.ann_date,
            begin_date=manager.begin_date,
            end_date=manager.end_date,
            education=_normalized_optional_text(manager.education),
            content_hash=_content_hash(
                {
                    "fund_code": fund_code,
                    "source_record_key": source_record_key,
                    "manager_name": manager_name,
                    "ann_date": manager.ann_date,
                    "begin_date": manager.begin_date,
                    "end_date": manager.end_date,
                    "education": _normalized_optional_text(manager.education),
                    "source_code": TUSHARE_SOURCE_CODE,
                }
            ),
        )
        key = (fund_code, source_record_key)
        existing = by_key.get(key)
        if existing is not None and existing.content_hash != record.content_hash:
            raise TushareIntegrationError("fund_manager", f"conflicting manager record for fund_code={fund_code}")
        by_key[key] = record
    return tuple(by_key[key] for key in sorted(by_key)), invalid_count


def _normalize_market_share_records(
    shares: tuple[TushareFundShare, ...],
    *,
    ts_codes: tuple[str, ...],
    start_date: date,
    end_date: date,
) -> tuple[tuple[FundShareSnapshotUpsert, ...], int]:
    """校验份额规模的所属基金、日期范围与重复数据。"""
    expected_fund_codes = {_require_normalized_fund_code(ts_code) for ts_code in ts_codes}
    by_key: dict[tuple[str, date], FundShareSnapshotUpsert] = {}
    invalid_count = 0
    for share in shares:
        fund_code = _normalize_fund_code(share.ts_code)
        if fund_code not in expected_fund_codes or share.trade_date < start_date or share.trade_date > end_date:
            invalid_count += 1
            continue
        record = FundShareSnapshotUpsert(
            fund_code=fund_code,
            trade_date=share.trade_date,
            fund_share=share.fund_share,
            content_hash=_content_hash(
                {
                    "fund_code": fund_code,
                    "trade_date": share.trade_date,
                    "fund_share": share.fund_share,
                    "source_code": TUSHARE_SOURCE_CODE,
                }
            ),
        )
        key = (fund_code, share.trade_date)
        existing = by_key.get(key)
        if existing is not None and existing.content_hash != record.content_hash:
            raise TushareIntegrationError("fund_share", f"conflicting share record for fund_code={fund_code}")
        by_key[key] = record
    return tuple(by_key[key] for key in sorted(by_key)), invalid_count


def _normalize_market_dividend_records(
    dividends: tuple[TushareFundDividend, ...], *, ts_codes: tuple[str, ...]
) -> tuple[tuple[FundDividendUpsert, ...], int]:
    """校验分红事件归属并使用公告/实施日期组合生成稳定事件键。"""
    expected_fund_codes = {_require_normalized_fund_code(ts_code) for ts_code in ts_codes}
    by_key: dict[tuple[str, str], FundDividendUpsert] = {}
    invalid_count = 0
    for dividend in dividends:
        fund_code = _normalize_fund_code(dividend.ts_code)
        event_identity = {
            "fund_code": fund_code,
            "ann_date": dividend.ann_date,
            "implementation_ann_date": dividend.implementation_ann_date,
            "base_date": dividend.base_date,
            "record_date": dividend.record_date,
            "ex_date": dividend.ex_date,
            "pay_date": dividend.pay_date,
            "base_year": _normalized_optional_text(dividend.base_year),
        }
        if fund_code not in expected_fund_codes or not any(
            value is not None for field_name, value in event_identity.items() if field_name != "fund_code"
        ):
            invalid_count += 1
            continue
        source_event_key = _content_hash(event_identity)
        record = FundDividendUpsert(
            fund_code=fund_code,
            source_event_key=source_event_key,
            ann_date=dividend.ann_date,
            implementation_ann_date=dividend.implementation_ann_date,
            base_date=dividend.base_date,
            process_status=_normalized_optional_text(dividend.process_status),
            record_date=dividend.record_date,
            ex_date=dividend.ex_date,
            pay_date=dividend.pay_date,
            earnings_pay_date=dividend.earnings_pay_date,
            nav_ex_date=dividend.nav_ex_date,
            cash_dividend=dividend.cash_dividend,
            base_unit=dividend.base_unit,
            distributable_earnings=dividend.distributable_earnings,
            earnings_amount=dividend.earnings_amount,
            reinvestment_arrival_date=dividend.reinvestment_arrival_date,
            base_year=_normalized_optional_text(dividend.base_year),
            content_hash="",
        )
        record = replace(record, content_hash=_fund_dividend_content_hash(record))
        key = (fund_code, source_event_key)
        existing = by_key.get(key)
        if existing is not None:
            record = _merge_market_dividend_records(existing, record)
        by_key[key] = record
    return tuple(by_key[key] for key in sorted(by_key)), invalid_count


def _merge_market_dividend_records(existing: FundDividendUpsert, incoming: FundDividendUpsert) -> FundDividendUpsert:
    """合并同一来源事件的空字段补全，拒绝任一非空字段的不同取值。"""
    merged_fields: dict[str, object] = {}
    for field_name in (
        "process_status",
        "earnings_pay_date",
        "nav_ex_date",
        "cash_dividend",
        "base_unit",
        "distributable_earnings",
        "earnings_amount",
        "reinvestment_arrival_date",
    ):
        existing_value = getattr(existing, field_name)
        incoming_value = getattr(incoming, field_name)
        if existing_value is None:
            merged_fields[field_name] = incoming_value
        elif incoming_value is None or existing_value == incoming_value:
            merged_fields[field_name] = existing_value
        else:
            raise TushareIntegrationError(
                "fund_div",
                f"conflicting non-empty dividend field={field_name} for fund_code={existing.fund_code}",
            )
    merged = replace(existing, **merged_fields, content_hash="")
    return replace(merged, content_hash=_fund_dividend_content_hash(merged))


def _fund_dividend_content_hash(record: FundDividendUpsert) -> str:
    """为已规范化的分红事件生成包含全部展示字段的内容摘要。"""
    return _content_hash(
        {
            "fund_code": record.fund_code,
            "ann_date": record.ann_date,
            "implementation_ann_date": record.implementation_ann_date,
            "base_date": record.base_date,
            "record_date": record.record_date,
            "ex_date": record.ex_date,
            "pay_date": record.pay_date,
            "base_year": record.base_year,
            "source_event_key": record.source_event_key,
            "process_status": record.process_status,
            "earnings_pay_date": record.earnings_pay_date,
            "nav_ex_date": record.nav_ex_date,
            "cash_dividend": record.cash_dividend,
            "base_unit": record.base_unit,
            "distributable_earnings": record.distributable_earnings,
            "earnings_amount": record.earnings_amount,
            "reinvestment_arrival_date": record.reinvestment_arrival_date,
            "source_code": TUSHARE_SOURCE_CODE,
        }
    )


def _build_market_nav_incremental_windows(
    *,
    ts_codes: tuple[str, ...],
    latest_nav_dates: Mapping[str, date],
    as_of_date: date,
) -> tuple[MarketNavIncrementalWindow, ...]:
    """根据同源水位生成每只基金市场份额的最小补数窗口。

    Raises:
        MarketNavIncrementalPreconditionError: 任一基金市场份额没有完整历史基线时抛出。
    """
    if not ts_codes or len(set(ts_codes)) != len(ts_codes):
        raise MarketNavIncrementalPreconditionError("market fund code list must be non-empty and unique")
    fund_code_by_ts_code = {ts_code: _require_normalized_fund_code(ts_code) for ts_code in ts_codes}
    if len(set(fund_code_by_ts_code.values())) != len(fund_code_by_ts_code):
        raise MarketNavIncrementalPreconditionError("market fund code list must normalize to unique fund codes")
    missing_fund_codes = sorted(
        fund_code for fund_code in fund_code_by_ts_code.values() if fund_code not in latest_nav_dates
    )
    if missing_fund_codes:
        raise MarketNavIncrementalPreconditionError(
            "market NAV baseline is missing for fund_code=" + ",".join(missing_fund_codes)
        )
    return tuple(
        MarketNavIncrementalWindow(
            ts_code=ts_code,
            fund_code=fund_code,
            start_date=latest_nav_dates[fund_code] + timedelta(days=1),
            end_date=as_of_date,
        )
        for ts_code, fund_code in fund_code_by_ts_code.items()
        if latest_nav_dates[fund_code] < as_of_date
    )


def _normalize_market_nav_incremental_records(
    navs: tuple[TushareFundNav, ...], *, windows: tuple[MarketNavIncrementalWindow, ...]
) -> tuple[tuple[NavDailyUpsert, ...], int]:
    """只接受每只基金自身增量窗口内的净值，冲突重复值拒绝写入。"""
    window_by_fund_code = {window.fund_code: window for window in windows}
    by_key: dict[tuple[str, date], NavDailyUpsert] = {}
    invalid_count = 0
    for nav in navs:
        fund_code = _normalize_fund_code(nav.ts_code)
        window = window_by_fund_code.get(fund_code) if fund_code is not None else None
        if window is None or nav.nav_date < window.start_date or nav.nav_date > window.end_date:
            invalid_count += 1
            continue
        record = _to_nav_daily_upsert(fund_code, nav)
        key = (record.fund_code, record.nav_date)
        existing = by_key.get(key)
        if existing is not None and existing.content_hash != record.content_hash:
            raise TushareIntegrationError("fund_nav", f"conflicting duplicate NAV for fund_code={fund_code}")
        by_key[key] = record
    return tuple(by_key[key] for key in sorted(by_key)), invalid_count


def _ensure_market_catalog_complete(requested_ts_codes: tuple[str, ...], basics: tuple[TushareFundBasic, ...]) -> None:
    """确保每个请求的完整 Tushare 代码都恰好对应一条目录记录。"""
    requested = set(requested_ts_codes)
    returned = {basic.ts_code for basic in basics}
    if len(requested) != len(requested_ts_codes) or requested != returned:
        raise TushareIntegrationError("fund_basic", "market catalog response does not match requested codes")


def _ensure_market_nav_history_complete(ts_codes: tuple[str, ...], records: tuple[NavDailyUpsert, ...]) -> None:
    """确保每只基金市场份额都至少取得一条可写入的历史净值。"""
    expected = {_normalize_fund_code(ts_code) for ts_code in ts_codes}
    returned = {record.fund_code for record in records}
    if expected != returned:
        raise TushareIntegrationError("fund_nav", "market NAV history is missing at least one requested fund")


def _build_company_name_mapping(companies: tuple[TushareFundCompany, ...]) -> dict[str, str]:
    """仅保留简称唯一对应的公司全称，歧义简称回退基金列表原值。"""
    mapping: dict[str, str] = {}
    ambiguous_short_names: set[str] = set()
    for company in companies:
        if company.short_name is None:
            continue
        short_name = company.short_name.strip()
        full_name = company.name.strip()
        if not short_name or not full_name or short_name in ambiguous_short_names:
            continue
        existing = mapping.get(short_name)
        if existing is None:
            mapping[short_name] = full_name
        elif existing != full_name:
            mapping.pop(short_name)
            ambiguous_short_names.add(short_name)
    return mapping


def _normalize_manager_name(manager_name: str | None, company_name_by_short_name: dict[str, str]) -> str | None:
    if manager_name is None:
        return None
    normalized = manager_name.strip()
    if not normalized:
        return None
    return company_name_by_short_name.get(normalized, normalized)


def _normalize_fund_code(ts_code: str) -> str | None:
    """将 Tushare 的 `000001.OF`/`510050.SH` 统一为项目现有的代码口径。"""
    fund_code = ts_code.split(".", maxsplit=1)[0].strip()
    if not fund_code or len(fund_code) > 32:
        return None
    return fund_code


def _require_normalized_fund_code(ts_code: str) -> str:
    """返回可写入的基金代码；配置代码无法规范化时失败关闭。"""
    fund_code = _normalize_fund_code(ts_code)
    if fund_code is None:
        raise MarketNavIncrementalPreconditionError(f"invalid market ts_code={ts_code}")
    return fund_code


def _normalize_fund_type(source_fund_type: str | None) -> str:
    source_type = (source_fund_type or "").upper()
    if "QDII" in source_type:
        return "QDII"
    if "FOF" in source_type:
        return "FOF"
    if "货币" in source_type:
        return "MONEY"
    if "债" in source_type:
        return "BOND"
    if "指数" in source_type:
        return "INDEX"
    if "混合" in source_type:
        return "MIXED"
    if "股票" in source_type:
        return "STOCK"
    return "OTHER"


def _normalize_fund_status(source_status: str | None) -> str:
    return {"L": "ACTIVE", "D": "DELISTED", "I": "ISSUING"}.get((source_status or "").upper(), "UNKNOWN")


def _derive_share_class(fund_name: str) -> str:
    """从明确的份额后缀识别类别，币种代码不能充当份额字母。

    来源会把人民币C类写成“名称-C-CNY”；直接取末字母会误登记为Y。
    仅处理有分隔符的已知币种后缀；没有明确份额或币种未知时保持未指定，
    不根据币种猜A/C，也不改变净值所绑定的具体来源代码。
    """
    name = fund_name.strip().upper()
    currency_codes = {"CNY", "CNH", "USD", "HKD", "EUR", "GBP", "JPY", "AUD", "CAD", "CHF", "SGD"}
    structured = re.search(r"(?:^|[-\s])([ACEHRY])[-\s]+([A-Z]{3})$", name)
    if structured:
        return structured[1] if structured[2] in currency_codes else "UNSPECIFIED"
    if any(name.endswith(code) for code in currency_codes):
        return "UNSPECIFIED"
    suffix = name[-1:]
    return suffix if suffix in {"A", "C", "E", "H", "R", "Y"} else "UNSPECIFIED"


def _nav_content_hash(fund_code: str, nav: TushareFundNav) -> str:
    return _content_hash(
        {
            "fund_code": fund_code,
            "ann_date": nav.ann_date,
            "nav_date": nav.nav_date,
            "unit_nav": nav.unit_nav,
            "accumulated_nav": nav.accumulated_nav,
            "accumulated_dividend": nav.accumulated_dividend,
            "net_asset": nav.net_asset,
            "total_net_asset": nav.total_net_asset,
            "adjusted_nav": nav.adjusted_nav,
            "source_code": TUSHARE_SOURCE_CODE,
        }
    )


def _to_nav_daily_upsert(fund_code: str, nav: TushareFundNav) -> NavDailyUpsert:
    return NavDailyUpsert(
        fund_code=fund_code,
        nav_date=nav.nav_date,
        unit_nav=nav.unit_nav,
        accumulated_nav=nav.accumulated_nav,
        ann_date=nav.ann_date,
        accumulated_dividend=nav.accumulated_dividend,
        net_asset=nav.net_asset,
        total_net_asset=nav.total_net_asset,
        adjusted_nav=nav.adjusted_nav,
        content_hash=_nav_content_hash(fund_code, nav),
    )


def _normalized_optional_text(value: str | None) -> str | None:
    return value.strip() or None if value is not None else None


def _content_hash(payload: Mapping[str, object]) -> str:
    """为业务字段生成稳定哈希，不纳入同步时间、用户态或来源原始响应。"""
    serialized = json.dumps(
        {key: _to_hash_value(value) for key, value in payload.items()},
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(serialized.encode()).hexdigest()


def _to_hash_value(value: object) -> object:
    if isinstance(value, date):
        return value.isoformat()
    if hasattr(value, "as_tuple"):
        return format(value, "f")
    return value


def _chunked[RecordT](records: tuple[RecordT, ...], size: int) -> Iterator[tuple[RecordT, ...]]:
    for start in range(0, len(records), size):
        yield records[start : start + size]


def _safe_error_summary(error: Exception) -> str:
    """生成不含请求体、Token 和堆栈的持久化错误摘要。"""
    return f"{type(error).__name__}: {str(error).replace(chr(10), ' ').replace(chr(13), ' ')[:450]}"
