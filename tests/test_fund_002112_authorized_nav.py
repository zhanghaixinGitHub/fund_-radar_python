"""002112 新授权原件、旧库冲突、收件时刻与独立复权指标。"""

import json
from contextlib import nullcontext
from datetime import date, timedelta
from decimal import Decimal
from types import SimpleNamespace as Obj

import pytest
from app.services import fund_002112_authorized_nav as nav
from app.services import fund_exposure_common as common
from app.services import fund_f03_nav_source as source
from app.services import fund_rating_peer_frequency as frequency
from app.services.direction_1d_protocol import calendar, digest
from app.services.fund_evidence_index import Scope

AT = nav.SINCE + timedelta(minutes=20)
DAYS = [str(d) for d in calendar()[0] if nav.peer.START <= str(d) <= nav.peer.END]
SCOPE = Scope(digest("account"), nav.CODE, "new-nav", AT.isoformat())
GRANT = source.Grant(nav.TS, frozenset({"fund_nav"}), AT - timedelta(days=2), 100, 365, digest("grant"))
SNAPSHOT = Obj(symbol=nav.SYMBOL, grants={nav.TS: GRANT}, navs=[])


def _row(d, price=10):
    day = date.fromisoformat(d)
    return Obj(ts_code=nav.SYMBOL, nav_date=day, ann_date=day, unit_nav=Decimal(price),
               accumulated_nav=Decimal(price), adjusted_nav=Decimal(price))


@pytest.fixture
def fixture(tmp_path, monkeypatch, historical_tushare):
    root = tmp_path / "nav"
    root.mkdir()
    monkeypatch.setattr(nav.peer, "ROOT", root)
    monkeypatch.setattr(common, "ROOT", tmp_path / "shared")
    monkeypatch.setattr(source, "ROOT", tmp_path / "shared")
    monkeypatch.setattr(source, "now", lambda: AT)
    monkeypatch.setattr(nav, "now", lambda: AT)
    monkeypatch.setattr(nav, "check_storage", lambda: AT)
    monkeypatch.setattr(nav, "_session", lambda: nullcontext(None))
    monkeypatch.setattr(nav, "_snapshot", lambda *args: SNAPSHOT)
    binding = dict(owner_hash=SCOPE.owner_hash, calendar=digest(DAYS), dossier=nav.peer.ORIGINAL)
    monkeypatch.setattr(nav, "_context", lambda at: (GRANT, binding, DAYS))
    monkeypatch.setattr(nav, "_verify", lambda g, b: None)
    state = Obj(calls=[], fail=False, binding=binding, root=root)

    class Provider:
        def read_market_page(self, api, params, *, rate, before_request):
            before_request()
            state.calls.append((api, params, rate))
            if state.fail:
                raise TimeoutError
            fields = nav.FIELDS[api].split(",")
            one = dict(ts_code=nav.SYMBOL, ann_date="20261130", nav_date="20261130", unit_nav=1.23,
                       accum_nav=1.23, adj_nav=1.23)
            data = dict(fields=fields, items=[[one.get(k) for k in fields]], has_more=False)
            return json.dumps(dict(code=0, data=data)).encode(), 200, AT

        def close(self):
            pass

    monkeypatch.setattr(nav, "TushareFundSyncService", Provider)
    return state


def test_one_page_and_cutoff_replay_without_network_or_database_writes(fixture):
    assert nav.review(AT)["status"] == "NOT_COLLECTED" and not fixture.calls
    result = nav.acquire()
    assert result["network_requests"] == 1 and result["production_writes"] == 0
    assert result["status"] == "INCOMPLETE_NAV" and result["observed"] == 1
    assert nav.review(AT - timedelta(seconds=1))["status"] == "SCOPE_OR_TIME"
    assert nav.acquire()["network_requests"] == 0
    assert nav.review(AT)["evidence"] == result["evidence"]
    assert fixture.calls == [(nav.API, dict(nav.QUERY, limit="1000", offset="0"), 45)]
    (fixture.root / (result["evidence"]["request"] + ".json")).write_bytes(b"{}")
    assert not nav.review(AT)["observed"] and len(fixture.calls) == 1


def test_attempt_is_not_duplicated_after_interruption(fixture):
    fixture.fail = True
    with pytest.raises(TimeoutError):
        nav.acquire()
    with pytest.raises(nav.SourceIssue, match="ALREADY_ATTEMPTED"):
        nav.acquire()
    assert len(fixture.calls) == 1 and nav.review(AT)["status"] == "NOT_COLLECTED"


def test_no_rebinding_to_changed_owner_or_source(fixture):
    nav.acquire()
    with pytest.raises(nav.SourceIssue, match="WRONG_SCOPE"):
        nav._load(AT, scope=Scope(digest("other"), nav.CODE, "test", AT.isoformat()))
    with pytest.raises(nav.SourceIssue, match="GRANT_CHANGED"):
        nav._load(AT, snapshot=Obj(symbol=nav.SYMBOL, grants={}))
    assert len(fixture.calls) == 1


@pytest.mark.parametrize("bad", ["duplicate", "code", "nonpositive", "wrong_day"])
def test_page_rejects_duplicate_invalid_and_out_of_scope_rows(monkeypatch, bad):
    row = _row(DAYS[0])
    if bad == "wrong_day":
        row.nav_date = date(2023, 11, 29)
    if bad == "code":
        row.ts_code = "002111.OF"
    if bad == "nonpositive":
        row.unit_nav = Decimal(0)
    monkeypatch.setattr(nav, "_to_fund_nav", lambda value: value)
    monkeypatch.setattr(nav, "_ts_rows", lambda *a, **k: [row, row] if bad == "duplicate" else [row])
    with pytest.raises(nav.SourceIssue):
        nav._fetch(Obj(receipts=[{}]))


def test_database_cannot_backfill_missing_or_conflicting_new_values():
    table = {d: _row(d) for d in DAYS[:3]}
    table[DAYS[2]].ann_date = AT.date()
    old = [_row(d) for d in DAYS[:4]]
    for row in old:
        row.created_at = row.updated_at = AT - timedelta(days=60)
    old[1].adjusted_nav += 1
    snapshot = Obj(navs=[(v, nav.TS) for v in old])
    assert nav._eligible(table, DAYS, snapshot, AT) == ([DAYS[0]], [DAYS[1]])


def test_exact_adjusted_endpoints_and_drawdown_only_for_complete_subject(monkeypatch):
    start = "2025-11-28"
    table = {d: _row(d, 10 if d < start else 20) for d in DAYS}
    table[DAYS[-1]] = _row(DAYS[-1], 15)
    other = {d: _row(d, 10) for d in [DAYS[0], start, DAYS[-1]]}
    for point in other.values():
        point.ts_code = nav.peer.SYMBOL
    monkeypatch.setattr(frequency, "_originals", lambda *args: (DAYS, other, {"proof": digest("peer")}))
    summary = nav._summary(DAYS, table, DAYS, [], {}, at=AT)
    values = summary["metrics"]
    assert values["subject"]["one_year_pct"] == "-25.00000000"
    assert values["subject"]["three_year_pct"] == "50.00000000"
    assert values["subject"]["max_drawdown_pct"] == "25.00000000"
    assert values["subject"]["peak"] == start and values["subject"]["trough"] == DAYS[-1]
    assert values["peer"]["one_year_pct"] == "0.00000000"
    assert not values["cohort_score"] and not values["dividend_confirmed"] and not values["published"]
    other.pop(start)
    assert nav._summary(DAYS, table, DAYS, [], {}, at=AT)["metrics"]["peer"]["status"] == "ENDPOINT_REVIEW"
    table[DAYS[5]].adjusted_nav = None
    assert nav._summary(DAYS, table, DAYS, [], {}, at=AT)["metrics"]["status"] == "ADJUSTED_NAV_REVIEW"


@pytest.mark.parametrize("reason", ["HISTORICAL_GRANT_PENDING", "CONFLICT"])
def test_only_authorized_matching_dates_released_from_hold(monkeypatch, reason):
    loaded = (DAYS, {}, DAYS[:2], [DAYS[2]], {"receipt": digest("new")})
    monkeypatch.setattr(nav, "_load", lambda *a, **kw: loaded)
    waiting = dict(reason=reason, dates=DAYS[:4], originals=["h"])
    available = dict(nav=[DAYS[2]], _observations=dict(nav=waiting, dividend=dict(dates=DAYS[:3])))
    nav.apply_existing(SNAPSHOT, SCOPE, AT, DAYS, available)
    assert available["nav"] == (DAYS[:2] if reason == "HISTORICAL_GRANT_PENDING" else [])
    assert available["_observations"]["nav"]["dates"] == (DAYS[2:4] if reason == "HISTORICAL_GRANT_PENDING"
                                                          else DAYS[:4])
    assert available["_observations"]["dividend"]["dates"] == DAYS[:3]
    available["_observations"]["nav"] = dict(reason="HISTORICAL_GRANT_PENDING", dates=DAYS[:2])
    nav.apply_existing(SNAPSHOT, SCOPE, AT, DAYS, available)
    assert "nav" not in available["_observations"]
    assert frequency._subject(AT, DAYS, SNAPSHOT) == (set(DAYS[:2]), [DAYS[2]], digest("new"))
