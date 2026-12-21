"""小样本检查，不依赖本机实际账户、正式派发或真实历史文件。"""

import json
from copy import deepcopy
from datetime import datetime
from decimal import Decimal

import pytest
from app.services import fund_008888_budget_trial as trial
from app.services.fund_daily_analysis import PERIODS

PACKET = {"scope": "ISOLATED_REPLAY", "batch_key": "case", "published": False}
AT = datetime.fromisoformat("2026-12-19T00:30:00+08:00")


def sample():
    return {"batch_key": "case", "periods": [
        dict(horizon=h, direction="UP", confidence="LOW", support="up", against="down",
             reason="test", flip="counterfactual", gap="missing") for h in PERIODS],
            "advice": dict(decision="HOLD", new_funds="KEEP_PLAN", reason="test",
                           missing=["missing"], reassessment_conditions=["test"])}


def test_disagreement_and_unclear_directions_cannot_be_voted_into_a_signal():
    a, b, c = sample(), sample(), sample()
    b["periods"][1]["direction"] = "DOWN"
    c["periods"][3]["direction"] = "UNRESOLVED"
    assert trial.review_check(PACKET, c)["conditional_periods"] == 3
    result = trial.compare(PACKET, [a, b, c])
    assert result["unresolved"] == [PERIODS[1], PERIODS[3]]
    assert result["formal_periods"] == 0 and not result["accepted"]
    assert not trial.compare(PACKET, [a, a])["accepted"]


def test_redemption_calendar_cannot_be_inferred_from_t_plus_n():
    packet = {**PACKET, "events": {"events": [["2026-12-18", "费率", "赎回生效后T＋7日内划款"]]}}
    review = sample()
    for wording in ["7个工作日", "7个自然日"]:
        review["advice"]["reason"] = "赎回生效后" + wording + "内划款"
        assert trial.review_check(packet, review)["review_issues"] == ["REDEMPTION_DAYS_REQUIRE_ORIGINAL_TEXT"]
    review["advice"]["reason"] = "赎回生效后T+7日内划款"
    assert trial.review_check(packet, review)["review_issues"] == []


@pytest.mark.parametrize("fault", ["wrong_batch", "empty", "duplicate", "confidence", "flip", "trade", "no_gap"])
def test_incomplete_review_rejected(fault):
    r = sample()
    if fault == "wrong_batch":
        r["batch_key"] = "other"
    elif fault == "empty":
        r["periods"] = []
    elif fault == "duplicate":
        r["periods"][1] = r["periods"][0]
    elif fault == "confidence":
        r["periods"][0]["confidence"] = "CERTAIN"
    elif fault == "flip":
        r["periods"][0]["flip"] = "  "
    elif fault == "trade":
        r["advice"]["decision"] = "EXECUTE"
    else:
        r["advice"]["missing"] = []
    with pytest.raises(ValueError, match="CHIP_REPLAY_"):
        trial.review_check(PACKET, r)


def test_recompute_checks_archive_date_dimension_and_total(tmp_path, monkeypatch):
    monkeypatch.setattr(trial, "ROOT", tmp_path)
    path = tmp_path / "rating-008888-composite-202611/dossier.json"
    path.parent.mkdir()
    entry = dict(share_class="C", as_of_date="2026-11-30", verified_at="2026-12-10T21:00:00+08:00",
                 research_archive={"sha256": "a" * 64})
    path.write_text(json.dumps({"entries": [entry]}), encoding="utf-8")
    monkeypatch.setattr(trial, "_read", lambda *_: {})
    monkeypatch.setattr(trial, "archive_root", lambda: tmp_path)
    monkeypatch.setattr(trial, "rating_breakdown", lambda *a, **kw: {"kind": "test"})
    monkeypatch.setattr(trial, "calculate", lambda b: dict(score="45.5", point_weight="75",
                        dimensions={"execution": {"candidate": "64.065"}}))
    base = dict(asOfDate=entry["as_of_date"], fundCode="008888", score="45.50", ratingRef="case",
                pointWeight=75, readBack=True)
    block = dict(newRule={"items": [base]}, readback=[
        {**base, "dimensions": [{"key": "efficiency", "name": "tracking", "score": "64.07"}]}])
    assert Decimal(trial.recalculate(block, AT)["score"]) == Decimal("45.5")
    for test in ("dimension", "total", "late"):
        bad = deepcopy(block)
        if test == "total":
            bad["newRule"]["items"][0]["score"] = "45.8"
        elif test == "dimension":
            bad["readback"][0]["dimensions"][0]["score"] = "64.06"
        else:
            entry["verified_at"] = "2026-12-19T00:30:01+08:00"
            path.write_text(json.dumps({"entries": [entry]}), encoding="utf-8")
        with pytest.raises(ValueError, match="CHIP_REPLAY_RATING"):
            trial.recalculate(bad, AT)


def test_policy_newer_than_cutoff_and_untimed_announcements(tmp_path, monkeypatch):
    monkeypatch.setattr(trial, "verify_raw", lambda *_: None)
    event = dict(record={"business_eligible": True, "published_date": "2026-12-18",
                         "title": "title", "points": ["detail"]},
                 received_at="2026-12-19T00:45:00+08:00", raw_path="p", raw_sha256="v", listed_date="2026-12-18")
    sources = {"policy-check": {"summary": "policy", "sources": []}, "checked-events": {
        "cutoff": AT.isoformat(), "items": [{**event, "public_time_hint": at} for at in
        (None, "2026-12-19T00:29:10+08:00", "2026-12-19T00:30:01+08:00")]}}
    end = AT.replace(hour=1)
    assert trial._events(sources.get, AT, end)["withheld"] == 2
    sources["policy-check"]["sources"].append(dict(raw_path="x", raw_sha256="y", published_date="2026-12-20"))
    with pytest.raises(ValueError, match="POLICY_LATE"):
        trial._events(sources.get, AT, end)
