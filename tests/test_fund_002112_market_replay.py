"""真实空表、同次分红成功、汇总状态失败和复验变更。"""

import json
from contextlib import nullcontext
from datetime import datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace as Obj

import pytest
from app.services import fund_002112_trial_account as a
from app.services import fund_f03_nav as nav
from app.services import fund_f03_nav_source as source
from app.services import fund_ready_account as rd
from app.services.fund_evidence_index import Scope
from app.services.official_fund_nav import official_nav_pages, official_nav_records

AT = datetime.fromisoformat("2026-12-18T19:04:00+08:00")
DAY = AT.date()
EMPTY = dict(currentPage=1, totalPage=0, dataList=[], totalCount=0, isHb=False)


def test_empty_official_quote_is_not_an_error_or_value():
    raw = json.dumps(EMPTY).encode()
    assert official_nav_records(raw, cutoff=DAY) == ()
    assert official_nav_pages(a.CODE, DAY, DAY, lambda _: raw) == ()
    assert source.fetch_nav(Obj(get=lambda *args: raw), source.OFFICIAL, "002112.OF", DAY, DAY) == ()


@pytest.mark.parametrize("change", [dict(currentPage=2), dict(currentPage=True), dict(dataList=[{}]),
                                    dict(totalCount=1), dict(totalPage=False), dict(totalCount=False),
                                    dict(isHb=0), dict(isHb=True), dict(error="unexpected")])
def test_wrong_zero_page_is_not_accepted(change):
    raw = json.dumps({**EMPTY, **change}).encode()
    with pytest.raises(ValueError):
        official_nav_pages(a.CODE, DAY, DAY, lambda _: raw)
    with pytest.raises(ValueError):
        official_nav_records(raw, cutoff=DAY)


@pytest.mark.parametrize("mode", ["ok", "mismatch", "future", "stale", "empty", "changed", "error", "wrong_code"])
def test_separate_receipt_needs_real_matching_event_and_time(monkeypatch, mode):
    first = AT - timedelta(seconds=5)
    market = Obj(refresh_status="FAILED", refresh_message="NAV_GAP_UNKNOWN", dividends_verified_at=AT)
    state = Obj(status="FAILED", message=market.refresh_message, dividends_verified_at=AT, attempted_at=first)
    if mode == "error":
        state.message = market.refresh_message = "DIVIDEND_CONFLICT"
    if mode == "mismatch":
        state.dividends_verified_at = first
    if mode == "stale":
        state.attempted_at = AT + timedelta(seconds=1)
    monkeypatch.setattr(rd, "_session", lambda: nullcontext(Obj(get=lambda *a: state)))
    event = Obj(source_event_key="d1", content_hash="hash", ann_date=DAY, implementation_ann_date=DAY)
    snap = Obj(symbol="008888.OF" if mode == "wrong_code" else "002112.OF",
               grants={source.TS: Obj(verified=first)}, dividends=[event])
    monkeypatch.setattr(nav, "_snapshot", lambda *args: snap)

    def fetch(pages, symbol):
        assert pages.cutoff == first and symbol == "002112.OF"
        seen = AT + timedelta(seconds=1) if mode == "future" else AT
        pages.receipts.append(dict(reused=True, received_at=seen.isoformat(), receipt_sha256="h"))
        row = Obj(**vars(event))
        if mode == "changed":
            row.content_hash = "changed"
        return ([], 0) if mode == "empty" else ([row], 1)

    monkeypatch.setattr(source, "fetch_dividends", fetch)
    assert bool(a._separate_dividend(market, AT)) is (mode == "ok")


def test_same_day_unpublished_is_distinct_from_overdue_or_bad_nav(monkeypatch):
    day = DAY - timedelta(days=1)
    market = Obj(fund_code=a.CODE, supported=True, dividends=[], dividend_coverage=None,
                 refresh_status="FAILED", refresh_message="NAV_GAP_UNKNOWN", dividends_verified_at=AT,
                 navs=[Obj(nav_date=day, unit_nav=Decimal("2"), revision="v")], source="test")
    monkeypatch.setattr(a, "read_market", lambda *args, **kw: market)
    monkeypatch.setattr(a, "_separate_dividend", lambda *args: {"events": 5})
    snap = dict(openingDate=[2026, 11, 1], unitNav="2")
    for offset, expected in ((0, []), (1, ["NAV_REVIEW"])):
        item = dict(pending=[], review=[], nav_date=str(day))
        a._market(item, snap, AT + timedelta(days=offset))
        assert item["pending"] == expected and item["dividends"]["verified"]
        assert item["dividends"]["status"] == "VERIFIED_SEPARATELY"
        assert item["market"]["refresh_status"] == "FAILED"
    market.refresh_message = "NAV_CONFLICT"
    item = dict(pending=[], review=[], nav_date=str(day))
    a._market(item, snap, AT)
    assert "NAV_REVIEW" in item["pending"]


def test_preview_compares_like_for_like_and_still_rejects_change(monkeypatch):
    monkeypatch.setattr(a, "_owner", lambda scope: "user")
    monkeypatch.setattr(a, "_holdings", lambda *args: {})
    monkeypatch.setattr(a, "allocation", lambda *args: {})
    count = []

    def bind(*args, preview=False):
        assert preview
        count.append(1)
        return {"version": 1}, dict(positive=True, pending=["NAV_REVIEW"], market="b" if len(count) > 3 else "a")

    monkeypatch.setattr(a, "bind", bind)
    scope = Scope("a" * 64, a.CODE, "preview", AT.isoformat())
    assert a.review("user", scope, AT)["pending"] == ["NAV_REVIEW"]
    with pytest.raises(ValueError, match="LEDGER_CHANGED"):
        a.review("user", scope, AT)
