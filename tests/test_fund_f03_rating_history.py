"""旧版五项摘要只在已发布的历史重演中逐字兼容。全程使用内存样例。"""

from copy import deepcopy
from decimal import Decimal
from types import SimpleNamespace

import pytest
from app.services import fund_rating_chip_composite as chip
from app.services import fund_rating_reviewed_snapshot as snapshot
from app.services.fund_rating_inputs import digest

END = "2026-11-30"
ALERTS = ["测试提醒一。", "测试提醒二。"]
OLD = "五项综合评分。估算分。跟踪质量沿用 2026-08-31 实测；同类收益排名默认分；下跌风险默认分；持仓集中度默认分。"
WEIGHT = "当期实测占 10%，历史沿用占 25%，默认估算占 65%。"


def _fixture(*, full=False):
    tracking_date = END if full else "2026-08-31"
    observations = {
        "execution": dict(as_of=tracking_date, sources=["合同"], values={
            "daily_changes": [["2026-08-28", "0.001"], [tracking_date, "-0.001"]]}),
        "fee": dict(as_of=END, sources=["费率"], values=dict(
            purchase="0", redemption="0", operation="0.9", disclosure_date="2026-09-01")),
    }
    if full:
        peers = [dict(code=code, name=code, start="1", end=end)
                 for code, end in zip([chip.CODE, "012630", "012970"], ["1.1", "1.2", "1.05"], strict=True)]
        observations["return"] = dict(as_of=END, sources=["净值"], values={
            "one_year": dict(start_date="2025-11-28", scope="样例", peers=peers),
            "three_year": dict(start_date="2023-11-30", scope="样例", peers=peers)})
        observations["risk"] = dict(as_of=END, sources=["指数"], values={
            "benchmarks": [dict(index="980017", drawdown="18"), dict(index="sample", drawdown="20")],
            "fund_drawdown": "16", "fund_drawdown_period": "三年"})
        observations["holdings"] = dict(as_of=END, sources=["持仓"], values={
            "report_date": "2026-09-30", "peers": [dict(code=chip.CODE, largest="3", top_ten="25"),
                                                  dict(code="012630", largest="4", top_ten="22")]})
    doc = dict(code=chip.CODE, as_of=END, revision=chip.REVISION, observations=observations)
    if not full:
        doc["alerts"] = ALERTS
    sha = digest(doc)
    bundle = dict(fund_code=chip.CODE, share_class="C", as_of_date=END, holding_date="2026-09-30",
                  data_dates={"fees": END}, reviewed_document=doc, research_archive={"sha256": sha})
    member = dict(fund_code=chip.CODE, bundle=bundle, evidence_hash=digest(bundle))
    method = dict(revision=chip.REVISION, approved_artifacts={chip.CODE: sha})
    batch = SimpleNamespace(status="PUBLISHED", input_snapshot=dict(method=method, members=[member]))
    calculated = chip.calculate(bundle)
    result = SimpleNamespace(fund_code=chip.CODE, status="SCORED", grade=None, score=Decimal(calculated["score"]),
                             public_evidence=deepcopy(chip.public_evidence(bundle, calculated)),
                             dimension_values={snapshot.KEYS[k]: row["candidate"]
                                               for k, row in calculated["dimensions"].items()})
    return result, batch


@pytest.mark.parametrize("full", [True, False])
def test_old_exact_text_and_new_weight_sentence_both_replay_without_mutation(full):
    result, batch = _fixture(full=full)
    old = "五项综合评分。五项均采用当期数据。" if full else OLD
    sentence = "当期实测占 100%，历史沿用占 0%，默认估算占 0%。" if full else WEIGHT
    alerts = "" if full else " ".join(ALERTS)
    assert result.public_evidence["summary"] == old + sentence + alerts
    snapshot.verify_result(result, batch)
    result.public_evidence["summary"] = old + alerts
    before = deepcopy((result, batch))
    snapshot.verify_result(result, batch)
    assert (result, batch) == before


@pytest.mark.parametrize("status", ["COMPLETE", "DRAFT", None])
def test_unpublished_batch_cannot_choose_previous_template(status):
    result, batch = _fixture()
    batch.status = status
    snapshot.verify_result(result, batch)
    result.public_evidence["summary"] = OLD + " ".join(ALERTS)
    with pytest.raises(ValueError, match="RESULT_MISMATCH"):
        snapshot.verify_result(result, batch)


@pytest.mark.parametrize("summary", [
    OLD, OLD + "额外结论", OLD + " ".join(reversed(ALERTS)), OLD.replace("08-31", "07-31") + " ".join(ALERTS),
    OLD + WEIGHT.replace("10%", "11%") + " ".join(ALERTS), OLD + WEIGHT + WEIGHT + " ".join(ALERTS),
    OLD + " ".join(ALERTS) + WEIGHT, OLD + " ".join(ALERTS) + " ", "", None,
])
def test_exact_old_and_current_wording_require_all_alerts_and_unchanged_weights(summary):
    result, batch = _fixture()
    result.public_evidence["summary"] = summary
    with pytest.raises(ValueError, match="RESULT_MISMATCH"):
        snapshot.verify_result(result, batch)


@pytest.mark.parametrize("change", ["total", "dimension", "metric", "source", "coverage", "type", "extra", "grade"])
def test_old_text_does_not_waive_any_other_field(change):
    result, batch = _fixture()
    public = result.public_evidence
    public["summary"] = OLD + " ".join(ALERTS)
    if change == "total":
        result.score += Decimal("0.1")
    elif change == "dimension":
        result.dimension_values["efficiency"] = "0"
    elif change == "metric":
        public["dimensions"][0]["metrics"][0]["value"] = "9.99"
    elif change == "source":
        public["dimensions"][0]["sources"] = ["其他合同"]
    elif change == "coverage":
        public["scoreCoverage"]["pointWeight"] = "11"
    elif change == "type":
        public["scoreCoverage"]["intervalDimensions"] = False
    elif change == "extra":
        public["unverified"] = True
    else:
        result.grade = "A"
    with pytest.raises(ValueError, match="RESULT_MISMATCH"):
        snapshot.verify_result(result, batch)
