"""008888 免费净值读回和预检。只用内存替身，不接生产库或外部来源。"""

from contextlib import nullcontext
from datetime import date, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import MagicMock
from uuid import uuid4

import pytest
from app.services import fund_008888_eid as eid
from app.services import fund_008888_preflight as pre
from app.services import fund_ready_account_rating as ratings
from app.services import market_revisions as revisions
from app.services import simulation_dividend_eid as interval
from app.services import simulation_market as market

from test_fund_008888_preflight import case as case

DAY = date(2026, 12, 24)
OPEN, LIMIT = pre.close.bounds(DAY)
AT = OPEN + timedelta(hours=6)
TS = market.TUSHARE_SOURCE_CODE
_market = pre._market


def _source():
    return SimpleNamespace(source_code=eid.SOURCE, source_id=uuid4(), enabled=True,
                           authorized_api_names=["fund_nav", "fund_div"], retention_days=365,
                           authorization_verified_at=OPEN - timedelta(hours=1))


def _nav(source, **kwargs):
    at = AT - timedelta(minutes=20)
    args = dict(fund_code="008888", nav_date=DAY, source_id=source.source_id, content_hash="a" * 64,
                unit_nav=Decimal("1.2500"), accumulated_nav=Decimal("1.2800"), ann_date=None,
                created_at=at, updated_at=at, source_published_at=at)
    return SimpleNamespace(**(args | kwargs))


def test_identical_values_prefer_disclosure_conflicts_fail_closed():
    source = _source()
    official = (_nav(source), source.source_code)
    original = (_nav(source, content_hash="b" * 64), TS)
    assert market.merge_nav_sources([original, official]) == [official]
    assert market.merge_nav_sources([official, original]) == [official]
    for field in ("unit_nav", "accumulated_nav"):
        changed = (_nav(source, **{field: Decimal("1.2501")}), TS)
        with pytest.raises(ValueError, match="CONFLICT"):
            market.merge_nav_sources([changed, official])
    with pytest.raises(ValueError, match="SHARE_MISMATCH"):
        market.merge_nav_sources([(_nav(source, fund_code="002112"), source.source_code)])


@pytest.mark.parametrize("edit", [
    {"fund_code": "002112"}, {"source_id": uuid4()}, {"source_published_at": None},
    {"source_published_at": AT + timedelta(seconds=1)}, {"source_published_at": OPEN - timedelta(hours=2)},
    {"created_at": AT + timedelta(seconds=1)}, {"updated_at": AT + timedelta(seconds=1)},
    {"accumulated_nav": None}, {"ann_date": DAY + timedelta(days=1)},
])
def test_eid_visibility_rejects_ineligible_row(edit):
    source = _source()
    assert market._eid_visible(_nav(source), source, AT)
    assert not market._eid_visible(_nav(source, **edit), source, AT)
    assert not market._eid_visible(_nav(source), source, AT + timedelta(days=365))


def test_market_reads_eid_without_claiming_dividend_coverage(monkeypatch):
    source = _source()
    fund = SimpleNamespace(fund_code="008888", data_source=eid.SOURCE, fund_name="008888", unit_nav=Decimal("1.25"))
    assert market.unsupported_reason(fund)
    session = MagicMock()
    ts_id = uuid4()
    session.scalar.side_effect = [ts_id, source]
    registry, candidates, state = MagicMock(), MagicMock(), MagicMock()
    registry.all.return_value = [(TS, ts_id)]
    candidates.all.return_value = [(_nav(source), source.source_code)]
    state.mappings.return_value.first.return_value = dict(status="FAILED", message="未核", dividends_verified_at=None)
    session.execute.side_effect = [registry, candidates, state]
    session.scalars.return_value.all.return_value = []
    monkeypatch.setattr(market, "Session", lambda *_: nullcontext(session))
    monkeypatch.setattr(market, "get_engine", lambda: None)
    monkeypatch.setattr(market, "observe_market_connection", lambda *_: None)
    monkeypatch.setattr(market, "get_fund", lambda _: fund)
    monkeypatch.setattr(market, "datetime", SimpleNamespace(now=lambda tz: AT))
    monkeypatch.setattr(eid, "valid", lambda x: x is source)
    view = market.read_market(fund.fund_code, DAY, DAY)
    assert view.supported and view.source == source.source_code and view.navs[0].unit_nav == fund.unit_nav
    assert view.navs[0].announced_on is None and not view.dividends
    assert view.refresh_status == "FAILED" and view.dividend_coverage is None and view.dividends_verified_at is None


def test_revoke_removes_version_without_changing_labels_or_other_funds(monkeypatch):
    source = _source()
    session = MagicMock()
    session.scalar.return_value = source
    session.scalars.return_value = [_nav(source)]
    monkeypatch.setattr(revisions, "Session", lambda *_: nullcontext(session))
    monkeypatch.setattr(interval, "signed_revision", lambda _: "f" * 64)
    monkeypatch.setattr(eid, "valid", lambda item: item.enabled)
    items = [SimpleNamespace(key=key, fund_code=code, kind=kind, start_date=DAY, end_date=DAY)
             for key, code, kind in [("a", "008888", "SIMULATION"), ("b", "008888", "LABEL"),
                                      ("c", "002112", "SIMULATION")]]

    def version():
        rows = [dict(key=q.key, ready=False) for q in items]
        revisions._eid_revisions(None, items, rows, AT)
        assert rows[1:] == [dict(key="b", ready=False), dict(key="c", ready=False)]
        return rows[0]

    first = version()
    assert first["ready"] and first["eid_interval_proof"] == "f" * 64 and first == version()
    monkeypatch.setattr(interval, "signed_revision", lambda _: None)
    assert revisions.revision_of(first) != revisions.revision_of(version())
    assert "eid_interval_proof" not in version()
    first = version()
    session.scalars.return_value = [_nav(source, content_hash="b" * 64)]
    assert revisions.revision_of(first) != revisions.revision_of(version())
    source.enabled = False
    assert version() == dict(key="a", ready=False)


def test_eid_nav_and_dividend_notices_are_not_full_dividend_proof(case, monkeypatch):
    source = _source()
    entry = SimpleNamespace(apis=frozenset(source.authorized_api_names), verified=source.authorization_verified_at,
                            retention=source.retention_days)
    ts = SimpleNamespace(apis=["daily", "fund_nav", "fund_div"], verified=OPEN - timedelta(days=30), retention=365)
    days = [d for d in pre.calendar()[0] if d <= DAY][-6:]
    prior = OPEN - timedelta(days=1)
    rows = [(_nav(source, nav_date=d, created_at=prior, updated_at=prior, source_published_at=prior), TS)
            for d in days[:-1]] + [(_nav(source), eid.SOURCE)]
    snap = pre.nav.Snapshot("008888.OF", {TS: ts, eid.SOURCE: entry}, {eid.SOURCE: source.source_id},
                            rows, (), DAY)
    monkeypatch.setattr(pre, "_session", lambda: nullcontext(SimpleNamespace(get=lambda *a: None)))
    monkeypatch.setattr(pre.nav, "now", lambda: case.at)
    monkeypatch.setattr(ratings, "now", lambda: case.at)
    monkeypatch.setattr(pre.nav, "_snapshot", lambda *a: snap)
    monkeypatch.setattr(eid, "access", lambda *a: True)
    monkeypatch.setattr(pre, "_market", _market)
    case.at = AT
    report = case.inspect()
    assert not report["tushare"]["fund_nav"] and not report["tushare"]["fund_div"]
    assert report["eid"] == dict(source=eid.SOURCE, fund_nav=True, fund_div=True)
    assert report["nav"]["verified"] == 6 and report["nav"]["status"] == "LOCAL_EVIDENCE"
    assert datetime.fromisoformat(report["nav"]["evening_check_at"]).hour == 22
    assert report["target_etf"]["fund_code"] == "159995.SZ"
    assert report["target_etf"]["rolling_nav_at"].endswith("T22:15:00+08:00")
    assert report["dividends"]["status"] == "NOT_DUE" and report["dividends"]["last_sync"] is None
    assert report["gaps"] == ["DIVIDEND_COVERAGE_UNVERIFIED"]
    snap.source_ids[eid.SOURCE] = uuid4()
    assert case.inspect()["nav"]["verified"] == 5
    snap.source_ids[eid.SOURCE] = source.source_id
    case.at = OPEN
    assert case.inspect()["nav"]["verified"] == 5
    entry.verified = OPEN + timedelta(minutes=1)
    before = case.inspect()
    assert not before["eid"]["fund_nav"] and not before["eid"]["fund_div"]
    assert set(before["gaps"]) == {"NAV_ACCESS_REQUIRED", "DIVIDEND_ACCESS_REQUIRED"}
    entry.verified = source.authorization_verified_at
    monkeypatch.setattr(eid, "access", lambda *a: False)
    assert not case.inspect()["eid"]["fund_nav"]
