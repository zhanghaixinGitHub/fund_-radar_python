"""授权隔离回归，使用内存对象和模拟 HTTP。禁止连接业务库或真实来源。"""

import json
from datetime import UTC, date, datetime, timedelta
from hashlib import sha256
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock
from uuid import uuid4

import httpx
import pytest
from app.repositories import fund_sync as repo
from app.repositories.market_reference_sync import SourceCapabilityError
from app.services import official_fund_nav as official
from app.services import simulation_market as market
from app.services import tushare_fund_sync as ts

DAY = date(2026, 12, 8)
VERIFIED = datetime(2026, 5, 1, tzinfo=UTC)
RAW = json.dumps(
    {
        "currentPage": 1,
        "totalCount": 1,
        "totalPage": 1,
        "dataList": [{"date": str(DAY), "fundcode": "002112", "netvalue": "2.6961", "totalnetvalue": "2.8441"}],
    }
).encode()
DENIED = [
    {"enabled": False},
    {"license_scope": "仅限其他用途"},
    {"authorization_verified_at": None},
    {"authorization_verified_at": VERIFIED.replace(tzinfo=None)},
    {"authorization_verified_at": datetime.now(UTC) + timedelta(days=2)},
    {"authorized_api_names": ["fund_div"]},
    {"authorized_api_names": "fund_nav"},
    {"authorized_api_names": ["fund_nav", 42]},
    {"rate_limit_per_minute": 0},
    {"retention_days": 0},
]


def _session(*reads):
    session = MagicMock()
    session.__enter__.return_value = session
    session.scalar.side_effect = reads
    return session


def _existing(ensure, **changes):
    source = ensure(_session(None))
    source.source_id = uuid4()
    source.authorization_verified_at = VERIFIED
    source.rate_limit_per_minute = 11
    source.retention_days = 90
    for key, value in changes.items():
        setattr(source, key, value)
    return source


@pytest.mark.parametrize(
    "ensure,code,names",
    [
        (repo.ensure_tushare_source, repo.TUSHARE_SOURCE_CODE, repo.TUSHARE_AUTHORIZED_API_NAMES),
        (official.ensure_dbfund_source, official.DBFUND_SOURCE_CODE, ("fund_nav",)),
    ],
)
def test_initial_registration_only_once_and_never_rewrites_existing_settings(ensure, code, names):
    session = _session(None)
    source = ensure(session)
    assert source.source_code == code and source.enabled and tuple(source.authorized_api_names) == names
    assert source.authorization_verified_at.utcoffset() is not None
    session.add.assert_called_once_with(source)
    session.flush.assert_called_once()
    source.enabled = False
    source.license_scope = "暂停使用"
    source.display_name = "管理员改名"
    source.source_kind = "MANUAL"
    source.authorization_verified_at = VERIFIED
    source.rate_limit_per_minute = 5
    source.retention_days = 10
    source.authorized_api_names = []
    before = vars(source).copy()
    session = _session(source, source)
    assert ensure(session) is source and ensure(session) is source
    assert vars(source) == before
    session.add.assert_not_called()
    session.flush.assert_not_called()


def _tushare(monkeypatch, source, provider=None):
    session = _session(source)
    monkeypatch.setattr(ts, "Session", lambda _: session)
    monkeypatch.setattr(ts, "get_settings", lambda: None)
    monkeypatch.setattr(ts, "create_sync_run", Mock(return_value=SimpleNamespace(sync_run_id=uuid4())))
    service = ts.TushareFundSyncService(provider=provider or Mock(), engine=object(), batch_size=1)
    return service, session


@pytest.mark.parametrize("changes", [None, *DENIED])
@pytest.mark.usefixtures("historical_tushare")
def test_tushare_daily_sync_never_reactivates_or_contacts_a_denied_source(monkeypatch, changes):
    source = None if changes is None else _existing(repo.ensure_tushare_source, **changes)
    service, session = _tushare(monkeypatch, source)
    with pytest.raises(SourceCapabilityError):
        service.sync_market_nav_history(("002112.OF",), start_date=DAY, end_date=DAY)
    service._provider.list_nav_history.assert_not_called()
    session.add.assert_not_called()
    ts.create_sync_run.assert_not_called()


@pytest.mark.parametrize(
    "sync_type,api",
    [
        ("CATALOG", "fund_company"),
        ("MARKET_CATALOG", "fund_basic"),
        ("MARKET_DETAIL", "fund_manager"),
        ("MARKET_DETAIL_PROFILE", "fund_company"),
        ("MARKET_DETAIL_MANAGER", "fund_manager"),
        ("MARKET_DETAIL_SHARE", "fund_share"),
        ("MARKET_DETAIL_DIVIDEND", "fund_div"),
        ("MARKET_DETAIL_NAV", "fund_nav"),
        ("MARKET_NAV_HISTORY", "fund_nav"),
        ("MARKET_NAV_INCREMENTAL", "fund_nav"),
        ("NAV_DAILY", "fund_nav"),
    ],
)
@pytest.mark.usefixtures("historical_tushare")
def test_sync_checks_the_requested_api_before_creating_a_run(monkeypatch, sync_type, api):
    names = [name for name in repo.TUSHARE_AUTHORIZED_API_NAMES if name != api]
    source = _existing(repo.ensure_tushare_source, authorized_api_names=names)
    service, session = _tushare(monkeypatch, source)
    session.scalar.side_effect = [source, source]
    with pytest.raises(SourceCapabilityError, match=f"TUSHARE_API_NOT_AUTHORIZED:{api}"):
        service._start_run(sync_type=sync_type, requested_nav_date=DAY)
    assert source.authorized_api_names == names and source.authorization_verified_at == VERIFIED
    ts.create_sync_run.assert_not_called()


@pytest.mark.usefixtures("historical_tushare")
def test_nav_only_grant_allows_nav_with_registered_rate_and_rejects_dividends(monkeypatch):
    source = _existing(repo.ensure_tushare_source, authorized_api_names=["fund_nav"])
    provider = Mock(spec=ts.TushareFundClient)
    provider._request_rate_limit = 200
    service, session = _tushare(monkeypatch, source, provider)
    session.scalar.side_effect = [source, source]
    assert service._start_run(sync_type="MARKET_NAV_HISTORY", requested_nav_date=DAY)[0] == source.source_id
    assert provider._request_rate_limit == source.rate_limit_per_minute == 11
    with pytest.raises(SourceCapabilityError, match="fund_div"):
        service.sync_market_dividends(("002112.OF",))
    provider.list_fund_dividends.assert_not_called()
    assert source.authorization_verified_at == VERIFIED


def test_missing_symbol_does_not_extend_the_nav_grant_to_fund_basic(monkeypatch):
    source = _existing(repo.ensure_tushare_source, authorized_api_names=["fund_nav"])
    service, _ = _tushare(monkeypatch, source)
    service._provider.list_nav_daily.return_value = ()
    monkeypatch.setattr(ts, "get_latest_nav_dates", lambda *args, **kwargs: {"002112": DAY})
    with pytest.raises(SourceCapabilityError, match="fund_basic"):
        service._resolve_market_source_fund_codes(source.source_id, (repo.MarketSyncTarget("002112", None),))
    service._provider.resolve_fund_basics_by_fund_codes.assert_not_called()


@pytest.mark.usefixtures("historical_tushare")
def test_authorized_catalog_initialization_can_still_bootstrap(monkeypatch):
    service, session = _tushare(monkeypatch, None)
    session.scalar.side_effect = lambda _: session.add.call_args.args[0] if session.add.called else None
    service._start_run(sync_type="CATALOG", requested_nav_date=None)
    session.add.assert_called_once()
    registered = session.add.call_args.args[0]
    assert registered.enabled and tuple(registered.authorized_api_names) == repo.TUSHARE_AUTHORIZED_API_NAMES
    ts.create_sync_run.assert_called_once()


def _official(monkeypatch, *reads):
    session = _session(*reads)
    monkeypatch.setattr(official, "get_engine", lambda: object())
    monkeypatch.setattr(official, "Session", lambda _: session)
    outbound = Mock(return_value=httpx.Response(200, content=RAW))
    monkeypatch.setattr(
        official, "client", Mock(side_effect=lambda: httpx.Client(transport=httpx.MockTransport(outbound)))
    )
    monkeypatch.setattr(official, "upsert_nav_daily_batch", Mock(return_value=repo.WriteStats(created_count=1)))

    def fetch(http, url, **kwargs):
        raw = http.get(url).content
        return raw, {"sha256": sha256(raw).hexdigest()}

    monkeypatch.setattr(official, "fetch", fetch)
    return session, outbound


@pytest.mark.parametrize("changes", [None, *DENIED])
def test_dbfund_denied_before_network_and_no_implicit_registration(monkeypatch, changes):
    source = None if changes is None else _existing(official.ensure_dbfund_source, **changes)
    session, outbound = _official(monkeypatch, source)
    with pytest.raises(PermissionError, match="OFFICIAL_NAV_NOT_AUTHORIZED"):
        official.sync_official_nav("002112", DAY, DAY)
    official.client.assert_not_called()
    outbound.assert_not_called()
    session.add.assert_not_called()
    official.upsert_nav_daily_batch.assert_not_called()


@pytest.mark.parametrize(
    "changes",
    [
        None,
        {"enabled": False},
        {"authorized_api_names": []},
        {"rate_limit_per_minute": 1},
        {"retention_days": 180},
        {"authorization_verified_at": VERIFIED + timedelta(days=1)},
        {"authorized_api_names": ["fund_nav", "other"]},
        {"source_id": uuid4()},
    ],
)
def test_withdrawn_or_revised_grant_rejects_the_inflight_result(monkeypatch, changes):
    source = _existing(official.ensure_dbfund_source)
    changed = (
        None
        if changes is None
        else _existing(official.ensure_dbfund_source, **{"source_id": source.source_id, **changes})
    )
    session, outbound = _official(monkeypatch, source, changed)
    with pytest.raises(PermissionError):
        official.sync_official_nav("002112", DAY, DAY)
    outbound.assert_called_once()
    session.add.assert_not_called()
    official.upsert_nav_daily_batch.assert_not_called()


def test_retry_stops_on_revocation_before_the_second_http_request(monkeypatch):
    source = _existing(official.ensure_dbfund_source)
    session, outbound = _official(monkeypatch, source, None)
    monkeypatch.setattr(official, "time", SimpleNamespace(monotonic=lambda: 1, sleep=Mock()))

    def fetch_twice(http, url, **kwargs):
        http.get(url)
        http.get(url)
        pytest.fail("撤权后不应完成重试")

    monkeypatch.setattr(official, "fetch", fetch_twice)
    with pytest.raises(PermissionError, match="OFFICIAL_NAV_NOT_AUTHORIZED"):
        official.sync_official_nav("002112", DAY, DAY)
    outbound.assert_called_once()
    official.time.sleep.assert_called_once_with(60 / 11)
    session.add.assert_not_called()
    official.upsert_nav_daily_batch.assert_not_called()


def test_official_success_preserves_original_grant_and_uses_the_same_source(monkeypatch):
    source = _existing(official.ensure_dbfund_source)
    before = vars(source).copy()
    session, outbound = _official(monkeypatch, source, source, None)
    result = official.sync_official_nav("002112", DAY, DAY)
    assert result["created_count"] == 1 and result["latest_nav_date"] == DAY
    assert official.upsert_nav_daily_batch.call_args.kwargs["source_id"] == source.source_id
    assert vars(source) == before
    outbound.assert_called_once()
    session.add.assert_not_called()


def test_dbfund_value_conflict_is_not_written(monkeypatch):
    source = _existing(official.ensure_dbfund_source)
    session, _ = _official(monkeypatch, source, source, uuid4())
    session.scalars.return_value.all.return_value = [SimpleNamespace(nav_date=DAY, unit_nav=1, accumulated_nav=None)]
    with pytest.raises(ValueError, match="OFFICIAL_NAV_PROVIDER_CONFLICT"):
        official.sync_official_nav("002112", DAY, DAY)
    official.upsert_nav_daily_batch.assert_not_called()


def test_dbfund_withdrawal_leaves_the_independent_tushare_fallback_available(monkeypatch, historical_tushare):
    _, outbound = _official(monkeypatch, _existing(official.ensure_dbfund_source, enabled=False))
    session = _session("002112.OF", DAY)
    session.execute.return_value.scalar.return_value = None
    monkeypatch.setattr(market, "Session", lambda _: session)
    monkeypatch.setattr(market, "get_engine", lambda: object())
    fallback = Mock()
    monkeypatch.setattr(market, "TushareFundSyncService", lambda: fallback)
    market._refresh_one("002112")
    outbound.assert_not_called()
    fallback.sync_market_nav_history.assert_called_once()
    fallback.sync_market_dividends.assert_called_once_with(("002112.OF",))
    fallback.close.assert_called_once()
