"""五日巡检与每日只读入口。仅用隔离目录与假时钟，无供应商和数据库连接。"""

from datetime import date, datetime, timedelta
from types import SimpleNamespace

import pytest
from app.services import fund_008888_daily_scope as scope
from app.services import fund_008888_industry_watch as watch
from app.services import fund_008888_local as local
from app.services import fund_008888_rolling as rolling
from app.services import fund_008888_rolling_recovery as patrol
from app.services import fund_008888_rolling_source as source
from app.services import fund_f03_preparation as prep
from app.services.direction_1d_protocol import ZONE, digest
from app.services.fund_exposure_common import save
from app.services.fund_ready_index_window import Deferred
from app.services.fund_ready_sources_receipts import Proofs

DAYS = [f"2026-12-{i}" for i in (11, 14, 15, 16, 17, 18)]
AT = datetime(2026, 12, 18, 18, tzinfo=ZONE)
CODE = source.ETFS[0]
GRANT = dict(version="test", apis=sorted(source.SeriesProvider.supported), rate=100, retention=365)
CTX = dict(days=DAYS, owner_hash="owner", calendar="v", grant=GRANT)


def test_fixed_minimum_requests_and_scope():
    queries = list(rolling.requests(DAYS))
    assert len({digest(q) for q in queries}) == 22
    assert len([q for q in queries if "start_date" not in q["params"]]) == 3
    for name, symbol in (("moneyflow", CODE), ("fund_share", "008888.OF"), ("daily", CODE)):
        with pytest.raises(ValueError):
            source.query(name, symbol, DAYS)


@pytest.mark.parametrize("bad", ["nan", -1, 0, False, float("inf"), None])
def test_invalid_levels(bad):
    req = source.query("fund_share", CODE, DAYS)
    doc = dict(code=0, data=dict(has_more=False, fields=req["fields"], items=[[CODE, "20261218", bad]]))
    with pytest.raises(ValueError):
        source.parse(doc, req, DAYS)


@pytest.mark.parametrize("bad", ["symbol", "date", "duplicate", "has_more", "missing"])
def test_reject_partial_or_foreign_documents(bad):
    req = source.query("fund_nav", CODE, DAYS)
    row = [CODE, "20261218", "20261218", 1.0, 2.0, 2.0]
    body = dict(has_more=False, fields=req["fields"], items=[row])
    assert source.parse(dict(code=0, data=body), req, DAYS)[DAYS[-1]]["unit_nav"] == 1
    if bad == "symbol":
        row[0] = source.ETFS[1]
    elif bad == "date":
        row[2] = "20261217"
    elif bad == "duplicate":
        body["items"].append(row)
    elif bad == "has_more":
        body["has_more"] = True
    else:
        body["items"] = []
    with pytest.raises(ValueError):
        source.parse(dict(code=0, data=body), req, DAYS)


@pytest.fixture
def provider(monkeypatch):
    clock, receipts, calls = [AT], {}, []
    monkeypatch.setattr(source, "now", lambda: clock[0])
    monkeypatch.setattr(source.chip, "_owner", lambda: "owner")
    token = SimpleNamespace(get_secret_value=lambda: "fixture")
    cfg = SimpleNamespace(tushare_api_url=source.chip.URL, tushare_token=token)
    monkeypatch.setattr(source.chip, "get_settings", lambda: cfg)
    monkeypatch.setattr(source, "grant_at", lambda *_: GRANT)
    monkeypatch.setattr(source, "required_session", lambda at: at.date().isoformat())
    monkeypatch.setattr(source, "original", lambda *_: dict(benchmark="sample"))
    monkeypatch.setattr(source, "receipt", receipts.__getitem__)

    def query(**kwargs):
        calls.append(kwargs["recheck_since"])
        item = dict(sha256="a" * 64, received_at=clock[0].isoformat())
        receipts[digest(item)] = item
        return {}, item

    obj = SimpleNamespace(query=query, source=dict(rate_limit_per_minute=100, retention_days=365))
    return obj, clock, calls


def test_daily_register_reuses_today_and_refreshes_next_day(provider, tmp_path, historical_tushare):
    client, clock, calls = provider
    request = source.query("fund_basic", CODE, DAYS)
    deadline = AT + timedelta(hours=6)
    first = source.acquire(CTX, request, client, deadline, home=tmp_path)
    assert source.acquire(CTX, request, client, deadline, home=tmp_path) == first
    clock[0] = AT + timedelta(days=3)
    later = dict(CTX, days=DAYS[1:] + ["2026-12-21"])
    next_row = source.acquire(later, request, client, clock[0] + timedelta(hours=6), home=tmp_path)
    assert next_row[1]["receipt"] != first[1]["receipt"] and calls == [AT, clock[0]]
    assert source.load(CTX, request, clock[0], home=tmp_path) == first
    with pytest.raises(ValueError, match="LATE"):
        source.load(later, request, AT, home=tmp_path)


def test_before_request_timeout_does_not_consume_retry(provider, tmp_path, monkeypatch, historical_tushare):
    client, clock, calls = provider
    req = source.query("fund_basic", CODE, DAYS)
    monkeypatch.setattr(source, "grant_at", lambda *_: clock.__setitem__(0, AT + timedelta(seconds=46)) or GRANT)
    with pytest.raises(Deferred, match="LATE") as wait:
        source.acquire(CTX, req, client, AT + timedelta(hours=1), home=tmp_path,
                       start_before=AT + timedelta(seconds=45))
    assert wait.value.attempts == 0 and datetime.fromisoformat(wait.value.retry_at) > clock[0]
    assert not calls and not (tmp_path / "attempts").exists()


def test_cooling_period_does_not_consume_retries(provider, tmp_path, historical_tushare):
    client, clock, calls = provider
    key = digest(["index_daily", GRANT["version"]])
    save(Proofs(tmp_path).path("throttle", key), dict(key=key, reason="RATE_LIMITED",
         retry_at=(AT + timedelta(minutes=5)).isoformat()))
    with pytest.raises(Deferred, match="RATE_LIMITED"):
        source.acquire(CTX, source.query("fund_basic", CODE, DAYS), client, AT + timedelta(hours=1), home=tmp_path)
    assert not calls and not (tmp_path / "attempts").exists()


@pytest.fixture
def collector(monkeypatch):
    clock, done = [AT], set()
    monkeypatch.setattr(patrol, "now", lambda: clock[0])
    monkeypatch.setattr(source, "grant_at", lambda *_: dict(GRANT, apis=["fund_nav"]))
    monkeypatch.setattr(source, "load", lambda ctx, req, *a, **kw: digest(req) in done)
    monkeypatch.setattr(source, "pending", lambda *a, **kw: None)
    monkeypatch.setattr(source, "SeriesProvider", type("Client", (), dict(count=0, supported=set(GRANT["apis"]))))
    monkeypatch.setattr(source, "NavProvider", type("Nav", (), dict(count=0, supported={"fund_nav"})))

    def acquire(ctx, req, client, *args, **kwargs):
        done.add(digest(req))
        client.count += 1

    monkeypatch.setattr(source, "acquire", acquire)
    return clock, done


def test_resume_only_nav_and_repeat_without_requests(collector, tmp_path, historical_tushare):
    clock, done = collector
    count, missing, retry = patrol.collect(CTX, AT + timedelta(seconds=45), home=tmp_path)
    assert count == len(done) == 19 and len(missing) == 3 and retry == AT.replace(hour=22, minute=15)
    clock[0] = retry
    assert patrol.collect(CTX, retry + timedelta(seconds=45), home=tmp_path) == (3, {}, None)
    assert patrol.collect(CTX, retry + timedelta(seconds=45), home=tmp_path) == (0, {}, None)


def test_only_ten_stocks_run_without_paid_retries_or_nav_wait(collector, tmp_path, monkeypatch):
    clock, done = collector
    requests = list(rolling.requests(DAYS))
    cached = next(req for req in requests if req["api"] == "fund_daily")
    done.add(digest(cached))
    monkeypatch.setattr(source, "pending", lambda ctx, req, *_args, **_kw:
                        None if req["api"] == "daily" else pytest.fail("停用接口不能排入重试"))
    count, missing, retry = patrol.collect(CTX, AT + timedelta(seconds=45), home=tmp_path)
    assert count == 10 and retry is None and len(missing) == 11
    assert set(missing.values()) == {"PAID_API_DISABLED"}
    assert done == {digest(req) for req in requests if req["api"] == "daily"} | {digest(cached)}
    clock[0] = AT.replace(hour=23)
    assert patrol.collect(CTX, clock[0] + timedelta(seconds=45), home=tmp_path) == (0, missing, None)


def test_disabled_direct_rolling_request_never_records_an_attempt(provider, tmp_path):
    client, _, calls = provider
    with pytest.raises(ValueError, match="PAID_API_DISABLED"):
        source.acquire(CTX, source.query("fund_basic", CODE, DAYS), client, AT + timedelta(hours=1), home=tmp_path)
    assert not calls and not (tmp_path / "attempts").exists() and not (tmp_path / "captured").exists()


def test_daily_quota_exhaustion_only_checks_once_and_waits_for_reset(collector, tmp_path, monkeypatch):
    calls = []

    def exhausted(ctx, req, client, *args, **kwargs):
        calls.append(req["api"])
        raise patrol.tushare_access.TushareAccessDenied("FREE_DAILY_LIMIT")

    monkeypatch.setattr(source, "acquire", exhausted)
    count, pending, retry = patrol.collect(CTX, AT + timedelta(seconds=45), home=tmp_path)
    assert calls == ["daily"] and count == 0 and retry == AT.replace(hour=0) + timedelta(days=1)
    assert list(pending.values()).count("FREE_DAILY_LIMIT") == 10
    assert list(pending.values()).count("PAID_API_DISABLED") == 12


@pytest.mark.parametrize("reason", ["NETWORK_ERROR", "RATE_LIMITED"])
def test_history_does_not_starve_other_symbols(collector, tmp_path, monkeypatch, reason, historical_tushare):
    def pending(ctx, req, at, **kwargs):
        if req["api"] == "fund_share" and req["params"]["ts_code"] == CODE:
            raise Deferred(dict(reason=reason, retry_at=None, attempts=2))

    monkeypatch.setattr(source, "pending", pending)
    count, pending, _ = patrol.collect(CTX, AT + timedelta(seconds=20), home=tmp_path)
    assert count == 18 and pending["fund_share/" + CODE] == reason


def test_network_outage_stops_current_pass(collector, tmp_path, monkeypatch):
    calls = []

    def down(*args, **kwargs):
        calls.append(1)
        raise Deferred(dict(reason="NETWORK_ERROR", retry_at=None, attempts=2))

    monkeypatch.setattr(source, "acquire", down)
    _, _, retry = patrol.collect(CTX, AT + timedelta(seconds=20), home=tmp_path)
    assert len(calls) == 1 and retry == AT + timedelta(minutes=30)


def test_after_close_does_not_replace_primary_status(monkeypatch):
    monkeypatch.setattr(patrol, "now", lambda: AT)
    state = dict(status="REVIEW", through=DAYS[-1], checked=19, expected=22, requests=0,
                 retry_at=(AT + timedelta(minutes=5)).isoformat())
    monkeypatch.setattr(patrol, "run", lambda **kw: state)
    for status in ("COMPLETE", "WAITING_RETRY", "REVIEW", "OUTSIDE_WINDOW", "NO_POSITION"):
        primary = dict(status=status, next_check_at=(AT + timedelta(minutes=15)).isoformat())
        patrol.after_close(primary, AT)
        assert primary["status"] == status and ("rolling" in primary) == (status != "NO_POSITION")
        if status != "NO_POSITION":
            assert primary["next_check_at"] == state["retry_at"]
    primary = dict(status="WAITING_RETRY", next_check_at=(AT + timedelta(seconds=30)).isoformat())
    patrol.after_close(primary, AT)
    assert "rolling" not in primary


def test_inconsistent_window_is_not_overwritten(tmp_path):
    path = tmp_path / "record.json"
    prior = dict(overlap_checks={"a": ["18"]}, scope="same")
    save(path, prior)
    assert rolling._confirmed(path, dict(prior, overlap_checks={"a": ["17", "18"]})) == prior
    with pytest.raises(ValueError):
        rolling._confirmed(path, dict(prior, overlap_checks={"a": []}))
    with pytest.raises(ValueError):
        rolling._confirmed(path, dict(prior, scope="later"))


def test_weekday_plan_and_strict_market_cutoff(monkeypatch):
    at = scope.FIRST + timedelta(days=1)
    plan = dict(generation_policy="CN_NAV_NEXT_VALUATION_MIDNIGHT_V1", base_nav_date="2026-12-21",
                calendar_version="v", window_open_at="2026-12-21T00:00:00+08:00")
    monkeypatch.setattr(scope, "planned_window", lambda _: plan)
    monkeypatch.setattr(scope.quotes, "required_session", lambda _: DAYS[-1])
    assert scope.trading_day(plan, at) == DAYS[-1]
    with pytest.raises(ValueError):
        scope.trading_day(dict(plan, base_nav_date=DAYS[-1]), at)
    monkeypatch.setattr(scope.quotes, "required_session", lambda _: "2026-12-21")
    with pytest.raises(ValueError):
        scope.trading_day(plan, at)


def test_no_old_window_or_wrong_owner(monkeypatch, tmp_path):
    assert "rolling" in local.sections_for("analysis_flows")
    with pytest.raises(ValueError, match="LATE"):
        rolling.daily_view(tmp_path, AT, AT)
    monkeypatch.setattr(rolling, "read", lambda _: {})
    monkeypatch.setattr(source, "context", lambda _: CTX)
    monkeypatch.setattr(prep, "scope_of", lambda _: SimpleNamespace(fund_code="008888", owner_hash="different"))
    with pytest.raises(ValueError, match="WRONG_BASIS"):
        rolling.daily_view(tmp_path, scope.FIRST, scope.FIRST)


def test_industry_comparison_keeps_only_coverage_and_versions(monkeypatch, tmp_path):
    days = [date.fromisoformat(d) for d in DAYS]
    monkeypatch.setattr(watch, "calendar", lambda: (days, "v"))
    for day in (17, 18):
        path = tmp_path / f"daily-prediction-202612{day}-fund-008888/worker-evidence/008888/observations/discovery.json"
        path.parent.mkdir(parents=True)
        path.touch()

    def snapshot(path, day, *args):
        return {DAYS[1]: (day.day, 0), DAYS[2]: (123456789, 3)}, str(day)

    monkeypatch.setattr(watch, "_snapshot", snapshot)
    result = watch.audit(CTX, AT, root=tmp_path)
    assert result["overlap"] == 2 and result["revised"] == [DAYS[1]]
    assert DAYS[1] in result["missing_5"] and DAYS[2] not in result["missing_5"]
    assert "123456789" not in str(result) and not result["evidence_eligible"] and result["industry_flow"] is None
