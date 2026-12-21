"""隔离演练的边界只用内存样本，不连接账户、不触碰原批次。"""

from datetime import timedelta
from decimal import Decimal
from types import SimpleNamespace as Box

import pytest
from app.services import fund_008888_round_inputs as inputs
from app.services import fund_008888_round_prepare as replay
from app.services.direction_1d_protocol import digest
from app.services.fund_f03_nav import Snapshot

AT = replay.FIRST
DAYS = [AT.date() - timedelta(days=i) for i in (9, 6, 5, 4, 3, 2)]


def _snapshot():
    grant = Box(apis={"fund_nav"}, verified=AT - timedelta(days=1))
    rows = [(Box(nav_date=d, created_at=AT - timedelta(minutes=5), updated_at=AT - timedelta(minutes=4),
                 ann_date=d, source_published_at=None, unit_nav=Decimal(i + 100),
                 accumulated_nav=Decimal(i + 100)), "source") for i, d in enumerate(DAYS)]
    return Snapshot("008888.OF", {"source": grant}, {}, rows, (), DAYS[-1])


def test_six_days_are_price_changes_without_dividends():
    item = inputs.visible_prices(_snapshot(), DAYS, AT)
    assert item["verified"] == 6 and item["one_day_price_pct"] == "0.9615"
    assert item["five_day_price_pct"] == "5.0000" and item["dividend_verified"] is False


@pytest.mark.parametrize("case", ["revised", "late_access", "missing", "same_day_announcement", "late"])
def test_ambiguous_or_late_nav_not_backfilled(case):
    snap = _snapshot()
    row = snap.navs[-1][0]
    if case == "revised":
        row.updated_at = AT + timedelta(seconds=1)
    elif case == "late_access":
        snap.grants["source"].verified = AT + timedelta(seconds=1)
    elif case == "missing":
        snap.navs.pop()
    elif case == "same_day_announcement":
        row.ann_date = AT.date()
    else:
        row.source_published_at = AT + timedelta(seconds=1)
    item = inputs.visible_prices(snap, DAYS, AT)
    assert item["unit_nav"] is None and item["one_day_price_pct"] is None and item["five_day_price_pct"] is None
    assert str(DAYS[-1]) in item["missing"]


def test_gap_inside_sample_rejects_five_day_calculation():
    snap = _snapshot()
    snap.navs.pop(2)
    item = inputs.visible_prices(snap, DAYS, AT)
    assert item["one_day_price_pct"] and item["five_day_price_pct"] is None


def test_account_counters_only_and_no_authority(monkeypatch):
    record = dict(positive=True, execution_approved=False, shares="PRIVATE", account_version="PRIVATE",
                  overlap=dict(known_matches=3, version="PRIVATE", others=10))
    monkeypatch.setattr(inputs.account, "review", lambda *_: record)
    result = inputs.current_account({"owner_user_id": "PRIVATE"}, object())
    assert result["advice_only"] and result["overlap"]["known_matches"] == 3
    assert "PRIVATE" not in str(result) and result["overlap"]["no_weights"] is None
    record["execution_approved"] = True
    with pytest.raises(ValueError, match="ROUND_POSITION"):
        inputs.current_account({"owner_user_id": "PRIVATE"}, object())


@pytest.mark.parametrize("bad", ["active", "other", "future", "missing_binding", "not_stopped"])
def test_original_requires_same_closed_day(tmp_path, monkeypatch, bad):
    report = dict(fund_code="008888", day=replay.DAY, planned_at=AT.isoformat(), armed_at=AT.isoformat(),
                  independent_rerun=False, binding_hash=digest(None), stop_checked_at=AT.isoformat(),
                  phase="STOP", guard=dict(stop_new_work=True, status="PAUSED_TOKEN_LIMIT"),
                  stop_status="PAUSED_TOKEN_LIMIT")
    state = dict(checked_at=AT.isoformat(), status="CHECKING", scope_selection=dict(ranked=[dict(fund_code="008888")]))
    files = {"run.json": state, "report.json": report,
             "fund-profiles.json": {"008888": dict(market_cutoff=AT.isoformat())}}
    for name in files:
        (tmp_path / name).touch()
    monkeypatch.setattr(replay, "DIRECTORY", tmp_path)
    monkeypatch.setattr(replay, "REPORT", tmp_path / "report.json")
    monkeypatch.setattr(replay, "read", lambda path: files[path.name])
    monkeypatch.setattr(replay, "scope_of", lambda _: Box(fund_code="008888", cutoff=AT.isoformat()))
    assert replay._original()[0] == state
    if bad == "active":
        report["phase"] = "START"
    elif bad == "other":
        report["fund_code"] = "017437"
    elif bad == "future":
        state["checked_at"] = (AT + timedelta(minutes=1)).isoformat()
    elif bad == "missing_binding":
        report["binding_hash"] = digest("stranger")
    else:
        report["guard"]["stop_new_work"] = False
    with pytest.raises(ValueError, match="ROUND_BINDING"):
        replay._original()


def test_timeout_before_more_sections(monkeypatch):
    times = iter((1799.9, 1800))
    calls = []
    monkeypatch.setattr(replay, "monotonic", lambda: next(times))
    monkeypatch.setattr(replay.local, "READERS", {"one": None, "two": None})
    monkeypatch.setattr(replay.local, "analyze", lambda d, at, end, k: calls.append(k) or {k: {}})
    with pytest.raises(TimeoutError, match="SUPPLEMENT_DEADLINE"):
        replay._evidence(0, "date", {})
    assert calls == ["one"]


@pytest.mark.parametrize("bad", ["through", "close", "received_by", "events_through"])
def test_local_readers_cannot_leak_later_data(monkeypatch, bad):
    day = str(DAYS[-1])
    info = dict(rolling=dict(through=day, received_by=AT.isoformat()),
                fundamentals=dict(close=day, events_through=AT.isoformat()), missing={})
    monkeypatch.setattr(replay.local, "READERS", info)
    monkeypatch.setattr(replay.local, "analyze", lambda d, at, end, k: {k: {"brief": info[k]}})
    monkeypatch.setattr(replay.local, "compact", lambda v: info)
    started = replay.monotonic()
    assert replay._evidence(started, day, {"through": day})[1] == ["missing"]
    field = "rolling" if bad in {"through", "received_by"} else "fundamentals"
    info[field][bad] = (AT + timedelta(seconds=1)).isoformat()
    with pytest.raises(ValueError, match="ROUND_TIME"):
        replay._evidence(started, day, {"through": day})


def test_no_production_directory_or_network():
    with pytest.raises(ValueError, match="ROUND_ISOLATION"):
        replay._initialize({}, {}, replay.DIRECTORY, lambda: None)
    with pytest.raises(ValueError, match="COLLECTION_DISABLED"):
        replay._offline("anything")
