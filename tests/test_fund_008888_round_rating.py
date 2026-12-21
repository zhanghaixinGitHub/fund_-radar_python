"""只用隔离样例验证演练评分、权重、原件月份和临时读回，不连接账户库。"""

from contextlib import nullcontext
from copy import deepcopy
from datetime import timedelta

import pytest
from app.services import fund_008888_round_rating as trial
from app.services.direction_1d_protocol import digest
from app.services.fund_008888_daily_scope import CODE, FIRST
from app.services.fund_evidence_index import Scope
from app.services.fund_f03_rating import _compute, _example


def _fixture():
    scope = Scope(digest("owner"), CODE, "new-job", FIRST.isoformat())
    bundle = _example(CODE)
    bundle["reviewed_document"]["observations"]["execution"] = dict(
        as_of="2026-09-30", sources=["fixture"],
        values=dict(daily_changes=[["2026-09-29", "0.001"], ["2026-09-30", "-0.001"]]))
    result = dict(_compute(CODE, bundle), checked_at=FIRST.isoformat())
    plan = dict(fund_code=CODE, as_of=bundle["as_of_date"], missing=["dividend", "cash_rate"],
                maintenance=dict(checks={"cash_rate": {"status": "NO_PERMISSION"}}))
    prior = dict(fund_code=CODE, owner_hash=scope.owner_hash, value=deepcopy(result["public"]),
                 read_back=True, batch_id="old", published_at=(FIRST - timedelta(days=2)).isoformat(),
                 version=digest(["old", result["public"]]))
    return scope, plan, result, prior


def test_recalculated_coverage_and_reference_are_distinct():
    scope, plan, result, prior = _fixture()
    output = trial._render(scope, FIRST, plan, result, prior)
    assert output["status"] == "ESTIMATED" and output["score"] == result["calculation"]["score"]
    assert output["weights"] == dict(measured_pct="10", carried_pct="25", default_pct="65",
                                     interval_pct="0", missing_pct="0")
    assert output["prior_read_back"] and not output["published"] and not output["formal"]
    assert output["pending"] == ["cash_rate", "dividend"] and len(output["gaps"]) == 4
    assert len(output["dimensions"]) == 5
    assert output["dimensions"][0]["state"] == "沿用 2026-09-30 实测"
    assert output["dimensions"][1]["state"] == "默认分"
    assert scope.owner_hash not in str(output) and scope.batch_id not in str(output)


def test_no_prior_does_not_invent_a_publication():
    scope, plan, result, _ = _fixture()
    out = trial._render(scope, FIRST, plan, result, None)
    assert out["score"] == result["calculation"]["score"]
    assert not out["prior_read_back"] and out["sources"]["previous"] is None
    assert "缺同版" in out["gaps"][0] and not out["formal"]


@pytest.mark.parametrize("change", [
    {"published_at": (FIRST + timedelta(seconds=1)).isoformat()}, {"owner_hash": digest("other")},
    {"read_back": False}, {"version": "unverified"}, {"batch_id": "new-job"}, {"fund_code": "002112"},
    {"value": {"score": "99.9"}},
])
def test_reject_wrong_prior(change):
    scope, plan, result, prior = _fixture()
    with pytest.raises(ValueError):
        trial._render(scope, FIRST, plan, result, dict(prior, **change))


@pytest.mark.parametrize("field", ["coverage", "state", "weight", "score", "month", "cutoff", "rank"])
def test_reject_inconsistent_computation(field):
    scope, plan, result, prior = _fixture()
    if field == "coverage":
        result["coverage"]["measured_pct"] = "0"
    if field in {"state", "weight"}:
        result["calculation"]["dimensions"]["execution"][field] = "changed"
    if field == "score":
        result["calculation"]["score"] = "wrong"
    if field == "month":
        plan["as_of"] = "2026-10-30"
    if field == "cutoff":
        result["checked_at"] = (FIRST + timedelta(seconds=1)).isoformat()
    if field == "rank":
        plan["maintenance"].update(return_basis="REPLAY_ADJUSTED_NAV",
                                   checks={"adjusted_return": {"status": "CHECKED", "result": {"score": "10"}}})
        result["calculation"]["dimensions"]["return"]["state"] = "当期"
        result["public"]["dimensions"][1]["explanation"] = "取值状态：当期。"
        result["public"]["scoreCoverage"].update(pointWeight="35", missingWeight="65")
        result["coverage"] = trial.rating_breakdown(CODE, result["public"])
        prior = None
    with pytest.raises(ValueError):
        trial._render(scope, FIRST, plan, result, prior)


def test_zero_current_evidence_is_not_a_score():
    bundle = _example(CODE)
    bundle["reviewed_document"]["observations"] = {}
    with pytest.raises(ValueError, match="NO_CURRENT_MEASUREMENT"):
        _compute(CODE, bundle)


@pytest.fixture()
def staged(tmp_path, monkeypatch):
    scope, plan, result, prior = _fixture()
    root = tmp_path / "project"
    directory = root / ".local-runs" / "daily-prediction-20261220-fund-008888"
    ref = {"sha256": digest("artifact")}
    options = {"dossier_ref": ref, "month_end": plan["as_of"]}
    record = dict(raw_input_id=ref["sha256"], bundle={"verified_at": FIRST.isoformat()}, as_of=plan["as_of"])
    monkeypatch.setattr(trial, "PROJECT", root)
    monkeypatch.setattr(trial, "check_storage", lambda: None)
    monkeypatch.setattr(trial, "read", lambda *_: {"scope_selection": {"ranked": [{"fund_code": CODE}]}})
    monkeypatch.setattr(trial, "scope_of", lambda *_: scope)
    monkeypatch.setattr(trial, "_owner", lambda *_: None)
    monkeypatch.setattr(trial, "_session", nullcontext)
    monkeypatch.setattr(trial, "dossier", lambda *_: (ref, record))
    monkeypatch.setattr(trial, "plan_rating", lambda *a, **k: plan)
    monkeypatch.setattr(trial, "archive_root", lambda: tmp_path)
    monkeypatch.setattr(trial, "calculate_rating", lambda *a, **k: result)
    monkeypatch.setattr(trial, "read_rating", lambda *_: prior)
    return directory, options, record


def test_reuse_prepared_dependencies_readback_only_in_scratch(staged, tmp_path, monkeypatch):
    directory, options, _ = staged
    monkeypatch.setattr(trial, "AccountReaders", lambda *_: pytest.fail("must reuse prepared inputs"))
    report = trial.review(directory, FIRST, options=options)
    assert report["read_back"] and report["prior_read_back"] and report["score"] is not None
    assert not directory.exists() and not list(tmp_path.iterdir())


@pytest.mark.parametrize("field", ["ref", "month", "future", "readback"])
def test_tampering_does_not_fall_back_to_old_rating(staged, field, monkeypatch):
    directory, options, record = staged
    if field == "ref":
        options["dossier_ref"] = {"sha256": digest("another")}
    if field == "month":
        options["month_end"] = "2026-10-30"
    if field == "future":
        record["bundle"]["verified_at"] = (FIRST + timedelta(seconds=1)).isoformat()
    if field == "readback":
        monkeypatch.setattr(trial.json, "loads", lambda *_: {})
    report = trial.review(directory, FIRST, options=options)
    assert report["status"] == "REVIEW_REQUIRED" and report["score"] is None and not report["read_back"]


def test_wrong_folder_or_cutoff_rejected_before_loading(staged):
    directory, options, _ = staged
    with pytest.raises(ValueError):
        trial.review(directory.parent, FIRST, options=options)
    with pytest.raises(ValueError):
        trial.review(directory, FIRST + timedelta(minutes=1), options=options)
