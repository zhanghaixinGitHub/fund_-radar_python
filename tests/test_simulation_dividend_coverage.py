"""模拟区间凭证仅供实时结算，不提升研究分红状态。"""

from contextlib import nullcontext
from datetime import date, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace as Box

import pytest
from app.services import simulation_dividend_coverage as svc
from app.services.direction_1d_protocol import ZONE, digest
from app.services.simulation_recovery import _report, _save

START = date(2026, 12, 11)
END = date(2026, 12, 14)
AT = datetime(2026, 12, 15, 8, tzinfo=ZONE)
CODE = "008888"
CONTROL = ("008164", START)
STATE = dict(status="FAILED", message="DIVIDEND_EMPTY_UNRESOLVED")


def row(day):
    return Box(fund_code=CODE, nav_date=day, unit_nav=Decimal("1.50"), adjusted_nav=Decimal("1.50"),
               accumulated_nav=Decimal("1.50"), accumulated_dividend=None, ann_date=day, content_hash=digest(day))


def directory():
    return {d: dict(date=str(d), status="OK" if d in (START, END) else "EMPTY",
                    symbols=["008164.OF"] if d in (START, END) else [], count=int(d in (START, END)),
                    proof_sha256=digest(d)) for d in svc._calendar_days(START, END)}


def compare(days, rows=None):
    return svc._compare(CODE, START, END, [row(START), row(END)] if rows is None else rows,
                        {END, END + svc.DAY}, days, CONTROL, [START, END])


def test_weekend_has_no_implied_nav_newer_pending_does_not_extend_coverage():
    checked = compare(directory())
    assert [x[2] for x in checked] == [1, 0, 0, 1]
    assert checked[-1][0] == str(END)


@pytest.mark.parametrize("change", ["date", "same_share", "other_suffix", "no_positive", "empty_session", "bad_page"])
def test_incomplete_or_inconsistent_day_cannot_authorize(change):
    days = directory()
    if change == "date":
        days[END]["date"] = str(START)
    if change in {"same_share", "other_suffix"}:
        days[END]["symbols"].append(CODE + (".OF" if change == "same_share" else ".SZ"))
    if change == "no_positive":
        days[START]["symbols"] = ["000001.OF"]
    if change == "empty_session":
        days[END].update(status="EMPTY", symbols=[], count=0)
    if change == "bad_page":
        days[END]["status"] = "ERROR"
    with pytest.raises(svc.SourceIssue):
        compare(days)


@pytest.mark.parametrize("dates", [[START], [END], [START, START, END], []])
def test_missing_or_duplicate_nav_dates_cannot_authorize(dates):
    with pytest.raises(svc.SourceIssue, match="INTERVAL_NAV_GAP"):
        compare(directory(), [row(d) for d in dates])


@pytest.fixture
def signed(tmp_path, monkeypatch):
    monkeypatch.setattr(svc, "HOME", tmp_path)
    monkeypatch.setattr(svc, "now", lambda: AT)
    monkeypatch.setattr(svc, "_grant", lambda _: Box(fingerprint="current"))
    navs = [row(START), row(END)]
    payload = dict(basis=svc.BASIS, code=CODE, start=str(START), end=str(END), observed_at=AT.isoformat(),
                   expires_at=(AT + timedelta(days=2)).isoformat(), nav_hash=svc._nav_hash(navs), grant="current")
    key = svc._publish(payload)
    return Box(navs=[(r, svc.TS) for r in navs], key=key, data=payload)


def test_active_hash_is_versioned_only_for_simulation(signed, monkeypatch):
    value = svc.for_market(None, CODE, signed.navs, [], STATE)
    assert value["evidence_sha256"] == signed.key
    assert value["start_date"] == START and value["end_date"] == END
    monkeypatch.setattr(svc, "Session", lambda _: nullcontext())
    items = [Box(key=k, fund_code=CODE, kind=k) for k in ("SIMULATION", "LABEL")]
    rows = [dict(key=q.key) for q in items]
    svc.add_revisions(None, items, rows)
    assert rows[0]["interval_proof"] == signed.key
    assert "interval_proof" not in rows[1]
    monkeypatch.setattr(svc, "_grant", lambda _: None)
    rows = [dict(key=q.key) for q in items]
    svc.add_revisions(None, items, rows)
    assert all("interval_proof" not in r for r in rows)


@pytest.mark.parametrize("change", ["grant", "expired", "clock", "body", "pointer", "price", "adjusted",
                                     "event", "conflict", "missing", "other_source", "later", "version"])
def test_certificate_revoked_on_material_change(signed, monkeypatch, change):
    navs = signed.navs
    events = []
    state = dict(STATE)
    if change == "grant":
        monkeypatch.setattr(svc, "_grant", lambda _: Box(fingerprint="another"))
    if change in {"expired", "clock"}:
        monkeypatch.setattr(svc, "now", lambda: AT + timedelta(days=2 if change == "expired" else -1))
    if change == "body":
        _save(svc.HOME / "proofs" / (signed.key + ".json"), {**signed.data, "code": "017437"})
    if change == "pointer":
        _save(svc._file(CODE), {"sha256": "../outside"})
    if change == "price":
        navs[0][0].unit_nav = Decimal("2")
    if change == "adjusted":
        navs[0][0].adjusted_nav = None
    if change == "version":
        navs[0][0].content_hash = "changed"
    if change == "event":
        events.append(object())
    if change == "conflict":
        state["message"] += ",NAV_CONFLICT"
    if change == "missing":
        navs.pop(0)
    if change == "other_source":
        navs[0] = (navs[0][0], "DEMO")
    if change == "later":
        navs.append((row(END + svc.DAY), svc.TS))
    assert svc.for_market(None, CODE, navs, events, state) is None


def test_separate_counts_do_not_treat_current_day_as_backlog():
    counts = dict(ordered_today=1, skipped_today=0, due=0, missed_today=0, pending=3, expired=0, missed=0)
    orders = [dict(fund_code=CODE, trade_date=d, count=1) for d in ("2026-12-11", "2026-12-14", "2026-12-15")]
    ledger = dict(codes=[CODE], counts=counts, pending_orders=orders, as_of=AT.isoformat(), history_start=str(START))
    r = dict(nav_status="WAITING", dividend_status="EMPTY_UNRESOLVED", read_back_dates=[str(START)])
    book = {"funds": {CODE: dict(result=r, interval=dict(status="VERIFIED", end=str(START)))}}
    summary, report = _report(ledger, book, {}, [], {})
    assert summary["pending_breakdown"] == {"current_day_nav": 1, "earlier_nav": 1, "settlement_review": 1}
    assert summary["market"]["interval_verified"] == 1 and summary["market"]["dividend_ok"] == 0
    assert "账本区间已核" in report
