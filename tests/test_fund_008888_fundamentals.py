"""经营维护和每日读取之间的隔离验证。全部使用临时目录、样例和固定本地时间。"""

import json
from copy import deepcopy
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest
from app.services import fund_008888_fundamentals as work
from app.services import fund_008888_fundamentals_view as view
from app.services import fund_008888_notice_watch as notices
from app.services import fund_008888_operations_watch as business
from app.services import fund_008888_sequences as market
from app.services import fund_f03_preparation as prep
from app.services.direction_1d_protocol import ZONE, digest
from app.services.fund_exposure_common import read

AT = datetime(2026, 12, 20, 0, 30, tzinfo=ZONE)
DATES = ["2026-12-17", "2026-12-18"]
SYM = "688001.SH"


@pytest.fixture
def case(tmp_path, monkeypatch):
    ctx = dict(owner_hash="owner", fund_code="008888", days=DATES.copy(), purpose="ROLLING_RESEARCH_ONLY",
               weights={SYM: "10"}, roster=dict(as_of="2026-09-30", reports={"id": 1}))
    window = dict(scope=digest(ctx), days=DATES.copy(), available_at=(AT - timedelta(hours=2)).isoformat(),
                  formal=False, status="REVIEW")
    flows = dict(operatingCashflow=dict(current_cny="-3", previous_cny="1"),
                 netProfit=dict(current_cny="2", previous_cny="1"), salesCash=dict(yoy_pct=None))
    ytd = dict(end="2026-09-30", flows=flows)
    company = dict(name="甲", weight_pct="10", ytd=ytd, quarter=ytd, balance={})
    facts = dict(details=dict(stocks={SYM: company}, events=[]), brief=dict(events=[]), gaps=[], sources={})
    price = dict(code=SYM, name="甲", weight_pct="10", ytd_cny="2", prior_ytd_cny="1", cash_cny="-3")
    value = dict(details=dict(stocks=[price]), brief=dict(holdings_at="2026-09-30"), gaps=[], sources={})
    signals = dict(status="NO_MATCH_IN_SAMPLE", candidates=[], evidence_eligible=False, gaps=[])
    monkeypatch.setattr(work.source, "context", lambda at: ctx)
    monkeypatch.setattr(work, "check_storage", lambda: AT)
    monkeypatch.setattr(work.valuation, "analyze", lambda *a, **kw: deepcopy(value))
    monkeypatch.setattr(business, "analyze", lambda *a, **kw: deepcopy(facts))
    monkeypatch.setattr(notices, "scan", lambda *a, **kw: deepcopy(signals))
    return SimpleNamespace(ctx=ctx, window=window, value=value, facts=facts, signals=signals, home=tmp_path / "proof")


def test_partial_not_signed_and_no_duplicate_writes(case):
    s = case
    for instant in (AT, AT + timedelta(minutes=20)):
        result = work.maintain(s.ctx, s.window, home=s.home, clock=lambda instant=instant: instant)
        assert result["status"] == "REVIEW" and result["quarters"] == result["price_count"] == 1
        assert not result["formal"]
        current = read(s.home / "state.json")
        assert current["checked_at"] == AT.isoformat()
    for kind in ("valuation", "operations", "versions", "notices"):
        assert len(list((s.home / kind).glob("*.json"))) == 1
    assert "待核" in (s.home / "summary.md").read_text(encoding="utf8")


def test_next_price_does_not_duplicate_unchanged_reports(case):
    s = case
    work.maintain(s.ctx, s.window, home=s.home, clock=lambda: AT)
    s.ctx["days"] = [DATES[-1], "2026-12-21"]
    s.window.update(scope=digest(s.ctx), days=s.ctx["days"])
    s.value["details"]["stocks"][0].update(close="4")
    work.maintain(s.ctx, s.window, home=s.home, clock=lambda: AT + timedelta(days=2))
    assert len(list((s.home / "days").glob("*.json"))) == 2
    assert len(list((s.home / "operations").glob("*.json"))) == 1
    assert len(list((s.home / "valuation").glob("*.json"))) == 2


@pytest.mark.parametrize("field", ["cash_cny", "weight_pct", "ytd_cny", "prior_ytd_cny", "name"])
def test_disagreements_cannot_be_explained_away(case, field):
    s = case
    s.value["details"]["stocks"][0][field] = "123"
    info, value, facts = work.calculate(s.ctx, s.window, AT)
    assert info["price_count"] == info["statements"] == 0
    assert all(x["gaps"] and not x["brief"] for x in (value, facts))


def test_no_valuation_keeps_company_data(case, monkeypatch):
    def fail(*args, **kwargs):
        raise ValueError("sensitive")

    monkeypatch.setattr(work.valuation, "analyze", fail)
    info, v, f = work.calculate(case.ctx, case.window, AT)
    assert info["price_count"] == 0 and info["statements"] == 1
    assert "sensitive" not in str((v, f))


def test_revisions_are_leads_only_and_block_affected_inputs(case, monkeypatch):
    s = case
    s.signals.update(status="REVIEW_REQUIRED", candidates=[
        dict(category=kind, code=SYM, id="same") for kind in ("REPORT_REVISION", "ORDER_REVISION")])
    seen = []

    def inspect(*a, **kwargs):
        seen.append(kwargs)
        return work._unavailable("待核")

    monkeypatch.setattr(work.valuation, "analyze", inspect)
    monkeypatch.setattr(business, "analyze", inspect)
    info, value, facts = work.calculate(s.ctx, s.window, AT)
    assert info["notice_count"] == 1 and all(k["pending_reports"] == {SYM} for k in seen)
    assert seen[0]["pending_orders"] == {SYM} and not info["formal"]
    assert "same" not in str(view.compact(info, value, facts))


def test_future_and_calendar_changes_refused(case):
    with pytest.raises(ValueError):
        work.calculate(case.ctx, case.window, AT - timedelta(days=1))
    case.ctx["owner_hash"] = "another"
    with pytest.raises(ValueError):
        work.calculate(case.ctx, case.window, AT)


def test_no_write_when_owner_changed_midcheck(case, monkeypatch):
    monkeypatch.setattr(work.source, "context", lambda _: dict(case.ctx, owner_hash="new"))
    with pytest.raises(ValueError):
        work.maintain(case.ctx, case.window, home=case.home, clock=lambda: AT)
    assert not list(case.home.rglob("*.json"))


def test_incoming_storage_fault_propagates(case, monkeypatch):
    def fail(*a, **kw):
        raise OSError("storage")

    monkeypatch.setattr(work.valuation, "analyze", fail)
    with pytest.raises(OSError):
        work.maintain(case.ctx, case.window, home=case.home, clock=lambda: AT)


def test_read_only_uses_cutoff_and_never_the_live_state(case, monkeypatch):
    from app.services import fund_008888_daily_scope as calendar

    s = case
    monkeypatch.setattr(work, "read", lambda path: {"window": {}} if path.name == "run.json" else pytest.fail())
    monkeypatch.setattr(prep, "scope_of", lambda _: SimpleNamespace(
        fund_code="008888", owner_hash="owner", cutoff=AT.isoformat()))
    monkeypatch.setattr(calendar, "trading_day", lambda *a: DATES[-1])
    monkeypatch.setattr(market, "_holdings", lambda *a: dict(
        reports=s.ctx["roster"]["reports"], top10=[dict(code=SYM, combined_pct="10")]))
    seen = []
    monkeypatch.setattr(work.rolling, "review", lambda ctx, at, **kw: seen.append(at) or s.window)
    result = work.daily_view(s.home, AT, AT + timedelta(minutes=12), home=s.home)
    assert not result["formal"] and seen == [AT] and result["brief"]["reports"] == 1
    assert not s.home.exists() and len(json.dumps(result).encode()) < 4096
    with pytest.raises(ValueError):
        work.daily_view(s.home, AT - timedelta(days=1), AT, home=s.home)
