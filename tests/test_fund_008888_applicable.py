"""新公式工单与原始披露缺口分开核验。使用合成序列，不读账户和命令行票据。"""

from copy import deepcopy
from datetime import timedelta
from decimal import Decimal
from types import SimpleNamespace

import pytest
from app.services import fund_008888_applicable as rules
from app.services import fund_008888_rating_review as report
from app.services.direction_1d_protocol import digest
from app.services.fund_f03_rating import plan_rating, rating_gaps

CODE = rules.history.CODE
MONTH = rules.history.AS_OF


def test_normalization_and_price_gap_are_not_a_score():
    days = ["2026-11-26", "2026-11-27", "2026-11-30"]
    indexes = dict.fromkeys(days, Decimal("100"))
    prices = {d: Decimal(x) for d, x in zip(days, ("1", "1.01", "1.0201"), strict=True)}
    result = rules._compare(prices, indexes, days)
    assert result["pairs"] == 2 and result["daily_absolute_diff_pct"] == "1.00000000"
    assert result["annualized_diff_volatility_pct"] == "0.00000000"
    assert result["score"] is None and not result["benchmark_verified"]


@pytest.mark.parametrize("bad", ["duplicate", "disorder", "gap", "zero", "negative", "infinite", "text", "short"])
def test_bad_pair_does_not_become_a_calculation(bad):
    days = ["1", "2", "3"]
    table = dict.fromkeys(days, Decimal("1"))
    index = dict(table)
    if bad == "duplicate":
        days[1] = days[0]
    elif bad == "disorder":
        days.reverse()
    elif bad == "gap":
        del table["2"]
    elif bad == "short":
        days = days[:2]
    else:
        index["2"] = {"zero": Decimal("0"), "negative": Decimal("-1"),
                      "infinite": Decimal("NaN"), "text": "1"}[bad]
    with pytest.raises(ValueError):
        rules._compare(table, index, days)


@pytest.fixture
def material():
    days = rules.history._calendar()
    history = rules.history
    proof = dict(scope=digest("scope"), receipts={CODE: dict(curve=digest("curve"))})
    checks = dict(adjusted_return=proof, index_980017=dict(original=digest("index")))
    observed = dict(dates=days[:-38], reason="ISSUER_REUSE_RIGHTS_PENDING", originals=[digest("curve")])
    available = dict(_observations={"official_benchmark": observed},
                     index_980017=days, _rating_checks=checks, _chip_formula=rules.VERSION)
    available["_chip_price_comparison"] = dict(
        scope=proof["scope"], index=digest("index"), curve=digest("curve"), basis="ADJUSTED_NAV_VS_PRICE_ONLY",
        start=days[-243], end=days[-1], pairs=242, sessions=243, benchmark_verified=False, score=None,
        daily_absolute_diff_pct="0.1")
    plan = dict(fund_code=CODE, as_of=history.AS_OF, dependencies={k: [] for k in rules.SCORED},
                missing=["official_benchmark", "cash_rate", "contract", "dividend", "annual_operation_fee"],
                ready=False, maintenance=dict(return_basis="REPLAY_ADJUSTED_NAV", checks=checks))
    plan["dependencies"]["rating_product_detail"] = []
    plan["dependencies"]["rating_execution"] = ["nav", "contract", "cash_rate", "index_980017",
                                                  "official_benchmark", "dividend"]
    return plan, available, days, history.PEERS


def test_primary_alternative_and_disclosure_are_not_added_together(material):
    plan, av, days, peers = material
    before = digest([plan["missing"], av])
    rules.adapt(plan, av, days, peers)
    review = plan["maintenance"]["tracking_review"]
    assert [review[k] for k in ("valuation_days", "eligible", "unseen", "observed_unapproved")] == [243, 0, 38, 205]
    view = rules.brief(plan)
    assert view["primary"] == ["official_benchmark"] and view["alternative"] == ["cash_rate", "contract"]
    assert view["separate"] == ["annual_operation_fee", "dividend"]
    assert view["references"] == [4, 1] and not view["index_comparison"]["composite_verified"]
    assert digest([plan["missing"], av]) == before and not plan["ready"]


@pytest.mark.parametrize("field,value", [
    ("curve", "changed"), ("index", "changed"), ("scope", "other"), ("pairs", 243),
    ("basis", "COMPOSITE"), ("score", "89"), ("benchmark_verified", True),
    ("start", "2025-11-30"), ("end", "2026-11-29"), ("sessions", 242)])
def test_unbound_price_comparison_does_not_reduce_work(material, field, value):
    plan, av, days, peers = material
    before = deepcopy(plan["dependencies"])
    av["_chip_price_comparison"][field] = value
    rules.adapt(plan, av, days, peers)
    assert before == plan["dependencies"] and "tracking_review" not in plan["maintenance"]


@pytest.mark.parametrize("defect", ["month", "calendar", "code", "cohort", "unversioned", "old"])
def test_no_retroactive_adaptation(material, defect):
    plan, av, days, peers = material
    if defect == "month":
        plan["as_of"] = "2026-10-30"
    if defect == "calendar":
        days = days[1:]
    if defect == "code":
        plan["fund_code"] = "017437"
    if defect == "cohort":
        peers = peers[:-1]
    if defect == "unversioned":
        av.pop("_chip_formula")
    if defect == "old":
        av["_chip_formula"] = "old"
    original = digest(plan)
    rules.adapt(plan, av, days, peers)
    assert digest(plan) == original and not rules.brief(plan)


@pytest.mark.parametrize("at,isolated,allowed", [
    (rules.REPLAY, False, False), (rules.REPLAY, True, True), (rules.START, False, True),
    (rules.REPLAY - timedelta(days=1), True, False), (rules.history.NEXT_MONTH, False, False)])
def test_rollout_boundary(material, monkeypatch, at, isolated, allowed):
    _, av, days, peers = material
    av.pop("_chip_formula")
    av.pop("_chip_price_comparison")
    av["_disclosure"] = "DISCLOSURE_V1"
    monkeypatch.setattr(rules, "now", lambda: rules.START + timedelta(minutes=2))
    rules.attach(None, SimpleNamespace(fund_code=CODE), at, dict(month_end=MONTH, sessions=days,
                 peers=peers, available=av), isolated=isolated)
    assert ("_chip_formula" in av) is allowed
    assert "_chip_price_comparison" not in av


def test_invalid_adjustment_proof_cannot_activate_a_tracking_shortcut(material):
    _, av, days, peers = material
    av["_disclosure"] = "DISCLOSURE_V1"
    av.update(nav=days, peer_eligibility=True)
    options = dict(available=av, peers=peers, sessions=days, month_end=MONTH)
    plan = plan_rating(CODE, rules.START.date(), **options)
    assert "tracking_review" not in plan["maintenance"]
    assert "dividend" in rating_gaps(dict(plan=plan), rules.TRACKING, MONTH)["missing"]
    data = report.summarize(options, rules.START)
    assert data["pending"] == sorted(plan["missing"]) and not data["ready"]
    assert data["formula_review"]["raw_pending"] == len(data["pending"])
