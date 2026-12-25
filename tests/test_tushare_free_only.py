"""真实策略 + 隔离 HTTP 请求记录，不读取实际凭据、业务目录或外部数据。"""

import json
from datetime import datetime
from threading import Event
from types import SimpleNamespace

import httpx
import pytest
from app.commands import fund_daily_source_probe as probe
from app.commands import fund_stage3_domestic as domestic
from app.integrations import tushare_access as access
from app.integrations.tushare import TushareFundClient, TushareIntegrationError, TusharePaidDisabled
from app.integrations.tushare_market_reference import TushareMarketReferenceClient
from app.repositories.fund_sync import TUSHARE_AUTHORIZED_API_NAMES
from app.services import direction_1d_jobs
from app.services import fund_008888_rating_indexes as rating
from app.services import fund_008888_sandbox_sources_remote as sandbox
from app.services import fund_exposure_quotes as quotes
from app.services import fund_exposure_supplement as supplement
from app.services import fund_f03_sources as f03
from app.services import market_company_materials as company
from app.services.sync_jobs import LocalSyncJobManager
from app.services.tushare_free_data_completion import TushareFreeDataCompletionService
from app.services.tushare_fund_sync import TushareFundSyncService
from app.services.tushare_market_reference_sync import MarketReferenceSyncService
from pydantic import SecretStr
from scripts import fund_002112_recent_completion_v1 as recent

DAY = {"trade_date": "20261223"}
CONFIG = SimpleNamespace(tushare_api_url=probe.API, tushare_token=SecretStr("test-only"))
GRANT = dict(enabled=True, verified=True, rate=200, rate_limit_per_minute=200, retention_days=365,
             authorization_verified_at=True, apis=list(TUSHARE_AUTHORIZED_API_NAMES),
             authorized_api_names=list(TUSHARE_AUTHORIZED_API_NAMES))


@pytest.fixture
def budget(monkeypatch, tmp_path):
    root = tmp_path / "budget"
    monkeypatch.setattr(access, "ROOT", root)
    clock = SimpleNamespace(at=datetime.fromisoformat("2026-12-24T08:00:00+08:00").timestamp())
    monkeypatch.setattr(access, "time", SimpleNamespace(
        time=lambda: clock.at, monotonic=lambda: clock.at, sleep=lambda delay: setattr(clock, "at", clock.at + delay)))
    return root / "tushare-free.json", clock


def test_free_access_is_shared_resets_at_china_midnight_and_fails_closed(budget):
    state, clock = budget
    start = clock.at
    for _ in range(51):
        access.reserve_free("daily", DAY, 200)
    assert clock.at - start >= 60
    assert json.loads(state.read_text())["count"] == 51
    data = json.loads(state.read_text())
    assert set(data) == {"next", "day", "count"}
    state.write_text(json.dumps(dict(data, count=7999)))
    access.reserve_free("daily", DAY, 10)
    with pytest.raises(access.TushareAccessDenied, match="FREE_DAILY_LIMIT"):
        access.reserve_free("daily", DAY)
    clock.at = datetime.fromisoformat("2026-12-24T15:59:59+00:00").timestamp()
    with pytest.raises(access.TushareAccessDenied, match="FREE_DAILY_LIMIT"):
        access.reserve_free("daily", DAY)
    clock.at += 1
    access.reserve_free("daily", DAY, 10)
    assert json.loads(state.read_text()) == {"day": "2026-12-25", "count": 1, "next": clock.at + 6}
    state.write_text("{")
    with pytest.raises(access.TushareAccessDenied, match="QUOTA_STATE_INVALID"):
        access.reserve_free("daily", DAY)
    assert state.read_text() == "{"


@pytest.mark.parametrize("api,params", [
    ("daily", {"adj": "qfq"}), ("daily", {"freq": "5min"}), ("daily", {"adjust": None}),
    ("daily ", DAY), ("adj_factor", DAY), ("daily_basic", DAY), ("fund_daily", DAY), ("not_registered", DAY)
])
def test_no_unverified_or_adjusted_functions(api, params, budget):
    with pytest.raises(access.TushareAccessDenied, match="PAID_API_DISABLED"):
        access.reserve_free(api, params)
    assert not budget[0].exists()


def test_both_clients_block_before_any_retry_but_daily_charges_each_attempt(budget):
    calls = []

    def transport(request):
        payload = json.loads(request.content)
        calls.append(payload["api_name"])
        if len(calls) == 1:
            return httpx.Response(503)
        return httpx.Response(200, json={"code": 0, "data": {"fields": ["close"], "items": [[11.4]]}})

    cfg = dict(token="test-only", api_url=probe.API, connect_timeout_seconds=1, read_timeout_seconds=1,
               max_retries=2, catalog_max_rows_per_query=100, transport=httpx.MockTransport(transport))
    with TushareFundClient(**cfg) as fund, TushareMarketReferenceClient(**cfg, max_rows_per_query=100) as market:
        for api in (set(TUSHARE_AUTHORIZED_API_NAMES) | {"index_daily", "fund_div", "fund_nav"}) - {"daily"}:
            for client in (fund, market):
                with pytest.raises(TushareIntegrationError, match="PAID_API_DISABLED") as exc:
                    client._query(api, params=DAY, fields="close")
                assert not exc.value.retryable
        assert calls == [] and not budget[0].exists()
        assert market._query("daily", params=DAY, fields="close") == ({"close": 11.4},)
        assert calls == ["daily", "daily"]
        assert json.loads(budget[0].read_text())["count"] == 2


def test_manual_combined_sync_rejects_before_db_or_run_creation():
    for cls, method, kwargs in (
        (TushareFreeDataCompletionService, "sync", {}),
        (TushareFundSyncService, "sync_catalog", {}),
        (TushareFundSyncService, "sync_nav_daily", {"nav_date": datetime.now().date()}),
        (MarketReferenceSyncService, "sync_all", {"parent_sync_run_id": None, "as_of_date": datetime.now().date()}),
    ):
        with pytest.raises(TushareIntegrationError, match="PAID_API_DISABLED"):
            getattr(cls.__new__(cls), method)(**kwargs)


def test_historical_label_sync_is_local_only_and_keeps_missing_days(monkeypatch):
    sample = {"items": [dict(fund_code="008888", group_id="grp", missing_dates=["2026-12-23"])]}
    monkeypatch.setattr(direction_1d_jobs, "inventory", lambda _: sample)
    monkeypatch.setattr(direction_1d_jobs, "get_engine", pytest.fail)
    outcome = direction_1d_jobs.sync_missing(["008888"])
    assert outcome["after"] == sample
    assert outcome["actions"][0]["error_type"] == "PAID_API_DISABLED"
    with pytest.raises(ValueError, match="PAID_API_DISABLED"):
        direction_1d_jobs.sync_answer({"fund_code": "008888"})


@pytest.mark.parametrize("action", ["start_market_nav_incremental", "start_market_details",
                                    "start_market_free_data_completion"])
def test_manual_job_reports_no_retry_and_never_starts_a_second_sync(action, tmp_path):
    finished, calls = Event(), []

    def disabled(**kwargs):
        calls.append(1)
        raise TusharePaidDisabled("fund_nav")

    def factory():
        return SimpleNamespace(sync=disabled, sync_market_nav_incremental=disabled,
                               sync_market_details=disabled, close=finished.set)

    manager = LocalSyncJobManager(service_factory=factory, free_data_completion_service_factory=factory,
                                  state_path=tmp_path / "jobs.json")
    try:
        started = getattr(manager, action)()
        assert finished.wait(timeout=5)
        result = manager.get_job(started.job_id)
        assert result.status == "FAILED" and result.error_code == "PAID_API_DISABLED"
        assert "重试" not in result.error_message and calls == [1]
    finally:
        manager.close()


def test_registered_probe_skips_paid_cases_but_continues_free_day(budget):
    names = []

    def transport(request):
        q = json.loads(request.content)
        names.append(q["api_name"])
        fields = q["fields"].split(",")
        return httpx.Response(200, json={"code": 0, "data": {"fields": fields, "has_more": False,
                                                           "items": [["000988.SZ", probe.SAMPLE_DAY, 11, 10, 10]]}})

    report = probe.run(GRANT, CONFIG, live=True, transport=httpx.MockTransport(transport))
    assert names == ["daily"] and report["apis_tested"] == 1
    assert report["apis_with_sample"] == ["daily"]
    assert all(row["status"] == "PAID_API_DISABLED" and "started_at" not in row
               for row in report["checks"] if row["api"] != "daily" and row["api"] in GRANT["apis"])
    assert json.loads(budget[0].read_text())["count"] == 1


def test_scripts_boundaries_and_sandbox_never_send_paid(monkeypatch, tmp_path, budget):
    monkeypatch.setattr(recent, "OUT", tmp_path)
    monkeypatch.setattr(recent, "runtime", lambda: {"source": [GRANT]})
    monkeypatch.setattr(recent, "read", lambda path: {
        "maximum_attempts_per_identical_request": 1, "maximum_http_requests": 1})
    with pytest.raises(access.TushareAccessDenied):
        recent.fetch(probe.API, api="fund_nav", params=DAY, method="POST")
    assert not (tmp_path / "requests").exists()
    with pytest.raises(access.TushareAccessDenied):
        rating._basic(None, {"params": {}, "fields": []}, CONFIG, {"rate": 100})
    with pytest.raises(f03.Unavailable, match="PAID_API_DISABLED"):
        sandbox._body(None, dict(api="fund_nav", params=DAY), "unused", rate=10, before_send=pytest.fail)
    response, raw = domestic.bounded(None, probe.API, float("inf"), payload={"api_name": "fund_nav", "params": DAY})
    assert raw is None and response == {"status": "PAID_API_DISABLED"}
    assert not budget[0].exists()


def test_provider_preserves_cache_and_blocks_before_count_and_attempt(monkeypatch, tmp_path, budget):
    monkeypatch.setattr(quotes, "permission", lambda: GRANT)
    monkeypatch.setattr(quotes, "initialize", lambda: {"maximum_provider_requests_per_command": 20})
    monkeypatch.setattr(quotes, "ROOT", tmp_path)
    monkeypatch.setattr(quotes._source_store, "location_exists", lambda _: False)
    provider = quotes.Provider()
    provider.before_send = pytest.fail
    with pytest.raises(access.TushareAccessDenied) as error:
        provider.query("fund_nav", DAY, ["nav_date"])
    assert provider.count == 0 and f03._reason(error.value) == "PAID_API_DISABLED"
    assert f03._pending(f03._reason(error.value), [])["status"] == "ACCESS_REQUIRED"
    assert quotes.safe_error(error.value) == "PAID_API_DISABLED"
    monkeypatch.setattr(supplement, "location_exists", lambda _: False)
    extra = supplement.SupplementProvider.__new__(supplement.SupplementProvider)
    extra.allowed, extra.cache_period = {"income"}, None
    with pytest.raises(access.TushareAccessDenied):
        extra.query("income", DAY)
    monkeypatch.setattr(company, "location_exists", lambda _: False)
    c = company.MarketCompanyCollector(tmp_path)
    c.source = dict(GRANT, authorized_api_names=["income"])
    with pytest.raises(access.TushareAccessDenied):
        c.query("income", DAY)
    assert c.count == 0 and not budget[0].exists()
    raw = b'{"code":0,"data":{"items":[[42]]}}'
    cached = dict(received_at="2026-12-22T18:00:00+08:00", expires_at="2027-12-22T18:00:00+08:00",
                  file="old.json", sha256=quotes._source_store.content_digest(raw))
    monkeypatch.setattr(quotes._source_store, "location_exists", lambda _: True)
    monkeypatch.setattr(quotes._source_store, "source_bytes", lambda _: raw)
    monkeypatch.setattr(quotes, "read", lambda _: cached)
    assert provider.query("fund_nav", {"trade_date": "20260101"}, ["nav_date"]) == (json.loads(raw), cached)
    assert provider.count == 0 and not budget[0].exists()
