"""仅用内存数据库和离线样例验证独立行情恢复。"""

import json
from dataclasses import replace
from datetime import date, datetime, timedelta
from types import SimpleNamespace
from uuid import uuid4

import pytest
from app.models.fund import FundDividend, NavDaily, SimulationMarketRefresh
from app.services import fund_exposure_common as common
from app.services import fund_f03_nav as nav
from app.services import fund_f03_nav_source as source
from app.services import simulation_market
from app.services import simulation_recovery_market as recovery
from sqlalchemy import create_engine, event, select, text
from sqlalchemy.orm import Session, attributes

AT = datetime.fromisoformat("2026-12-18T10:00:00+08:00")
DAY = date(2026, 12, 17)
FIRST = date(2026, 12, 16)
GRANT = source.Grant(nav.TS, frozenset({"fund_nav", "fund_div"}), AT - timedelta(days=30), 200, 365, "ts")


def _ts(api, rows):
    fields = source.FIELDS[api].split(",")
    items = [[r.get(f) for f in fields] for r in rows]
    return json.dumps({"code": 0, "data": {"fields": fields, "items": items, "has_more": False}}).encode()


def _verified_timezone(session, item):
    # SQLite 不保留时区。样例回执和库中的旧水位均使用同一个北京时间偏移。
    if isinstance(item, SimulationMarketRefresh) and item.dividends_verified_at:
        value = item.dividends_verified_at.replace(tzinfo=AT.tzinfo)
        attributes.set_committed_value(item, "dividends_verified_at", value)


@pytest.fixture
def offline(offline_market, historical_tushare):
    return offline_market


@pytest.fixture
def offline_market(tmp_path, monkeypatch):
    db = create_engine("sqlite://")
    calls = []
    data = SimpleNamespace(
        db=db, calls=calls, locked=False, unlocked=0, closed=0, days=[FIRST, DAY], nav_error=None,
        grants={nav.TS: GRANT, nav.OFFICIAL: replace(GRANT, source=nav.OFFICIAL, fingerprint="official")},
        divs=[], official="1.2", ann_date="20261218",
    )
    ids = {s: uuid4() for s in data.grants}

    @event.listens_for(db, "connect")
    def locks(conn, _):
        def unlock(namespace, code):
            data.unlocked += 1
            return True

        conn.create_function("pg_try_advisory_lock", 2, lambda ns, c: ns == 721104 and not data.locked)
        conn.create_function("pg_advisory_unlock", 2, unlock)

    with db.begin() as conn:
        conn.execute(text("CREATE TABLE fund_share_class(fund_code TEXT PRIMARY KEY, source_code TEXT, "
                          "fund_name TEXT,fund_type TEXT)"))
        conn.execute(text("CREATE TABLE fund_profile(fund_code TEXT,source_id TEXT,source_fund_type TEXT)"))
        conn.execute(text("CREATE TABLE source_registry(source_id TEXT,source_code TEXT)"))
        for code in ("008888", "002112", "017437", "008764", "159995"):
            conn.execute(text("INSERT INTO fund_share_class VALUES (:c,:s,:n,'STOCK')"),
                         {"c": code, "s": nav.TS, "n": "示例(QDII)" if code == "008764" else "示例"})
        for model in (NavDaily, FundDividend, SimulationMarketRefresh):
            model.__table__.create(conn)

    def snapshot(session, code, start, end):
        by_source = {v: k for k, v in ids.items()}
        rows = session.scalars(select(NavDaily).where(NavDaily.fund_code == code, NavDaily.nav_date <= end)).all()
        divs = session.scalars(select(FundDividend).where(FundDividend.fund_code == code)).all()
        return nav.Snapshot(code + (".SZ" if code == "159995" else ".OF"), data.grants, ids,
                            [(r, by_source[r.source_id]) for r in rows if r.nav_date >= start],
                            tuple(divs), max((r.nav_date for r in rows), default=None))

    class Offline:
        def __init__(self, guard, *, verify_grant):
            self.guard = guard

        def __call__(self, grant, api, params):
            self.guard()
            calls.append((grant.source, api, params))
            if grant.source == nav.OFFICIAL:
                if not data.official:
                    raise source.SourceIssue("DENIED")
                rows = [{"fundcode": "002112", "date": str(d), "netvalue": data.official,
                         "totalnetvalue": "1.30"} for d in data.days]
                raw = json.dumps({"currentPage": 1, "totalPage": 1, "totalCount": len(rows),
                                  "dataList": rows}).encode()
            elif api == "fund_nav":
                if data.nav_error:
                    raise source.SourceIssue(data.nav_error)
                raw = _ts(api, [{"ts_code": params["ts_code"], "nav_date": d.strftime("%Y%m%d"),
                                 "ann_date": data.ann_date, "unit_nav": "1.2", "accum_nav": "1.3"}
                                for d in data.days if params["start_date"] <= d.strftime("%Y%m%d")
                                <= params["end_date"]])
            else:
                raw = _ts(api, [{"ts_code": params["ts_code"], **d} for d in data.divs])
            return raw, 200, AT + timedelta(seconds=1)

        def close(self):
            data.closed += 1

    for mod in (nav, recovery, source):
        monkeypatch.setattr(mod, "now", lambda: AT + timedelta(seconds=10))
    for mod in (nav, simulation_market):
        monkeypatch.setattr(mod, "get_engine", lambda: db)
    for mod in (source, common):
        monkeypatch.setattr(mod, "ROOT", tmp_path)
    monkeypatch.setattr(recovery, "RECEIPTS", tmp_path / "receipts")
    monkeypatch.setattr(recovery, "Transport", Offline)
    monkeypatch.setattr(recovery, "calendar", lambda: ((FIRST, DAY, AT.date()), "test"))
    monkeypatch.setattr(nav, "_snapshot", snapshot)
    event.listen(Session, "loaded_as_persistent", _verified_timezone)
    try:
        yield data
    finally:
        event.remove(Session, "loaded_as_persistent", _verified_timezone)
        db.dispose()


def _sync(code="008888", at=AT, **kwargs):
    return recovery.sync_one(code, at, budget=lambda: None, **kwargs)


def _event():
    return {"ann_date": "20261211", "ex_date": "20261214", "record_date": "20261214",
            "div_proc": "实施", "pay_date": "20261215", "div_cash": "0.0375"}


def test_partial_empty_dividend_preserves_old_verification_and_commits_nav_once(offline):
    old = AT - timedelta(days=2)
    with Session(offline.db) as s, s.begin():
        s.add(SimulationMarketRefresh(fund_code="008888", attempted_at=old, status="SUCCEEDED",
                                      dividends_verified_at=old))
    item = _sync(required_dates=(FIRST, DAY, AT.date()))
    assert item["status"] == "PARTIAL" and item["nav_status"] == "SUCCEEDED"
    assert item["dividend_status"] == "EMPTY_UNRESOLVED" and item["dividend_checked_at"] is None
    assert item["dividends_verified_at"] == old.isoformat()
    assert item["candidate_dates"] == item["written_dates"] == item["read_back_dates"] == [str(FIRST), str(DAY)]
    assert not item["nav_missing"] and item["network_requests"] == 2
    assert item["query_through"] == str(DAY) and item["forecast_use"] == "REQUIRES_INDEPENDENT_CUTOFF_PROOF"
    again = _sync()
    assert again["network_requests"] == 0 and again["written_dates"] == [] and len(offline.calls) == 2
    assert again["previous_nav_date"] == again["latest_nav_date"] == str(DAY)
    assert offline.unlocked == offline.closed == 2
    with Session(offline.db) as s:
        assert s.get(SimulationMarketRefresh, "008888").status == "FAILED"
        assert len(s.scalars(select(NavDaily)).all()) == 2


def test_verified_then_conflicting_dividend_cannot_erase_history(offline):
    offline.divs = [_event()]
    item = _sync("159995")
    assert item["status"] == "SUCCEEDED" and item["new_dividend_events"] == 1
    assert item["dividend_checked_at"] == item["dividends_verified_at"]
    assert offline.calls[0][2]["ts_code"] == "159995.SZ"
    offline.divs = []
    second = _sync("159995", AT + timedelta(seconds=1))
    assert second["status"] == "PARTIAL" and second["dividend_status"] == "DIVIDEND_CONFLICT"
    assert second["dividends_verified_at"] == item["dividends_verified_at"]
    assert second["new_dividend_events"] == 0


@pytest.mark.parametrize("code", ["017437", "008764"])
def test_no_domestic_calendar_or_fabricated_date_for_qdii(offline, monkeypatch, code):
    monkeypatch.setattr(recovery, "calendar", lambda: pytest.fail("不应使用境内日历"))
    offline.days = []
    item = _sync(code)
    assert item["status"] == "WAITING" and item["calendar_basis"] == "WATERMARK_AND_EXPLICIT_DATES"
    assert item["latest_nav_date"] is None and not item["nav_missing"]
    assert item["requested_ranges"] == [["2026-12-04", "2026-12-17"]]


@pytest.mark.parametrize("official, expected", [("1.2", nav.OFFICIAL), (None, nav.TS), ("1.9", None)])
def test_official_first_fallback_and_same_day_conflict(offline, official, expected):
    offline.official = official
    item = _sync("002112")
    assert [s for s, _, _ in offline.calls] == [nav.OFFICIAL, nav.TS, nav.TS]
    assert item["network_requests"] == 3
    if not expected:
        assert item["nav_status"] == "FAILED" and not item["written_dates"]
        assert item["nav_conflicts"] == [str(FIRST), str(DAY)]
    else:
        assert item["written_dates"] == [str(FIRST), str(DAY)]
        assert item["nav_attempts"][0]["status"] == ("AVAILABLE" if expected == nav.OFFICIAL else "DENIED")


def test_announcement_after_now_is_deferred(offline):
    offline.ann_date = "20261219"
    offline.divs = [{**_event(), "ann_date": "20261219"}]
    item = _sync()
    assert item["status"] == "WAITING" and not item["written_dates"]
    assert item["dividend_status"] == "DIVIDEND_PUBLICATION_UNVERIFIED"
    assert item["dividends_verified_at"] is None


def test_denial_busy_and_guard_are_not_success(offline):
    offline.locked = True
    assert _sync()["status"] == "BUSY" and not offline.calls
    offline.locked = False
    offline.grants.clear()
    item = _sync()
    assert item["status"] == "FAILED" and item["dividend_status"] == "NO_PERMISSION"
    assert not item["network_requests"] and not offline.calls

    def fail():
        raise OSError("STORAGE_UNAVAILABLE")

    with pytest.raises(OSError, match="STORAGE_UNAVAILABLE"):
        recovery.sync_one("008888", AT, budget=fail)
    with pytest.raises(ValueError, match="CURRENT_MARKET_TIME_REQUIRED"):
        _sync(at=AT - timedelta(days=1))
    with pytest.raises(ValueError, match="INVALID_FUND_CODE"):
        _sync("008888,002112")
    with pytest.raises(ValueError, match="已登记"):
        _sync("999999")


def test_partial_nav_retains_earlier_gap_when_latest_is_new(offline):
    offline.days = [DAY]
    item = _sync()
    assert item["nav_status"] == "PARTIAL" and item["latest_nav_date"] == str(DAY)
    assert item["nav_missing"] == [str(FIRST)]
    offline.days = [FIRST, DAY]
    second = _sync(at=AT + timedelta(seconds=1), required_dates=item["nav_missing"])
    assert second["requested_ranges"] == [[str(FIRST), str(FIRST)]]
    assert second["written_dates"] == [str(FIRST)] and second["latest_nav_date"] == str(DAY)


@pytest.mark.parametrize("order", [(0, 1), (1, 0), (0, 1, 0, 1), (1, 1, 0)])
def test_only_keep_original_complete_same_day_dividend(offline, order):
    rows = [_event(), {**_event(), "net_ex_date": "20261214"}]
    offline.divs = [rows[i] for i in order]
    item = _sync()
    assert item["dividend_status"] == "VERIFIED" and item["new_dividend_events"] == 1
    with Session(offline.db) as session:
        saved = session.scalars(select(FundDividend)).one()
        assert saved.nav_ex_date == saved.ex_date == date(2026, 12, 14)
    offline.divs = [rows[1]]
    assert _sync(at=AT + timedelta(seconds=1))["new_dividend_events"] == 0


@pytest.mark.parametrize(("change", "reason"), [
    ({"net_ex_date": "20261215"}, "DIVIDEND_CONFLICT"),
    ({"div_cash": "0.08"}, "DIVIDEND_CONFLICT"),
    ({"ann_date": "20261210"}, "DIVIDEND_CONFLICT"),
    ({"div_proc": "预案"}, "DIVIDEND_CONFLICT"),
    ({"base_unit": "1"}, "DIVIDEND_CONFLICT"),
    ({"pay_date": None}, "DIVIDEND_INCOMPLETE"),
    ({"div_cash": None}, "DIVIDEND_INCOMPLETE"),
])
def test_other_differences_or_partial_dividends_do_not_verify(offline, change, reason):
    offline.divs = [_event(), {**_event(), "net_ex_date": "20261214", **change}]
    item = _sync()
    assert item["dividend_status"] == reason
    assert item["dividends_verified_at"] is None and item["written_dates"] == [str(FIRST), str(DAY)]
    with Session(offline.db) as session:
        assert not session.scalars(select(FundDividend)).all()


def test_advance_long_outage_in_bounded_steps_and_keep_specific_order_date(offline, monkeypatch):
    last = date(2026, 6, 1)
    early = date(2026, 5, 4)
    later = date(2026, 10, 2)
    sessions = (early, last, last + recovery.DAY, later, DAY)
    monkeypatch.setattr(recovery, "calendar", lambda: (sessions, "calendar"))
    original = nav._snapshot

    def earlier(*args):
        return replace(original(*args), last=last)

    monkeypatch.setattr(nav, "_snapshot", earlier)
    offline.days = list(sessions)
    item = _sync(required_dates=(early, later))
    assert item["more_pending"] and item["nav_status"] == "PARTIAL"
    assert item["query_through"] == str(last + timedelta(days=90))
    assert item["written_dates"] == [str(early), str(last + recovery.DAY)]
    assert str(later) not in item["nav_missing"]
