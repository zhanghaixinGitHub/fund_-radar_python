"""使用内存 F02 索引和手工列出的对照包验证 T17，不访问网络和生产库。"""

from copy import deepcopy
from dataclasses import replace

import pytest
from app.commands.fund_daily_f03_review import gap
from app.repositories import fund_evidence_index as repo
from app.services import fund_f04_brief as brief
from app.services.direction_1d_protocol import canonical, digest
from app.services.fund_daily_analysis import PERIODS
from app.services.fund_evidence_index import inspect_use
from app.services.fund_f03_impact import report
from app.services.fund_stage5_equivalence import _metric, _visible, verify_equivalence

from test_fund_evidence_quotes import CODE, CUTOFF, SYMBOL
from test_fund_evidence_quotes import sample as sample
from test_fund_evidence_workflow import packets
from test_fund_evidence_workflow import trial as trial
from test_fund_f03_workflow import research as research
from test_fund_f04_brief import position, previous


@pytest.fixture
def case(research):
    s = research
    base = s.plan.assemble

    def assemble(scope, records):
        facts, items = base(scope, records)
        items.append(dict(items[0], id="repeat"))
        items.append(gap("next_nav", "FUTURE", {"T1": "LOWER"}, status="NOT_PUBLISHED"))
        items.append(dict(gap("missing", "OCCURRED", {"T5_V1": "UNKNOWN"}), event_at=None))
        return facts, items

    research_plan = replace(s.plan, assemble=assemble)
    data = research_plan.enrich(dict(s.record, window=dict(base_nav_date="2026-12-15", target_nav_date="2026-12-16")))
    inputs = packets(data)
    dates = {"T1": dict(base="2026-12-15", target="2026-12-16", status="BOUND")}
    for key in PERIODS:
        if key == "T1":
            continue
        policy = dict(horizonId=key, baseNavDate="2026-12-15", startDate="2026-12-16", estimated=key == "M6_V1")
        inputs[key]["input"]["dates"] = policy
        inputs[key]["input_hash"] = digest(inputs[key]["input"])
        dates[key] = policy
    manifest = research_plan.freeze(**{**s.opts, "packets": inputs})
    frozen = {"funds": [dict(fund_code=CODE, evidence_manifest=manifest)]}
    _, s.restored, s.data = research_plan.replay(frozen)
    result = report(s.data)
    s.holding = brief._holding(position, s.scope, s.store.clock)
    s.previous, s.rating = brief._prior(previous, s.scope, result)
    ref, proof = inspect_use(s.conn, s.scope, s.receipt)
    fact = repo.read_node(s.conn, s.version, "FACT")["data"]
    origin = repo.read_node(s.conn, ref["source_version_id"], "SOURCE")["data"]
    payload = s.data["f03_research"]
    evidence = dict(
        receipt=s.receipt, day=fact["period"], checked=proof["checked_at"], published=proof["published_at"],
        source=origin["provider"], entity=fact["entity"], field=fact["field"], kind=fact["kind"], basis=fact["basis"],
        source_version=ref["source_version_id"], version=s.version, raw_sha256=origin["raw_sha256"],
        uses=["CLOSE:" + SYMBOL, "repeat"], value=fact["value"], deferred=False,
    )
    templates, details, gaps = {}, {}, {}
    for n, item in zip(("1", "1", "2", "3"), payload["items"], strict=True):
        details[item["id"]] = [n, item.get("event_at"), item.get("ref")]
        template = {k: item[k] for k in ("phase", "status", "reason", "next", "recheck")}
        effects = {k: [v["priority"], v["effect"], v["reason"]] for k, v in item["effects"].items()}
        templates[n] = dict(template, effects=effects)
        if n != "1":
            gaps[item["id"]] = dict(template, field=item["field"],
                                    effects={k: v for k, v in effects.items() if v[1] != "NONE"})
    s.packet = deepcopy(dict(
        fund=CODE, batch=s.scope.batch_id, cutoff=CUTOFF, binding=digest(s.scope.keys()), manifest=manifest,
        comparison_only=True, evidence_eligible=False, version="F04_SHADOW_V2",
        rules=dict(rule_version="r1", calculation_version="c1", model_version="m1"), evidence={"1": evidence},
        templates=templates, details=details, gaps=gaps, targets=dates, pending=s.restored["pending"],
        coverage=dict(REUSED_VERIFIED=2, NOT_PUBLISHED=1, REVIEW_REQUIRED=1),
        holding=s.holding, rating=s.rating, previous=s.previous, needs_review=[],
        metrics=result["specialty"]["metrics"], specialty_gaps=result["specialty"]["gaps"], impacts=result["outputs"],
        checks=dict(facts=digest(payload["facts"]), items=digest(payload["items"]), analysis=payload["analysis_hash"],
                    inputs={k: v["input_hash"] for k, v in inputs.items()}),
    ))
    s.verify = lambda: verify_equivalence(research_plan.plan, s.restored, s.data, s.packet, holding=s.holding,
                                          previous=s.previous, rating=s.rating)
    s.reads.clear()
    return s


def test_equivalence_is_independent_and_returns_only_counts_and_digests(case, monkeypatch):
    for name in ("_project", "_field", "_targets", "_issues", "_metrics", "_compact"):
        monkeypatch.setattr(brief, name, lambda *_a, **_k: pytest.fail("不允许回调制包器"))
    result = case.verify()
    assert result["exact"] is True and not case.reads
    assert result == case.verify()
    counts = result["counts"]
    assert counts["periods"] == counts["previous_periods"] == counts["counterarguments"] == counts["conditions"] == 4
    assert counts["verified_items"] == 2 and counts["evidence"] == 1 and counts["items"] == 4
    assert counts["templates"] == 3 and counts["effects"] == 28 and counts["gaps"] == 2 and counts["risks"] == 1
    assert all(type(n) is int for n in counts.values())
    assert all(len(v) == 64 for v in result["digests"].values())
    assert all(raw not in canonical(result) for raw in ("盈利压力", "查原披露", "隔离缺项", case.receipt,
                                                        case.scope.owner_hash, case.scope.batch_id))


@pytest.mark.parametrize("path", [
    ("fund",), ("batch",), ("cutoff",), ("binding",), ("manifest",), ("rules", "model_version"),
    ("comparison_only",), ("evidence_eligible",), ("needs_review",), ("pending",), ("checks", "facts"),
    ("coverage", "REUSED_VERIFIED"), ("checks", "analysis"), ("templates", "1", "status"),
    ("templates", "2", "phase"), ("templates", "3", "recheck"), ("templates", "2", "effects", "rating", 2),
    ("templates", "3", "effects", "T5_V1", 0), ("details", "repeat", 2), ("details", "next_nav", 1),
    ("gaps", "missing", "reason"), ("gaps", "next_nav", "next"), ("impacts", "T1", "risks"),
    ("impacts", "T5_V1", "blocked"), ("impacts", "advice", "eligible"), ("impacts", "rating", "verified"),
    ("impacts", "outcome", "required_verified"), ("metrics",), ("specialty_gaps",), ("rating", "missing_pct"),
    ("holding", "as_of"), ("holding", "weight_pct"), ("targets", "T1", "base"), ("targets", "M6_V1", "estimated"),
])
def test_changes_to_one_dimension_are_rejected_even_when_the_rest_matches(case, path):
    branch = case.packet
    for part in path[:-1]:
        branch = branch[part]
    branch[path[-1]] = "other"
    with pytest.raises(ValueError, match="F04_EQUIVALENCE_"):
        case.verify()


@pytest.mark.parametrize("key", [
    "field", "day", "entity", "value", "published", "checked", "kind", "basis", "raw_sha256",
    "source", "source_version", "version", "receipt", "deferred", "uses",
])
def test_full_evidence_metadata_cannot_be_omitted(case, key):
    del case.packet["evidence"]["1"][key]
    with pytest.raises(ValueError, match="F04_EQUIVALENCE_"):
        case.verify()


@pytest.mark.parametrize("period", PERIODS)
@pytest.mark.parametrize(
    "key", ["conditions", "confidence", "direction", "support", "counter", "persistence", "version"]
)
def test_prior_conclusion_is_checked_independently_for_each_period(case, period, key):
    del case.packet["previous"][period][key]
    with pytest.raises(ValueError, match="F04_EQUIVALENCE_PREVIOUS"):
        case.verify()


def test_counterfeit_full_input_cannot_be_accepted_by_rehashing_the_projection(case):
    period = "M6_V1"
    full = case.restored["packets"][period]
    full["input"]["dates"]["estimated"] = False
    full["input_hash"] = digest(full["input"])
    case.packet["checks"]["inputs"][period] = full["input_hash"]
    case.packet["targets"][period]["estimated"] = False
    case.restored["periods"][period]["packet_hash"] = digest(full)
    with pytest.raises(ValueError, match="F04_EQUIVALENCE_MANIFEST"):
        case.verify()


def test_no_positive_holding_blocks_before_any_further_evidence_lookup(case):
    case.holding = None
    case.restored.clear()
    with pytest.raises(ValueError, match="F04_EQUIVALENCE_HOLDING"):
        case.verify()
    assert not case.reads


def test_unknown_key_silent_omission_and_selective_suppression_are_rejected(case):
    entry = case.packet["evidence"]["1"]
    expected = deepcopy(entry)
    for change in ({"uses": [expected["uses"][0]]}, {"value": {"lookup_required": True}, "deferred": True},
                   {"raw": "log"}, {"deferred": 0}, {"value": dict(expected["value"], close="102")}):
        case.packet["evidence"]["1"] = {**expected, **change}
        with pytest.raises(ValueError, match="F04_EQUIVALENCE_"):
            case.verify()


def test_date_series_requires_matching_interior_and_digest_and_does_not_swallow_other_lists():
    days = [f"2026-11-{n:02d}" for n in range(1, 11)]
    concise = dict(first=days[0], last=days[-1], count=len(days), digest=digest(days))
    values = {"metric_series": 0, "metric_values": 0}
    _metric(days, concise, values)
    assert values == {"metric_series": 1, "metric_values": 0}
    for source in (days[:3] + days[4:] + days[-1:], ["risk"] * 10, days[::-1]):
        with pytest.raises(ValueError):
            _metric(source, concise, values)
    assert _visible({"token": "x", "basis": "ACTUAL", "series": list(range(20))}) == {
        "basis": "ACTUAL", "series": dict(first=0, last=19, count=20, lookup_required=True)
    }


def test_ordinary_has_separate_verification_and_is_not_echoed_in_the_receipt(case):
    before = case.verify()
    case.packet["ordinary"] = {"separate": "review"}
    assert case.verify() == before
    case.packet["unexpected"] = "not allowed"
    with pytest.raises(ValueError, match="F04_EQUIVALENCE_SCHEMA"):
        case.verify()
