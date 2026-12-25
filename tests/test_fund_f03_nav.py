"""净值分红增量的隔离重演。所有外部响应都是样例，数据库仅使用进程内 SQLite。"""

import json
from contextlib import nullcontext
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from hashlib import sha256
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest
from app.integrations.tushare import TushareFundClient
from app.models.fund import FundDividend, NavDaily, SimulationMarketRefresh
from app.services import fund_exposure_common as common
from app.services import fund_f03_nav as nav
from app.services import fund_f03_nav_source as source
from app.services.fund_f03_nav_source import FIELDS, OFFICIAL, TS, Grant, Pages, SourceIssue
from app.services.official_fund_nav import official_nav_pages
from app.services.tushare_fund_sync import TushareFundSyncService
from sqlalchemy import create_engine, select, text
from sqlalchemy.orm import Session

DAY = date(2026, 12, 15)
PRIOR = DAY - timedelta(days=1)
CUTOFF = datetime.fromisoformat("2026-12-16T00:30:00+08:00")
RECEIVED = CUTOFF + timedelta(minutes=6)
SYMBOL = "002112.OF"
GRANT = Grant(TS, frozenset(("fund_nav", "fund_div")), CUTOFF - timedelta(days=1), 100, 365, "sample")
NAV = {"ts_code": SYMBOL, "nav_date": "20261215", "unit_nav": "1.2", "accum_nav": "1.3"}
DIV = {"ts_code": SYMBOL, "ann_date": "20261211", "ex_date": "20261214", "record_date": "20261214",
       "div_proc": "实施", "pay_date": "20261215", "div_cash": "0.0375"}


@pytest.mark.parametrize("reason", ["RECEIPT_HASH_CHANGED", "BUDGET_EXHAUSTED"])
def test_local_failure_never_becomes_official_format_or_fallback(reason):
    def fail(*args):
        raise ValueError(reason)

    with pytest.raises(ValueError, match=reason):
        source.fetch_nav(SimpleNamespace(get=fail), OFFICIAL, SYMBOL, PRIOR, DAY)
    with pytest.raises(SourceIssue, match="FORMAT_CHANGED"):
        source.fetch_nav(SimpleNamespace(get=lambda *args: b"{}"), OFFICIAL, SYMBOL, PRIOR, DAY)


def ts(api, *rows, **meta):
    fields = FIELDS[api].split(",")
    return json.dumps({"code": 0, "data": {"fields": fields,
                       "items": [[r.get(f) for f in fields] for r in rows], **meta}}).encode()


def official(day=DAY, page=1, count=1, pages=1, **mod):
    item = {"date": str(day), "netvalue": "1.2", "totalnetvalue": "1.3", "fundcode": "002112", **mod}
    return json.dumps({"totalCount": count, "currentPage": page, "totalPage": pages, "dataList": [item]}).encode()


class FixturePages:
    def __init__(self, raws):
        self.raws, self.receipts = iter(raws), []

    def get(self, provider, api, params):
        self.receipts.append(dict(provider=provider, api=api, params=params, received_at=RECEIVED.isoformat()))
        value = next(self.raws)
        if isinstance(value, Exception):
            raise value
        return value


def snapshot(*, symbol=SYMBOL, rows=(), dividends=(), last=PRIOR):
    return nav.Snapshot(symbol, {TS: GRANT}, {TS: uuid4()}, list(rows), tuple(dividends), last)


def old(day, unit=1):
    return SimpleNamespace(nav_date=day, unit_nav=Decimal(unit), accumulated_nav=Decimal(2), content_hash="previous")


def test_isolated_self_check():
    result = nav.self_check()
    assert result["fixture_only"] and result["production_accepted"] == 0
    assert result["samples"]["normal"]["source"] == OFFICIAL
    assert result["samples"]["denied"]["source"] == TS
    assert result["samples"]["truncated"]["primary"] == "TRUNCATED"
    assert result["samples"]["conflict"]["conflicts"] == [str(PRIOR)]


def test_exact_holes_and_overseas_does_not_assume_a_calendar():
    days = tuple(date(2026, 12, n) for n in (10, 11, 14, 15))
    state = snapshot(rows=[(old(d), TS) for d in (days[0], days[2])])
    assert nav._ranges(state, days, days, DAY, overseas=False) == ((days[1], days[1]), (DAY, DAY))
    assert nav._ranges(state, (), (), DAY, overseas=True) == ((DAY, DAY),)
    assert nav._ranges(state, (days[1],), (), DAY, overseas=True) == ((days[1], days[1]), (DAY, DAY))
    assert nav._ranges(snapshot(), days[:3], (), DAY, overseas=True) == (
        (days[0], days[1]), (days[2], days[2]), (DAY, DAY))


@pytest.mark.parametrize("code", ["002112", "008888", "017437"])
def test_three_year_rating_includes_first_month_end_even_for_a_mid_month_run(tmp_path, monkeypatch, code):
    from app.services.fund_f03_rating import plan_rating

    days, calendar_hash = nav.calendar()
    original = date(2023, 11, 30)
    through = date(2026, 11, 30)
    calendar = tuple(d for d in days if original <= d <= through)
    plan = plan_rating(code, CUTOFF.date(), month_end=through, sessions=calendar,
                       available={"nav": calendar[1:]})
    assert plan["missing_dates"]["nav"] == [str(original)]
    monkeypatch.setattr(nav, "now", lambda: RECEIVED)
    monkeypatch.setattr(nav, "validate_registered_codes", lambda values: list(values))
    connection = SimpleNamespace(scalar=lambda *a: True, execute=lambda *a: None)
    monkeypatch.setattr(nav, "get_engine", lambda: SimpleNamespace(connect=lambda: nullcontext(connection)))

    def visit(engine, fund, cutoff, pages, required, sessions, version, checked):
        assert fund == code and original in required and version == calendar_hash
        return {"fund_code": code, "status": "SUCCEEDED"}

    monkeypatch.setattr(nav, "_run_one", visit)
    run = nav.prepare_market([code], directory=tmp_path, cutoff=CUTOFF,
                             required_dates={code: plan["missing_dates"]["nav"]})
    assert run["status"] == "SUCCEEDED"
    with pytest.raises(ValueError, match="OUTSIDE_WINDOW"):
        nav.prepare_market([code], directory=tmp_path, cutoff=CUTOFF, required_dates={code: ["2023-10-31"]})


@pytest.mark.parametrize("change", ["repeat", "changed", "wrong", "early", "share", "empty"])
def test_official_walk_rejects_inconsistent_or_wrong_pages(change):
    second = {"repeat": official(PRIOR, 2, 2, 2), "changed": official(DAY, 2, 3, 2),
              "wrong": official(DAY, 1, 2, 2), "early": official(date(2026, 12, 9), 2, 2, 2),
              "share": official(DAY, 2, 2, 2, fundcode="001412"),
              "empty": b'{"totalCount":2,"currentPage":2,"totalPage":2,"dataList":[]}'}[change]
    raw = iter((official(PRIOR, 1, 2, 2), second))
    with pytest.raises(ValueError):
        official_nav_pages("002112", PRIOR, DAY, lambda args: next(raw))


def test_paginated_vendor_and_dividend_exact_duplicates():
    pages = FixturePages([ts("fund_nav", dict(NAV, nav_date="20261214"), has_more=True, total=2),
                          ts("fund_nav", NAV, has_more=False, total=2)])
    records = source.fetch_nav(pages, TS, SYMBOL, PRIOR, DAY)
    assert [v.nav_date for v in records] == [PRIOR, DAY]
    assert [r["params"]["offset"] for r in pages.receipts] == ["0", "1"]
    dividends, total = source.fetch_dividends(FixturePages([ts("fund_div", DIV, DIV)]), SYMBOL)
    assert total == 2 and len(dividends) == 1
    assert dividends[0].cash_dividend == Decimal("0.0375")


@pytest.mark.parametrize(("raws", "reason"), [
    ([ts("fund_nav", NAV, has_more=True), ts("fund_nav", NAV, has_more=False)], "TRUNCATED"),
    ([ts("fund_nav", NAV, has_more=False, total=2)], "TRUNCATED"),
    ([ts("fund_nav", has_more=True)], "TRUNCATED"),
    ([ts("fund_nav", NAV, has_more="false")], "PAGINATION_UNVERIFIED"),
    ([ts("fund_nav", dict(NAV, ts_code="002112.SH"))], "WRONG_SHARE_OR_DAY"),
    ([ts("fund_nav", dict(NAV, nav_date="20261216"))], "WRONG_SHARE_OR_DAY"),
    ([ts("fund_nav", dict(NAV, unit_nav=0))], "INVALID_NAV"),
    ([ts("fund_nav", dict(NAV, accum_nav=None))], "INVALID_NAV"),
    ([b'{"code":0,"data":{"fields":["ts_code"],"items":[]}}'], "FIELD_MISSING"),
    ([b'{"code":2002,"msg":"token denied"}'], "DENIED"),
    ([b'{"code":2002,"msg":"unknown"}'], "PROVIDER_REJECTED"),
    ([b'{"code":0}'], "FORMAT_CHANGED"),
])
def test_partial_or_wrong_nav_is_never_accepted(raws, reason):
    with pytest.raises(SourceIssue, match=reason):
        source.fetch_nav(FixturePages(raws), TS, SYMBOL, PRIOR, DAY)


@pytest.mark.parametrize(("mod", "reason"), [
    ({"ts_code": "001412.OF"}, "WRONG_SHARE"),
    ({"record_date": None}, "DIVIDEND_INCOMPLETE"),
    ({"pay_date": "20261211"}, "DIVIDEND_INCOMPLETE"),
    ({"div_cash": "0"}, "DIVIDEND_INCOMPLETE"),
    ({"div_cash": "0.02"}, "DIVIDEND_CONFLICT"),
    ({"base_unit": "1"}, "DIVIDEND_CONFLICT"),
    ({"ann_date": "20261210"}, "DIVIDEND_CONFLICT"),
])
def test_no_cross_share_or_partial_dividend_merge(mod, reason):
    with pytest.raises(SourceIssue, match=reason):
        source.fetch_dividends(FixturePages([ts("fund_div", DIV, {**DIV, **mod})]), SYMBOL)


def test_empty_dividend_cannot_erase_established_history():
    old_event = SimpleNamespace(source_event_key="old", content_hash="known")
    pages = FixturePages([ts("fund_div")])
    item, staged, dividends = nav._collect(snapshot(rows=[(old(DAY), TS)], dividends=[old_event]),
                                          pages, (), (DAY,), "002112")
    assert not staged and not dividends and item["status"] == "FAILED"
    assert item["dividends_verified_at"] is None and item["dividend"]["status"] == "DIVIDEND_CONFLICT"


def test_verified_dividend_does_not_hide_existing_conflict():
    state = snapshot(rows=((old(DAY), TS), (old(DAY, 2), OFFICIAL)))
    state.grants[OFFICIAL] = replace(GRANT, source=OFFICIAL)
    item, staged, divs = nav._collect(state, FixturePages([ts("fund_div", DIV)]), (), (DAY,), "002112")
    assert not staged and len(divs) == 1 and item["status"] == "FAILED"
    assert item["nav_conflicts"] == [str(DAY)] and item["nav_dates"] == []


@pytest.fixture
def archive(tmp_path, monkeypatch, historical_tushare):
    monkeypatch.setattr(source, "ROOT", tmp_path)
    monkeypatch.setattr(common, "ROOT", tmp_path)
    monkeypatch.setattr(source, "now", lambda: RECEIVED + timedelta(seconds=2))
    monkeypatch.setattr(nav, "now", lambda: RECEIVED + timedelta(seconds=2))
    calls = []

    def download(grant, api, params):
        calls.append((grant.source, api, params))
        return ts(api, NAV if api == "fund_nav" else DIV), 200, RECEIVED

    return Pages(tmp_path / "requests", CUTOFF, {TS: GRANT}, download, lambda: None), calls


def test_response_immutable_and_not_backdated_on_replay(archive, tmp_path):
    pages, calls = archive
    params = {"ts_code": SYMBOL}
    raw = pages.get(TS, "fund_div", params)
    assert pages.get(TS, "fund_div", params) == raw and len(calls) == 1
    first, second = pages.receipts
    assert second["reused"] and not first["reused"] and second["received_at"] == first["received_at"]
    assert not second["observed_by_cutoff"] and second["sha256"] == sha256(raw).hexdigest()
    (tmp_path / "raw" / (second["sha256"] + ".json")).write_bytes(b"{}")
    with pytest.raises(RuntimeError, match="NAV_RAW_CHANGED"):
        pages.get(TS, "fund_div", params)
    assert len(calls) == 1


def test_no_permission_cannot_reuse_cached_bytes(archive):
    pages, calls = archive
    pages.get(TS, "fund_div", {})
    for grant in (replace(GRANT, apis=frozenset(("fund_nav",))), replace(GRANT, retention=0),
                  replace(GRANT, verified=RECEIVED + timedelta(hours=1))):
        pages.grants[TS] = grant
        with pytest.raises(SourceIssue, match="NO_PERMISSION"):
            pages.get(TS, "fund_div", {})
    assert len(calls) == 1


def test_restart_uses_pinned_original_queries_without_redownload(archive):
    pages, calls = archive
    before = snapshot()
    ranges = nav._plan(pages, before, (PRIOR, DAY), (PRIOR, DAY), DAY, "cal")
    assert ranges == ((PRIOR, DAY),)
    pages.grants[OFFICIAL] = replace(GRANT, source=OFFICIAL, apis=frozenset())
    result, writes, _ = nav._collect(before, pages, ranges, (PRIOR, DAY), "002112")
    assert result["nav_missing"] == [str(PRIOR)] and len(calls) == 2
    before.navs = [(writes[TS][0], TS)]
    pages.receipts = []
    replay = nav._plan(pages, before, (PRIOR, DAY), (PRIOR, DAY), DAY, "cal")
    assert replay == ranges
    again, _, _ = nav._collect(before, pages, replay, (PRIOR, DAY), "002112")
    assert all(r["reused"] for r in again["receipts"]) and len(calls) == 2
    assert again["nav_missing"] == [str(PRIOR)]


def test_provider_client_uses_original_request_with_receipt_and_no_token(historical_tushare_http):
    requests = []

    def respond(request):
        requests.append(json.loads(request.content))
        return httpx.Response(200, content=ts("fund_nav", NAV))

    with TushareFundClient(token="private-fixture", api_url="https://offline.invalid", connect_timeout_seconds=1,
                           read_timeout_seconds=1, max_retries=0, catalog_max_rows_per_query=100,
                           transport=httpx.MockTransport(respond)) as provider:
        service = TushareFundSyncService(provider=provider, engine=create_engine("sqlite://"))
        raw, status, at = service.read_market_page(
            "fund_nav", {"ts_code": SYMBOL}, rate=20, before_request=lambda: None
        )
        assert requests[0]["params"] == {"ts_code": SYMBOL} and requests[0]["fields"] == FIELDS["fund_nav"]
        assert raw == ts("fund_nav", NAV) and status == 200 and at.tzinfo == UTC and b"private-fixture" not in raw
        assert not provider._client.event_hooks["response"] and not provider._client.event_hooks["request"]


def test_transaction_readback_and_reject_changed_baseline(monkeypatch, request):
    engine = create_engine("sqlite://")
    request.addfinalizer(engine.dispose)
    with engine.begin() as db:
        db.execute(text("CREATE TABLE fund_share_class(fund_code TEXT PRIMARY KEY)"))
        db.execute(text("INSERT INTO fund_share_class VALUES ('002112')"))
        for model in (NavDaily, FundDividend, SimulationMarketRefresh):
            model.__table__.create(db)
    state = snapshot()
    pages = FixturePages([SourceIssue("DENIED"), ts("fund_nav", NAV), ts("fund_div", DIV)])
    item, staged, dividends = nav._collect(state, pages, ((DAY, DAY),), (DAY,), "002112")

    def read_back(session, *args):
        return replace(state, navs=[(r, TS) for r in session.scalars(select(NavDaily))],
                       dividends=tuple(session.scalars(select(FundDividend))))

    monkeypatch.setattr(nav, "_snapshot", read_back)
    nav._commit(engine, state, PRIOR, DAY, item, staged, dividends, RECEIVED)
    with Session(engine) as db:
        assert db.scalar(select(NavDaily)).unit_nav == Decimal("1.2")
        assert db.scalar(select(FundDividend)).cash_dividend == Decimal("0.0375")
        assert db.scalar(select(SimulationMarketRefresh)).status == "SUCCEEDED"
    with pytest.raises(RuntimeError, match="NAV_SOURCE_OR_BASELINE_CHANGED"):
        nav._commit(engine, state, PRIOR, DAY, item, staged, dividends, RECEIVED)
