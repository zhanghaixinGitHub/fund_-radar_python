"""停用付费行情时保留已授权的 002112 官网净值。仅使用临时原件、内存 SQLite 及离线传输器。"""

import json
from datetime import timedelta
from hashlib import sha256
from types import SimpleNamespace
from unittest.mock import MagicMock

import httpx
import pytest
from app.integrations import tushare_access
from app.models.fund import NavDaily, SimulationMarketRefresh
from app.services import fund_daily_nav as daily
from app.services import fund_f03_nav as nav
from app.services import fund_f03_nav_source as source
from app.services import official_fund_nav as publisher
from app.services import simulation_dividend_coverage as coverage
from app.services import simulation_market as market
from app.services import simulation_recovery as worker
from app.services import simulation_recovery_market as recovery
from app.services.fund_daily_supplements import DailySupplements
from app.services.fund_exposure_common import read
from app.services.fund_f03_nav_source import OFFICIAL, PAID_DISABLED
from sqlalchemy import select
from sqlalchemy.orm import Session

from test_simulation_recovery import system as system
from test_simulation_recovery_market import AT, DAY, FIRST, GRANT, _sync
from test_simulation_recovery_market import offline_market as offline_market


@pytest.fixture
def offline(offline_market):
    """复用隔离行情库与合成回包，保留本次正式的免费接口策略。"""
    return offline_market


def _forbidden(*args, **kwargs):
    pytest.fail("不得创建付费客户端、读取密钥或访问供应商")


def _due(result, minutes=30):
    row = dict(result=result, attempts=1, required=[], slot=worker._slot(AT), at=AT.isoformat())
    return worker._due(row, AT + timedelta(minutes=minutes), [])


def test_scheduled_prepare_records_real_gaps_and_does_not_write_disabled_history(offline, monkeypatch, tmp_path):
    monkeypatch.setattr(nav, "calendar", recovery.calendar)
    monkeypatch.setattr(nav, "Transport", recovery.Transport)
    result = nav.prepare_market(["008888", "002112"], directory=tmp_path, cutoff=AT)
    rows = {row["fund_code"]: row for row in result["items"]}
    assert result["status"] == "PARTIAL_SUCCESS"
    assert rows["002112"]["source"] == OFFICIAL and not rows["002112"]["nav_missing"]
    assert rows["008888"]["nav_missing"] == [str(FIRST), str(DAY)]
    assert all(r["read_back_at"] and r["dividend"]["status"] == PAID_DISABLED for r in rows.values())
    assert [c[:2] for c in offline.calls] == [(OFFICIAL, "fund_nav")]
    with Session(offline.db) as session:
        assert session.get(SimulationMarketRefresh, "008888") is None
        assert session.get(SimulationMarketRefresh, "002112").dividends_verified_at is None


def test_recovery_does_not_reopen_blocked_dividend_queries_on_restart(system, monkeypatch, tmp_path):
    clock, calls, sync = system
    monkeypatch.setattr(coverage, "reconcile", _forbidden)
    monkeypatch.setattr(recovery, "sync_one", sync)
    worker.run_cycle(tmp_path, notify=_forbidden)
    clock[0] += timedelta(minutes=31)
    report = worker.run_cycle(tmp_path, notify=_forbidden)
    assert len(calls) == 2 and report["cycle"]["network_requests"] == 0
    assert report["pending_breakdown"]["dividend"] == 1 and not report["market"]["interval_verified"]


def test_official_writes_once_without_advancing_dividends(offline):
    old = AT - timedelta(days=2)
    with Session(offline.db) as session, session.begin():
        session.add(SimulationMarketRefresh(fund_code="002112", attempted_at=old, status="SUCCEEDED",
                                            dividends_verified_at=old))
    result = _sync("002112")
    assert result["status"] == "PARTIAL" and result["nav_status"] == "SUCCEEDED"
    assert result["dividend_status"] == PAID_DISABLED and result["dividend_checked_at"] is None
    assert result["dividends_verified_at"] == old.isoformat()
    assert result["network_requests"] == 1 and result["written_dates"] == [str(FIRST), str(DAY)]
    assert [row[:2] for row in offline.calls] == [(OFFICIAL, "fund_nav")]
    assert not _due(result) and _due(result, 9 * 60)
    repeat = _sync("002112")
    assert repeat["network_requests"] == 0 and repeat["read_back_dates"] == result["written_dates"]
    assert repeat["written_dates"] == [] and repeat["dividends_verified_at"] == old.isoformat()
    with Session(offline.db) as session:
        assert len(session.scalars(select(NavDaily)).all()) == 2


@pytest.mark.parametrize("scenario", ["empty", "denied"])
def test_unpublished_or_unavailable_official_source_retries_without_paid_fallback(offline, scenario):
    if scenario == "empty":
        offline.days = []
    else:
        offline.official = None
    result = _sync("002112")
    assert not result["written_dates"] and result["dividends_verified_at"] is None
    assert result["nav_status"] == ("WAITING" if scenario == "empty" else "FAILED")
    assert len(offline.calls) == 1 and offline.calls[0][0] == OFFICIAL
    assert not _due(result, 29) and _due(result)


@pytest.mark.parametrize("code", ["008888", "017437"])
def test_disabled_only_does_not_replace_historical_refresh_or_retry(offline, code):
    old = AT - timedelta(days=2)
    with Session(offline.db) as session, session.begin():
        session.add(SimulationMarketRefresh(fund_code=code, status="SUCCEEDED", attempted_at=old,
                                            dividends_verified_at=old, message="prior"))
    result = _sync(code)
    assert result["nav_status"] == result["dividend_status"] == result["status"] == PAID_DISABLED
    assert result["network_requests"] == 0 and not offline.calls and not _due(result)
    with Session(offline.db) as session:
        entry = session.get(SimulationMarketRefresh, code)
        assert (entry.status, entry.message, entry.dividends_verified_at) == ("SUCCEEDED", "prior", old)


def test_verified_historical_receipts_are_still_read_but_new_queries_are_blocked(offline, monkeypatch):
    with monkeypatch.context() as previous:
        previous.setattr(tushare_access, "is_free", lambda api: True)
        earlier = _sync()
    assert earlier["network_requests"] == 2
    offline.calls.clear()
    replay = _sync()
    assert replay["network_requests"] == 0 and not offline.calls
    assert replay["dividend_status"] == "EMPTY_UNRESOLVED" and replay["dividends_verified_at"] is None
    assert replay["receipts"] == earlier["receipts"][-1:]
    assert _sync(at=AT + timedelta(seconds=2))["dividend_status"] == PAID_DISABLED
    assert not offline.calls


@pytest.mark.parametrize("api", ["fund_nav", "fund_div"])
def test_transport_also_refuses_direct_paid_calls(api, monkeypatch):
    monkeypatch.setattr(source, "TushareFundSyncService", _forbidden)
    with pytest.raises(source.SourceIssue, match=PAID_DISABLED):
        source.Transport(lambda: None)(GRANT, api, {})


@pytest.mark.parametrize("code", ["002112", "008888"])
def test_market_refresh_keeps_official_source_independent_of_paid_service(monkeypatch, code):
    session = MagicMock()
    session.__enter__.return_value = session
    session.execute.return_value.scalar.return_value = None
    session.scalar.side_effect = [code + ".OF", DAY]
    monkeypatch.setattr(market, "Session", lambda engine: session)
    monkeypatch.setattr(market, "get_engine", lambda: None)
    monkeypatch.setattr(market, "TushareFundSyncService", _forbidden)
    sync = MagicMock(return_value=dict(fetched_count=1))
    monkeypatch.setattr(market, "sync_official_nav", sync)
    market._refresh_one(code)
    if code == "002112":
        assert sync.call_count == 1 and sync.call_args.args[:2] == (code, DAY - timedelta(days=7))
        assert "付费分红接口已停用" in session.execute.call_args.args[1]["message"]
        assert all("dividends_verified_at" not in str(c.args[0]) for c in session.execute.call_args_list)
    else:
        sync.assert_not_called()
        session.execute.assert_not_called()


@pytest.mark.parametrize("code,rows,expected", [
    ("002112", 1, "AVAILABLE"), ("002112", 0, "WAITING_NAV"), ("008888", 1, PAID_DISABLED),
])
def test_exact_day_missing_nav_never_reads_paid_configuration(monkeypatch, tmp_path, code, rows, expected):
    empty = daily.nav_identity([], DAY)
    identities = iter((empty, "official" if rows else empty))
    monkeypatch.setattr(daily, "current_nav_identity", lambda *_: next(identities))
    monkeypatch.setattr(daily, "get_settings", _forbidden)
    sync = MagicMock(return_value=dict(fund_code=code, source=OFFICIAL, receipt_sha256="a" * 64,
                                      fetched_count=rows, latest_nav_date=DAY if rows else None))
    monkeypatch.setattr(daily, "sync_official_nav", sync)
    result = daily.refresh_missing_nav(code, DAY, tmp_path, service_factory=_forbidden)
    assert result["status"] == expected and result == read(tmp_path / "receipt.json")
    if code == "002112":
        sync.assert_called_once_with(code, DAY, DAY)
        assert result["source"] == OFFICIAL and result["receipts"][0]["sha256"] == "a" * 64
    else:
        sync.assert_not_called()


def test_daily_supplement_reports_the_actual_source():
    supplement = object.__new__(DailySupplements)
    supplement.started = AT
    supplement.requests = {}
    prior = dict(status="AVAILABLE", source=OFFICIAL, nav_input_hash="a" * 64, base_nav_date=str(DAY),
                 attempted_at=AT.isoformat())
    item = supplement.nav("002112", str(DAY), {"base_nav_refresh": prior})
    assert item["attempted_source"] == OFFICIAL and item["status"] == "NEW_VERIFIED"


@pytest.mark.parametrize("scenario,reason", [
    ("complete", None), ("duplicate", "OFFICIAL_NAV_INCOMPLETE"), ("truncated", "OFFICIAL_NAV_INCOMPLETE"),
    ("revoked", "OFFICIAL_NAV_GRANT_CHANGED"), ("tampered", "OFFICIAL_NAV_RECEIPT_CHANGED"),
])
def test_official_backfill_verifies_every_page_before_one_commit(monkeypatch, scenario, reason):
    start = DAY - timedelta(days=100)
    rows = [dict(date=str(start + timedelta(days=i)), fundcode="002112", netvalue="1.2", totalnetvalue="1.3")
            for i in range(101)]
    calls, receipts = [], []
    session = MagicMock()
    session.__enter__.return_value = session
    session.scalar.return_value = None
    grant = ("official", 30, 365, AT, ("fund_nav",))
    revised = ("revoked", *grant[1:]) if scenario == "revoked" else grant
    guard = MagicMock(side_effect=[grant, revised, grant])
    monkeypatch.setattr(publisher, "get_engine", lambda: None)
    monkeypatch.setattr(publisher, "Session", lambda _: session)
    monkeypatch.setattr(publisher, "_official_grant", guard)
    monkeypatch.setattr(publisher, "time", SimpleNamespace(monotonic=lambda: 1, sleep=MagicMock()))
    commit = MagicMock(return_value=SimpleNamespace(created_count=101, updated_count=0, skipped_count=0))
    monkeypatch.setattr(publisher, "upsert_nav_daily_batch", commit)

    def reply(request):
        calls.append(dict(request.url.params))
        page = len(calls)
        items = rows[:100] if page == 1 else rows[100:]
        if page == 2 and scenario in {"duplicate", "truncated"}:
            items = rows[:1] if scenario == "duplicate" else []
        raw = json.dumps(dict(currentPage=page, totalPage=2, totalCount=101, dataList=items)).encode()
        receipts.append(sha256(raw).hexdigest())
        return httpx.Response(200, content=raw)

    def fetch(http, url, *, params, reuse):
        assert not reuse
        raw = http.get(url, params=params).content
        return raw, {"sha256": "0" * 64 if scenario == "tampered" and len(calls) == 2 else receipts[-1]}

    monkeypatch.setattr(publisher, "client", lambda: httpx.Client(transport=httpx.MockTransport(reply)))
    monkeypatch.setattr(publisher, "fetch", fetch)
    assert publisher.sync_official_nav("008888", start, DAY) is None and not calls
    if reason:
        with pytest.raises((RuntimeError, ValueError, PermissionError), match=reason):
            publisher.sync_official_nav("002112", start, DAY)
        commit.assert_not_called()
    else:
        result = publisher.sync_official_nav("002112", start, DAY)
        assert result["latest_nav_date"] == DAY and result["page_sha256s"] == receipts
        assert result["receipt_sha256"] is None and result["fetched_count"] == 101
        commit.assert_called_once()
        assert len({r.nav_date for r in commit.call_args.kwargs["records"]}) == 101
        guard.assert_called_with(session, lock=True)
    assert [query["pages"] for query in calls] == (["1-100"] if scenario == "revoked" else ["1-100", "2-100"])
    assert all(q["from"] == str(start) and q["to"] == str(DAY) and q["fundcode"] == "002112" for q in calls)
