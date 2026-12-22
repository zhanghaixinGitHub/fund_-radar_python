"""三只基金的第二阶段流程。输入及回执仅在临时目录，所有测试均不连接服务。"""

import json
from copy import deepcopy
from hashlib import sha256
from types import SimpleNamespace

import pytest
from app.commands import fund_daily_analysis as cli
from app.services import fund_daily_analysis as phase
from app.services import fund_daily_topics as topics
from app.services.direction_1d_protocol import digest
from app.services.fund_daily_evidence import validate_reading_evidence
from app.services.fund_materials_store import versioned_save
from app.services.prediction_daily_guidance import scheduled_information_cutoff
from app.services.prediction_review_v2 import FundAnalysis, validate_cross_horizons
from tests.test_fund_daily_quality import AT, CODE, state_for


def inputs(code):
    state = state_for(code)
    window = state["window"]
    return {"fund_code": code, "window": window, "documents": [],
            "information_cutoff": scheduled_information_cutoff(window, code).isoformat()}


def make_review(data, *, horizon="T1"):
    code = data["fund_code"]
    statuses = dict.fromkeys(topics.TOPICS[code], "NEW_VERIFIED")
    draft = {"horizon": horizon, "fund_code": code, "checks": {"pricing": {"status": "LIMITED"}}}
    template = cli.prepare(data, reviews=[draft], statuses=statuses)
    section = template["fund_analysis"][horizon]
    for name, item in section["topics"].items():
        item.update(refs=["source"], effect=f"{name}对本周期方向的实际影响仍需核实。")
    section["gap_cases"] = dict.fromkeys(section["gap_cases"], 0)
    case = SimpleNamespace(kind="EVIDENCE_GAP", refs=["source"], plausibility="PLAUSIBLE", direction_effect="WEAKER")
    review = SimpleNamespace(fund_code=code, horizon=horizon, fund_analysis=FundAnalysis.model_validate(section),
                             sensitivity_cases=[case], reading=[SimpleNamespace(ref="source")],
                             checks={"pricing": SimpleNamespace(status="LIMITED", refs=["source"])})
    return review, template


@pytest.mark.parametrize("horizon", phase.PERIODS)
def test_missing_nav_version_needs_independent_case_at_each_horizon(horizon):
    data = inputs("008888")
    data["source_manifest"] = {"unregistered_nav_dates": ["2026-12-21"]}
    review, template = make_review(data, horizon=horizon)
    assert "nav_version" in template["fund_analysis"][horizon]["gap_cases"]
    phase.validate_period(data, review)
    review.fund_analysis.gap_cases.pop("nav_version")
    with pytest.raises(ValueError, match="DAILY_ANALYSIS_GAP_MAPPING:nav_version"):
        phase.validate_period(data, review)


@pytest.mark.parametrize("code", sorted(topics.TOPICS))
def test_profiles_keep_previous_date_and_expand_once(code):
    data = inputs(code)
    old = {**data["window"], "window_open_at": "2026-12-16T00:00:00+08:00"}
    assert not topics.requirements(code, old)
    current = topics.requirements(code, data["window"])
    assert len(current) == len({r["id"] for r in current}) == 4 + int(code == CODE)
    assert all(row["timing"] == "known_at_cutoff" for row in current)
    assert {r["id"][9:] for r in current if r["id"].startswith("analysis_")} == set(topics.TOPICS[code])
    assert not topics.requirements("001234", data["window"])


def test_chip_priorities_keep_all_rows_and_do_not_elevate_discussion():
    window = inputs("008888")["window"]
    items = [{"field": k} for k in ("discovery_discussion", "CLOSE:000001.SZ", "CLOSE:688001.SH",
                                    "CLOSE:980017.SZ", "analysis_breadth", "TARGET:159995")]
    rows = topics.prioritize(items, "008888", window, {"watch": [{"security": "688001.SH"}]})
    assert [r["field"] for r in rows] == ["CLOSE:980017.SZ", "TARGET:159995", "CLOSE:688001.SH",
                                         "analysis_breadth", "CLOSE:000001.SZ", "discovery_discussion"]


@pytest.mark.parametrize("code", ["002112", "008888"])
def test_missing_real_inputs_create_per_horizon_gaps(code):
    data = inputs(code)
    review, result = make_review(data)
    assert result["metrics"]["gaps"]
    assert any(key.startswith("metric.") for key in review.fund_analysis.gap_cases)
    assert any(key.startswith("item.") for key in review.fund_analysis.gap_cases)
    assert phase.validate_period(data, review)["basis_hash"] == result["basis_hash"]
    assert not any(v is not None for v in result["fund_analysis"]["T5_V1"]["gap_cases"].values())
    assert "check.pricing" not in result["fund_analysis"]["T5_V1"]["gap_cases"]


@pytest.mark.parametrize(("change", "reason"), [
    ("omitted", "GAP_MAPPING"), ("stale", "ANALYSIS_CHANGED"), ("unread", "UNREAD_TOPIC"),
    ("future", "NOT_EVIDENCE"), ("no_index", "CASE_MISSING"), ("negative", "CASE_MISSING"),
    ("unknown", "CAN_REVERSE"), ("opposite", "CAN_REVERSE"), ("unrelated", "UNRELATED_GAP"),
    ("verified", "TOPIC_HAS_GAPS"), ("no_topic", "TOPICS_REQUIRED"),
])
def test_gaps_must_be_matched_to_real_consequences(change, reason):
    data = inputs("008888")
    review, _ = make_review(data)
    section = review.fund_analysis
    case = review.sensitivity_cases[0]
    if change == "omitted":
        section.gap_cases.pop("check.pricing")
    elif change == "stale":
        section.basis_hash = "a" * 64
    elif change == "unread":
        section.topics["breadth"].refs = ["unread-document"]
    elif change == "future":
        case.kind = "FUTURE_RISK"
    elif change in {"negative", "no_index"}:
        section.gap_cases["check.pricing"] = -1 if change == "negative" else 1
    elif change == "unknown":
        case.direction_effect = "UNKNOWN"
    elif change == "opposite":
        case.direction_effect = "REVERSES"
    elif change == "unrelated":
        review.reading.append(SimpleNamespace(ref="unrelated"))
        case.refs = ["unrelated"]
    elif change == "verified":
        section.topics["risk"].status = "VERIFIED"
    elif change == "no_topic":
        del section.topics["risk"]
    with pytest.raises(ValueError, match=reason):
        phase.validate_period(data, review)


def test_four_horizons_calculate_once_per_stage_and_reopen_files_between_stages(monkeypatch):
    calls = []
    data = inputs(CODE)
    monkeypatch.setattr(phase, "_compute", lambda *args: calls.append(args[0]) or {"gaps": []})
    for _ in range(2):
        with phase.analysis_pass():
            results = [phase.calculate(data) for _ in phase.PERIODS]
            assert len({r["basis_hash"] for r in results}) == 1
    assert calls == [CODE, CODE]
    with pytest.raises(ValueError, match="INPUT_FIELDS"):
        phase.calculate(data, {"risk_refs": {}})
    data["information_cutoff"] = "2026-12-17T08:00:00+08:00"
    with pytest.raises(ValueError, match="CUTOFF"):
        phase.calculate(data)


def test_allocation_shift_reversal_and_unverified_claims(monkeypatch):
    data = inputs("002112")
    period = {"refs": ["source"], "confidence_cap": "LOW", "direction_unstable": True, "scenarios": {"lower": {}}}
    monkeypatch.setattr(phase, "_compute", lambda *_: {"horizons": {"T1": period}, "report": {"age": 2}, "gaps": []})
    review, _ = make_review(data)
    with pytest.raises(ValueError, match="REVERSAL_CASE"):
        phase.validate_period(data, review)
    future = SimpleNamespace(kind="FUTURE_RISK", refs=["source"], direction_effect="REVERSES")
    review.sensitivity_cases.append(future)
    phase.validate_period(data, review)
    review.fund_analysis.confidence = "HIGH"
    with pytest.raises(ValueError, match="CONFIDENCE_TOO_HIGH"):
        phase.validate_period(data, review)
    review.fund_analysis.confidence = "LOW"
    period["scenarios"] = {}
    review.fund_analysis.basis_hash = phase.calculate(data)["basis_hash"]
    with pytest.raises(ValueError, match="SCENARIOS_REQUIRED"):
        phase.validate_period(data, review)


def test_ledger_cannot_mark_pending_fact_verified_before_adoption_and_on_readback(tmp_path, monkeypatch):
    from app.services import fund_exposure_common

    monkeypatch.setattr(fund_exposure_common, "PROJECT", tmp_path)
    evidence = tmp_path / "receipt.txt"
    evidence.write_bytes(b"published evidence")
    code = "002112"
    state, data = state_for(code), inputs(code)
    reports = []
    for h in phase.PERIODS:
        review, _ = make_review(data, horizon=h)
        section = review.fund_analysis.model_dump()
        reports.append({"analysis": {"review": {"horizon": h, "decision": "DOWN", "fund_code": code,
                                                 "fund_analysis": section,
                                                 "period_assessment": {"missing_effect": "仅降低把握"}}}})
    prepared = {"archive": {"cases": reports}}
    rows = [{"field": "analysis_" + k, "fund_code": code, "status": "NEW_VERIFIED", "attempted_at": AT.isoformat(),
             "evidence_sha256": sha256(evidence.read_bytes()).hexdigest(), "evidence_ref": str(evidence),
             "public_sources": [{"url": "https://example.org/report", "published_date": "2026-11-08"}],
             "observations": {"gap_effect": "QUALIFY"}}
            for k in topics.TOPICS[code]]

    def save_rows():
        versioned_save(tmp_path / "supplement-funds" / f"{code}.json",
                       {"job_id": "only-job", "window": state["window"], "items": rows})

    save_rows()
    phase.before_adoption(tmp_path, state, prepared)
    ledger = {"topics": dict.fromkeys(topics.TOPICS[code], "NEW_VERIFIED")}
    result = phase.readback_analysis(data, reports, ledger)
    assert phase.receipt_valid(code, {"analysis": result})
    rows[-1]["status"] = "NOT_ATTEMPTED"
    save_rows()
    with pytest.raises(ValueError, match="NOT_CHECKED"):
        phase.before_adoption(tmp_path, state, prepared)
    rows[-1]["status"] = ledger["topics"]["peers"] = "ACCESS_REQUIRED"
    save_rows()
    with pytest.raises(ValueError, match="UNRESOLVED_TOPIC"):
        phase.before_adoption(tmp_path, state, prepared)
    with pytest.raises(ValueError, match="UNRESOLVED_TOPIC"):
        phase.readback_analysis(data, reports, ledger)
    evidence.write_bytes(b"another report")
    with pytest.raises(ValueError, match="PROOF_CHANGED"):
        phase.before_adoption(tmp_path, state, prepared)


def test_intraday_only_for_auxiliary_scope():
    doc = {"id": "us", "kind": "REGULAR_INTRADAY"}
    with pytest.raises(ValueError, match="INTRADAY_AUXILIARY_ONLY"):
        validate_reading_evidence({"fund_code": CODE, "documents": [doc]}, [{"kind": "DOCUMENT", "ref": "us"}], AT)


def test_review_hash_is_shared_but_period_reasons_are_separate():
    one, _ = make_review(inputs("002112"))
    other = deepcopy(one)
    other.horizon = "T5_V1"
    other.fund_analysis.basis_hash = "0" * 64
    with pytest.raises(ValueError, match="DIFFERS_BETWEEN_PERIODS"):
        validate_cross_horizons([one, other])


def test_cli_reads_frozen_input_without_changing_it(tmp_path, monkeypatch, capsys):
    from app.services import prediction_trial_v2

    monkeypatch.setattr(prediction_trial_v2, "PROJECT", tmp_path)
    path = tmp_path / ".local-runs/round/sources/funds/002112/T1/input.json"
    data = inputs("002112")
    versioned_save(path, {"input": data, "format": "CODEX_FUND_INPUT_V1", "input_hash": digest(data)})
    before = path.read_bytes()
    monkeypatch.setattr("sys.argv", ["analysis", "--input", str(path)])
    cli.main()
    report = json.loads(capsys.readouterr().out)
    assert report["fund_code"] == "002112" and report["metrics"]["gaps"] == ["ALLOCATION_REPORT_REQUIRED"]
    assert set(report["fund_analysis"]) == set(phase.PERIODS)
    assert path.read_bytes() == before
