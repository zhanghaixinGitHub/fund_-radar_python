"""对下一次派发的时钟边界做纯隔离测试。不可写正式目录、来源或限频记录。"""

import json
from datetime import datetime, timedelta

import pytest
from app.services import fund_008888_eid as eid
from app.services import fund_008888_free_close as free
from app.services import fund_exposure_common as common
from tests import desktop_008888_clock as clock

START = datetime.fromisoformat("2026-12-24T18:13:43.569000+08:00")
DISPATCH = datetime.fromisoformat("2026-12-25T00:32:42.032000+08:00")


def _preflight():
    codes = list(map(str, range(14)))
    return dict(fund_code="008888", formal=False, calendar="TRADING_DAY", status="PENDING_CUTOFF",
                cutoff="2026-12-25T00:30:00+08:00", blockers=[], gaps=["DIVIDEND_COVERAGE_UNVERIFIED"],
                quotes=dict(trade_date="2026-12-24", status="FIRST_RECEIPTS", expected=codes, missing={},
                            receipts=dict.fromkeys(codes, "verified")))


@pytest.mark.parametrize("change", [
    {"formal": True}, {"calendar": "NON_TRADING_DAY"}, {"fund_code": "002112"},
    {"blockers": ["REFERENCE_RECEIPT_MISSING"]}, {"gaps": ["NAV_ACCESS_REQUIRED"]}, {"cutoff": "2026-12-24"},
])
def test_no_backfill_or_missing_grant(change):
    report = _preflight()
    clock.admit(report, START, DISPATCH)
    with pytest.raises(ValueError, match="FIRST_RECEIPTS"):
        clock.admit(report | change, START, DISPATCH)


def test_late_nav_is_left_for_business_rules():
    report = _preflight()
    report["gaps"].append("NAV_MISSING")
    report["nav"] = dict(status="MISSING", verified=5, missing=["2026-12-24"])
    before = json.dumps(report)
    clock.admit(report, START, DISPATCH)
    assert json.dumps(report) == before


@pytest.mark.parametrize("bad", [{"trade_date": "2026-12-23"}, {"status": "NOT_DUE"}, {"missing": {"1": 1}},
                                {"expected": ["x"] * 14}, {"receipts": {"1": "only"}}])
def test_no_missing_prior_or_early_receipt(bad):
    report = _preflight()
    report["quotes"].update(bad)
    with pytest.raises(ValueError):
        clock.admit(report, START, DISPATCH)


@pytest.mark.parametrize("anchor", [START.replace(hour=16), START - timedelta(days=1), DISPATCH])
def test_no_past_or_early_case(anchor):
    with pytest.raises(ValueError, match="WINDOW"):
        clock.offset(anchor, DISPATCH)


@pytest.mark.parametrize("anchor", [START, DISPATCH.replace(minute=0), DISPATCH.replace(minute=17)])
def test_same_cutoff_across_midnight(anchor):
    from app.services.fund_008888_preflight import _cutoff

    assert clock.next_dispatch(anchor) == DISPATCH
    assert _cutoff(anchor).isoformat() == _preflight()["cutoff"]
    clock.admit(_preflight(), anchor, DISPATCH)
    report = _preflight()
    report["quotes"]["trade_date"] = "2026-12-25"
    with pytest.raises(ValueError, match="FIRST_RECEIPTS"):
        clock.admit(report, anchor, DISPATCH)


@pytest.mark.parametrize("minute", [18, 19, 20, 30, 32])
def test_late_start_has_no_time_to_run(minute):
    with pytest.raises(ValueError, match="WINDOW"):
        clock.next_dispatch(DISPATCH.replace(minute=minute))


def test_shift_is_limited_to_isolated_observations(monkeypatch):
    anchor = clock.wall().replace(hour=18)
    dispatch = (anchor + timedelta(days=1)).replace(hour=0, minute=32)
    seen = clock.wall()

    def quote():
        assert abs((free.now() - clock.wall()).total_seconds()) < 1
        return b"source", seen, {"price": "12"}

    def disclosure():
        assert abs((eid.now() - clock.wall()).total_seconds()) < 1
        return b"response", 200, seen

    monkeypatch.setattr(common, "datetime", datetime)
    monkeypatch.setattr(free, "now", common.now)
    monkeypatch.setattr(free, "download", quote)
    monkeypatch.setattr(eid, "_request", disclosure)
    monkeypatch.setattr(eid, "check_dividends", lambda pages, through: through)
    shift = clock.bind(anchor, dispatch)
    assert abs((common.now() - clock.wall() - shift).total_seconds()) < 1
    assert free.download() == (b"source", seen + shift, {"price": "12"})
    assert eid._request() == (b"response", 200, seen + shift)
    assert abs((eid.now() - clock.wall() - shift).total_seconds()) < 1
    assert eid.check_dividends(None, dispatch.date()) == clock.wall().date()
    assert clock.remaining(dispatch, dispatch.replace(minute=20, second=0, microsecond=0)) == 0


def test_no_project_or_production_subprocess():
    with pytest.raises(ValueError, match="CHILD"):
        clock.check_scratch(clock.PROJECT, clock.PROJECT / "app/services/fund_008888_desktop_start.py")


def test_check_must_point_to_actual_first(tmp_path):
    from app.services.direction_1d_protocol import digest

    report = _preflight()
    proof = dict(original_receipt="verified", received_at=START.isoformat(), observed_at=DISPATCH.isoformat())
    key = digest(proof)
    common.save(tmp_path / (key + ".check"), proof, share_materials=False)
    prices = dict(rows=[dict(field="CLOSE:0", check=key, **proof)])
    clock.match_firsts(dict(preflight=report), prices, tmp_path)
    report["quotes"]["receipts"]["0"] = "changed"
    with pytest.raises(ValueError, match="ORIGIN_CHANGED"):
        clock.match_firsts(dict(preflight=report), prices, tmp_path)


@pytest.mark.parametrize("anchor", [START, DISPATCH.replace(minute=3), DISPATCH.replace(hour=10)])
@pytest.mark.parametrize("fault", ["replay", "stale", "late", "empty", "missing_host", "duplicate", None])
def test_wire_and_real_first_receipts_required(fault, tmp_path, monkeypatch, anchor):
    monkeypatch.setattr(clock, "wall", lambda: anchor + timedelta(minutes=2))
    projection = dict(preflight=_preflight(), wall_anchor=anchor.isoformat(), dispatch=DISPATCH.isoformat())
    rows = [dict(field="CLOSE:" + str(k), required_date="2026-12-24",
                 received_at=(START - timedelta(minutes=1)).isoformat(),
                 observed_at=(DISPATCH + timedelta(minutes=1)).isoformat()) for k in range(14)]
    audit = {"requests-initialize": {"sent": {"daily": 10}}}
    hosts = ["www.csindex.com.cn"] * 2 + ["hq.cnindex.com.cn", "www.szse.cn"] + ["api.tushare.pro"] * 10
    if anchor.hour == 10:
        projection.update(mode="TODAY_DISPATCH", shift_seconds=0)
        projection["preflight"]["quotes"].update(opens_at=START.replace(hour=17).isoformat(),
                                                   first_cutoff=DISPATCH.replace(minute=30).isoformat())
        for row in rows:
            row["observed_at"] = (anchor + timedelta(minutes=1)).isoformat()
        hosts.extend(["eid.csrc.gov.cn"] * 6)
    if fault == "replay":
        rows[0]["replay"] = True
    if fault == "stale":
        rows[0]["observed_at"] = START.isoformat()
    if fault == "late":
        rows[0]["received_at"] = DISPATCH.isoformat()
    if fault == "empty":
        audit["requests-initialize"]["sent"] = {}
    if fault == "missing_host":
        hosts.pop(0)
    if fault == "duplicate":
        rows[-1] = rows[0]
    sample = dict(start=anchor.isoformat(), end=(anchor + timedelta(seconds=5)).isoformat(), status=200)
    (tmp_path / "wire.jsonl").write_text("\n".join(json.dumps(dict(host=h, **sample)) for h in hosts), "utf8")
    prices = dict(rows=rows, verified=True)
    if fault:
        with pytest.raises(ValueError, match="FORWARD_"):
            clock.check_live(projection, prices, tmp_path, audit)
    else:
        clock.check_live(projection, prices, tmp_path, audit)
