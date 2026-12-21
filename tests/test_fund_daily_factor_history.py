"""隔离测试正式事前档案、到期净值和各项依据的分组，不连接业务库。"""

import json
from copy import deepcopy
from datetime import date, datetime, timedelta

import pytest
from app.services import fund_daily_factor_history as history
from app.services.direction_1d_protocol import ZONE, digest
from app.services.prediction_natural_month import RULE
from sqlalchemy.exc import SQLAlchemyError

CODE, OWNER = "002112", digest("account")
CUTOFF = datetime(2026, 12, 17, 0, 30, tzinfo=ZONE)


def _release(horizon="T1", rid="r1", *, base="2026-06-12", start="2026-06-15", end=None):
    end = end or {"T1": start, "T5_V1": "2026-06-19", "T20_V1": "2026-07-13", "M6_V1": "2026-12-12"}[horizon]
    period = {"status": "RESOLVED", "base_date": base, "start_date": start, "end_date": end}
    if horizon == "M6_V1":
        period.update(end_date_basis="CALENDAR_MONTH", outcome_rule=RULE)
    elif horizon != "T1":
        period.update(calendar_id="CN", calendar_hash="calendar")
    adopted = datetime.fromisoformat(base + "T01:10:00+08:00")
    common = {"fund_code": CODE, "horizon": horizon, "decision": "UP"}
    positive = {"id": "up", "role": "SUPPORT_UP", "driver_kind": "OPERATING", "importance": "MAIN",
                "quotes": [{"ref": "sales"}]}
    counter = {**positive, "id": "down", "role": "SUPPORT_DOWN", "driver_kind": "EVENT",
               "quotes": [{"ref": "negative"}]}
    review = {
        **common, "output_kind": "DATED_ANALYSIS", "policy_hash": "policy", "packet_hash": "packet",
        "dominant_factors": ["up", "up2"], "strongest_counter": ["down"],
        "factors": [positive, {**positive, "id": "up2"}, counter, {**counter, "id": "mixed", "role": "MIXED"},
                    {**counter, "id": "background", "importance": "BACKGROUND"}],
        "fund_analysis": {"topics": {"operations": {"status": "VERIFIED", "refs": ["sales"]},
                                     "debt": {"status": "LIMITED", "refs": ["negative"]}}},
    }
    analysis = {
        **common, "output_kind": "DATED_ANALYSIS", "period": period, "source_cutoff": adopted.isoformat(),
        "evaluated_at": adopted.isoformat(), "review": review, "review_hash": digest(review), "packet_hash": "packet",
        "identity": digest({"packet": "packet", "review": review, "policy": "policy"}), "policy_hash": "policy",
    }
    identity = {"owner_hash": OWNER, "materials_input_hash": "verified", "snapshot_verified": True,
                "ex_ante_eligible": True, "analysis_version": "COMPREHENSIVE_REVIEW_V2", "base_date": base,
                "target_date": start, "end_date": end, "deadline_at": start + "T00:00:00+08:00"}
    return {
        "horizon": horizon, "start_date": start, "target": end, "kind": "DATED_ANALYSIS", "decision": "UP",
        "release_id": rid, "adopted_at": adopted, "publication_type": "STRICT_V2_TRIAL", "bytes": 120,
        "owner_hash": OWNER, "identity": identity, "carried": False, "analysis": analysis,
        "original": {**common, "source": {"kind": "ORIGINAL_RESULT"}, "period": period},
    }


def _nav(day, nav="1.0000", **values):
    return {"nav_date": date.fromisoformat(day), "unit_nav": nav, "content_hash": digest((day, nav)),
            "observed_at": CUTOFF - timedelta(hours=1), "source_code": "TUSHARE_PRO_FUND", **values}


class FakeConnection:
    def __init__(self, rows, navs):
        self.rows, self.navs = rows, navs

    def execute(self, statement, params):
        query = str(statement)
        assert query.lstrip().startswith("SELECT") and params["code"] == CODE
        if "FROM nav_daily" in query:
            assert "received_at <= :cutoff" in query and "source_published_at <= :cutoff" in query
            self.result = [n for n in self.navs if n["nav_date"] in params["days"]]
        elif "jsonb_to_record" in query:
            assert params["owner"] == OWNER
            self.result = [row for row in self.rows if row["release_id"] in params["ids"]]
        else:
            self.result = self.rows
        return self

    def mappings(self):
        return iter(self.result)


def _run(rows, navs=None, **kw):
    conn = FakeConnection(rows, navs if navs is not None else [_nav("2026-06-12"), _nav("2026-06-15", "1.2")])
    value = history.factor_history(CODE, owner_hash=OWNER, cutoff=CUTOFF, connection=conn, **kw)
    assert value == json.loads(json.dumps(value))
    return value


def test_directional_basis_readback_is_distinct_from_forecast_and_deduplicated():
    row = _release()
    later = deepcopy(row)
    later["release_id"] = "r2"
    later["adopted_at"] += timedelta(minutes=1)
    report = _run([row, later], [_nav("2026-06-12"), _nav("2026-06-15", "0.9")])
    assert report["status"] == "OBSERVED" and report["sample_count"] == 1
    assert report["excluded"] == {"DUPLICATE_WINDOW": 1} and report["excluded_from_accuracy"]
    assert report["observations"][0]["release_id"] == "r2"
    t1 = report["horizons"]["T1"]
    assert t1["small_sample"] and t1["opposite"] == 1 and t1["match_pct"] == 0
    assert [(f["name"], f["role"], f["direction"], f["sample_count"], f["matches"]) for f in t1["factors"]] == [
        ("EVENT", "COUNTER", "DOWN", 1, 1), ("OPERATING", "PRIMARY", "UP", 1, 0),
        ("operations", "PRIMARY", "UP", 1, 0),
    ]
    assert t1["factors"][0]["same_direction_baseline_pct"] == 100
    assert report["horizons"]["T20_V1"]["match_pct"] is None


def _month_receipt():
    return {"release_id": "r1", "fund_code": CODE, "targetDate": "2026-12-12", "status": "RESOLVED",
            "actualNavDate": "2026-12-11", "calendarDayGap": 1, "calendar_id": "CN", "calendar_hash": "known"}


def test_four_horizons_once_and_no_rounding_of_nav_before_label():
    rows = [_release(h) for h in history.HORIZONS]
    navs = [_nav("2026-06-12"), _nav("2026-06-15", "1.00000001"), _nav("2026-06-19", "0.8"),
            _nav("2026-07-13", "1.0000"), _nav("2026-12-11", "1.2")]
    result = _run(rows, navs, month_endpoints={"items": [_month_receipt()]})
    assert result["sample_count"] == 4
    assert [h["matches"] for h in result["horizons"].values()] == [1, 0, 0, 1]
    assert result["horizons"]["T20_V1"]["flat"] == 1
    assert result["horizons"]["T20_V1"]["opposite"] == 0
    m6 = next(r for r in result["observations"] if r["horizon"] == "M6_V1")
    assert m6["target"] == "2026-12-12" and m6["actual_date"] == "2026-12-11"


@pytest.mark.parametrize("change", [
    {"fund_code": "008888"}, {"status": "WAITING_DATA"}, {"calendar_hash": None}, {"calendar_id": None},
    {"release_id": "other"}, {"targetDate": "2026-12-11"}, {"calendarDayGap": 2}, {"actualNavDate": "2026-12-13"},
])
def test_month_endpoint_strictly_bound_to_this_release(change):
    result = _run([_release("M6_V1")], [_nav("2026-06-12"), _nav("2026-12-11")],
                  month_endpoints={"items": [{**_month_receipt(), **change}]})
    assert result["excluded"] == {"WAITING_CALENDAR": 1}


def test_missing_month_endpoint_nav_does_not_roll_back():
    result = _run([_release("M6_V1")], [_nav("2026-06-12"), _nav("2026-12-10")],
                  month_endpoints={"items": [_month_receipt()]})
    assert result["excluded"] == {"WAITING_NAV": 1}


@pytest.mark.parametrize(("path", "bad"), [
    ("carried", True), ("publication_type", "PREVIEW"), ("owner_hash", digest("other")),
    ("identity.owner_hash", "other"), ("identity.snapshot_verified", False), ("identity.ex_ante_eligible", False),
    ("identity.materials_input_hash", None), ("identity.target_date", "2026-06-16"),
    ("original.source.kind", "RETROSPECTIVE"), ("original.fund_code", "017437"),
    ("analysis.review.factors", []), ("analysis.decision", "DOWN"), ("analysis.packet_hash", "other"),
    ("analysis.identity", "other"), ("analysis.output_kind", "ESTIMATED_OUTLOOK"),
    ("analysis.evaluated_at", "2026-06-13T14:00:00+08:00"),
    ("analysis.information_cutoff", "2026-12-01T00:30:00+08:00"),
    ("analysis.source_cutoff", "2026-06-13T00:30:00+08:00"), ("analysis.source_cutoff", "2026-06-12T00:30:00"),
    ("adopted_at", datetime(2026, 6, 15, 0, 0, tzinfo=ZONE)),
    ("adopted_at", datetime(2026, 12, 18, 0, 0, tzinfo=ZONE)),
])
def test_rejects_wrong_scope_late_changed_or_conditional(path, bad):
    row = _release()
    node = row
    parts = path.split(".")
    for key in parts[:-1]:
        node = node[key]
    node[parts[-1]] = bad
    result = _run([row])
    assert result["status"] == "NO_VERIFIED_SAMPLES" and result["sample_count"] == 0
    assert result["excluded"] == {"UNVERIFIED_FORECAST": 1}


@pytest.mark.parametrize(("navs", "expected"), [
    ([], "WAITING_NAV"), ([_nav("2026-06-15", "0")], "INVALID_NAV"),
    ([_nav("2026-06-15", "NaN")], "INVALID_NAV"), ([_nav("2026-06-15", content_hash="")], "INVALID_NAV"),
    ([_nav("2026-06-15", observed_at=CUTOFF + timedelta(seconds=1))], "INVALID_NAV"),
    ([_nav("2026-06-15", "1.1"), _nav("2026-06-15", "1.2", source_code="DBFUND_OFFICIAL_NAV")], "NAV_CONFLICT"),
])
def test_missing_late_or_conflicting_nav_is_not_an_observation(navs, expected):
    result = _run([_release()], [_nav("2026-06-12"), *navs])
    assert result["excluded"] == {expected: 1}
    assert result["sample_count"] == 0


def test_due_date_excludes_today_and_defers_heavy_archives():
    rows = [_release(start="2026-12-17"), _release(rid="r2", start="2026-12-18"),
            {**_release(rid="r3"), "kind": "ESTIMATED_OUTLOOK"},
            {**_release(rid="r4"), "bytes": history.READ_BUDGET + 1}]
    assert _run(rows)["excluded"] == {"NOT_DUE": 2, "NO_DATED_DIRECTION": 1, "READ_LIMIT": 1}


def test_calendar_proof_required_for_longer_period():
    row = _release("T5_V1")
    row["original"]["period"].pop("calendar_hash")
    assert _run([row])["excluded"] == {"UNVERIFIED_FORECAST": 1}


def test_many_overlapping_periods_are_still_weak_evidence():
    rows = [{"base": f"2026-11-{n:02d}", "actual_date": f"2026-12-{n:02d}", "actual": "UP", "decision": "UP"}
            for n in range(1, 16)]
    assert history._stats(rows)["nonoverlapping"] == 1
    assert history._stats(rows)["small_sample"] is True


def test_failure_hides_connection_details_and_returns_unknown_not_zero():
    class Unavailable:
        def execute(self, *_args):
            raise SQLAlchemyError("private-data")

    result = history.factor_history(CODE, owner_hash=OWNER, cutoff=CUTOFF, connection=Unavailable())
    assert "private-data" not in str(result)
    assert result["status"] == "WAITING_HISTORY" and result["horizons"]["T1"]["match_pct"] is None


def test_refuses_unknown_fund_owner_or_naive_cutoff():
    examples = [("000001", OWNER, CUTOFF), (CODE, "bad", CUTOFF), (CODE, OWNER, CUTOFF.replace(tzinfo=None))]
    for code, owner, cutoff in examples:
        with pytest.raises(ValueError, match="SCOPE_OR_CUTOFF"):
            history.factor_history(code, owner_hash=owner, cutoff=cutoff)
