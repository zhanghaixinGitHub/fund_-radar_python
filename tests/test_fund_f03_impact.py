"""T16 交付独立性、专项重算、预测与本人建议的时间隔离。"""

from copy import deepcopy
from datetime import datetime
from types import SimpleNamespace

import pytest
from app.commands.fund_daily_f03_review import CUT, cases, example, gap, packet, review
from app.services.direction_1d_protocol import digest
from app.services.fund_daily_analysis import PERIODS
from app.services.fund_daily_quality import check_forecast_inputs
from app.services.fund_f03_impact import (
    OUTPUTS,
    evaluate,
    impacts,
    public_facts,
    readback,
    report,
    review_period,
    verify_execution,
    verify_rating,
)
from app.services.fund_f03_us import sample_input


def test_fixture_is_replayable_with_no_production_approval():
    result = review()
    assert result["production_accepted"] == 0 and result["evidence_eligible"] is False
    assert result["T16"]["trial_only_directions"] == 3
    assert result["T14"]["periods"] == 4
    assert result == review()


def test_all_seven_outputs_are_independent():
    result = readback(packet(), cases(), job_id="trial")
    summary = result["outputs"]
    assert set(summary) == set(OUTPUTS)
    assert {k for k, v in summary.items() if not v["eligible"]} == {"T5_V1", "outcome"}
    assert summary["T5_V1"]["unresolved"] == ["profit"]
    assert summary["T1"]["risks"] == ["next_nav"]
    assert "community" in summary["T20_V1"]["weaker"]
    assert result["formal_count"] == 3 and len(result["periods"]) == 4


@pytest.mark.parametrize("kind", ["完整分", "部分分", "估算分"])
def test_rating_block_preserves_reference_results_and_binds_readback(kind):
    from app.services.fund_daily_quality_readback import _f03_passed

    coverage = dict(kind=kind, as_of="2026-11-30")
    assessment = dict(outputs=impacts([gap("basis", "OCCURRED", {"rating": "BLOCK"})], CUT))
    if kind == "完整分":
        with pytest.raises(ValueError, match="RATING_EVIDENCE"):
            verify_rating(coverage, assessment)
        assessment["outputs"] = impacts([], CUT)
    verify_rating(coverage, assessment)
    result = dict(rating=coverage, release=dict(analysis=dict(f03=assessment)))
    state = {"f03_preparation": {}}
    assert not _f03_passed(state, result)
    assessment["execution_hash"] = digest("execution")
    assert _f03_passed(state, result)
    coverage["as_of"] = "2026-10-30"
    assert not _f03_passed(state, result)


def test_future_and_unavailable_forum_cannot_block_a_period():
    rows = [gap("nav", "FUTURE", {"T1": "UNKNOWN"}, status="NOT_PUBLISHED"),
            gap("forum", "AUXILIARY", {"M6_V1": "LOWER"}, status="ACCESS_REQUIRED")]
    assert all(v["eligible"] for v in impacts(rows, CUT).values())
    rows[0]["event_at"] = CUT.isoformat()
    with pytest.raises(ValueError, match="FUTURE_FACT"):
        impacts(rows, CUT)


@pytest.mark.parametrize("status", ["REVIEW_REQUIRED", "NEW_VERIFIED"])
def test_forum_label_cannot_become_required_even_if_read(status):
    row = gap("forum", "AUXILIARY", {"M6_V1": "BLOCK"}, status=status)
    row.update(receipt_id="sample", ref="sample")
    with pytest.raises(ValueError, match="AUXILIARY_SCOPE"):
        impacts([row], CUT)


@pytest.mark.parametrize("key", OUTPUTS)
def test_missing_required_field_stays_visible_for_only_the_assigned_result(key):
    row = gap("missing", "OCCURRED", {key: "BLOCK"}, status="NOT_ATTEMPTED")
    assert {k for k, v in impacts([row], CUT).items() if not v["eligible"]} == {key}


def test_missing_profit_blocks_only_the_corresponding_formal_direction():
    data = packet()
    five = cases()[1]["analysis"]["review"]
    five["decision"] = "UP"
    with pytest.raises(ValueError, match="DIRECTION_BLOCKED:T5_V1"):
        review_period(data, five)
    five["output_kind"] = "CONDITIONAL_OUTLOOK"
    assert not review_period(data, five)["official"]
    assert review_period(data, cases()[0]["analysis"]["review"])["official"]


@pytest.mark.parametrize("horizon", range(4))
def test_no_counter_cannot_be_replaced_by_other_horizon(horizon):
    data = packet()
    records = cases()
    row = records[horizon]["analysis"]["review"]
    row.update(decision="DOWN", strongest_counter=["down"], output_kind="CONDITIONAL_OUTLOOK")
    with pytest.raises(ValueError, match="COUNTER_REQUIRED"):
        readback(data, records, job_id="trial")


@pytest.mark.parametrize("effect", ["UNKNOWN", "REVERSES"])
def test_unresolved_realized_flip_is_not_a_future_risk(effect):
    row = cases()[0]["analysis"]["review"]
    case = dict(kind="EVIDENCE_GAP", plausibility="PLAUSIBLE", direction_effect=effect)
    row["sensitivity_cases"] = [case]
    with pytest.raises(ValueError, match="FLIP_RISK"):
        review_period(packet(), row)
    case["kind"] = "FUTURE_RISK"
    assert review_period(packet(), row)["official"]


def test_cutoff_quality_guard_and_replay_do_not_accept_changed_inputs():
    data = packet()
    data["window"] = {"window_open_at": "2026-12-17T00:00:00+08:00"}
    row = cases()[0]["analysis"]["review"]
    row["fund_analysis"]["confidence"] = "HIGH"
    review_row = SimpleNamespace(model_dump=lambda **kw: row, decision="UP")
    with pytest.raises(ValueError, match="ALLOCATION_CONFIDENCE"):
        check_forecast_inputs(data, review_row, CUT)
    data["f03_research"]["facts"]["assets"]["stock"] = 43
    with pytest.raises(ValueError, match="RESEARCH_CHANGED"):
        report(data)
    with pytest.raises(ValueError, match="READBACK_BATCH"):
        readback(data, cases(), job_id="other")


def test_unverified_actual_source_and_calendar_gaps_remain_distinct():
    data = example("008888")
    del data["nav"]["ref"]
    assessment = evaluate("008888", CUT, data, [])
    assert all(not assessment["outputs"][k]["eligible"] for k in ("rating", *PERIODS))
    assert assessment["outputs"]["advice"]["eligible"]


def test_us_cross_market_readback_is_separate_from_prediction():
    data = sample_input()
    public = public_facts("017437", data)
    cutoff = datetime.fromisoformat(data["information_cutoff"])
    assert "owner_scope" not in public and "advice_as_of" not in public
    assert all("cross_market" not in p for p in public["periods"].values())
    result = evaluate("017437", cutoff, public, [])
    assert all(result["outputs"][p]["eligible"] for p in PERIODS)
    assert len(result["outputs"]["advice"]["blocked"]) == 24
    binding = digest("test-account")
    executed = dict(binding=binding, version=digest("v1"), status="VERIFIED", checked_at=data["advice_as_of"],
                    code="017437", cross_market={period: {k: digest(v) for k, v in item["cross_market"].items()}
                                                 for period, item in data["periods"].items()})
    broken = deepcopy(executed)
    del broken["cross_market"]["T1"]["fees"]
    with pytest.raises(ValueError, match="CROSS_MARKET_READBACK"):
        verify_execution(dict(broken, receipt_hash=digest(broken)), binding, "017437", cutoff, result)
    verify_execution(dict(executed, receipt_hash=digest(executed)), binding, "017437", cutoff, result)
    assert result["outputs"]["advice"]["eligible"]
    assert public == public_facts("017437", data)


def test_unsupported_halt_does_not_release_old_quote():
    data = sample_input()
    cutoff = datetime.fromisoformat(data["information_cutoff"])
    data["closes"][-3]["status"] = "HALTED"
    assessment = evaluate("017437", cutoff, public_facts("017437", data), [])
    assert all(not assessment["outputs"][p]["eligible"] for p in PERIODS)
