"""回撤按获准的复权净值披露，不给不齐的同类合同基准排名。"""

from copy import deepcopy
from decimal import Decimal

import pytest
from app.services import fund_008888_applicable_risk as risk
from app.services.direction_1d_protocol import digest
from app.services.fund_f03_rating import plan_rating, rating_gaps
from app.services.fund_rating_disclosure import SINCE, VERSION


@pytest.fixture
def sample():
    history, docs, returns = risk.history, risk.documents, risk.returns
    dates = history._calendar()
    grant, receipt = digest("grant"), digest("receipt")
    cohort = dict(status="CHECKED", grant=grant, receipt=receipt, members=list(returns.GROUP))
    theme = dict(cohort, members=list(docs.GROUP), review=[], frozen=docs.exposure.MONTHLY,
                 days=len(dates), as_of=history.AS_OF, source=docs.SOURCE)
    benchmarks = dict(as_of=history.AS_OF, status="REVIEW_REQUIRED", source="CHIP_DISCLOSURE",
                      references=docs.exposure.MONTHLY, benchmark_ids=list(docs.INDEXES))
    values = dict.fromkeys(dates, Decimal("1.2"))
    values[dates[-2]] = Decimal("0.9")
    window = returns.metrics._window(values, dates, 3)
    proof = dict(status="CHECKED", method=returns.METHOD, revision=returns.REVISION, grant=grant,
                 source=history.TS, field="fund_nav.adj_nav", receipts={c: {} for c in returns.GROUP},
                 calendar=digest(dates), days=len(dates), as_of=history.AS_OF, cohort=digest(cohort),
                 event_coverage=False, zero_inferred=False, published=False, result={"windows": {"three_year": window}})
    checks = dict(theme_group=theme, peer_benchmarks=benchmarks, peer_eligibility=cohort, adjusted_return=proof)
    available = dict(_rating_checks=checks, _disclosure=VERSION, peer_eligibility=True, theme_group=True,
                     nav=dates, **{"nav:" + peer: dates for peer in history.PEERS})
    plan = plan_rating(history.CODE, SINCE.date(), sessions=dates, available=available, month_end=history.AS_OF,
                       peers=history.PEERS)
    return plan, available, dates, history.PEERS


@pytest.mark.parametrize("count", [0, 5, 6])
def test_only_composite_series_block_rank_even_if_all_prices_verified(sample, count):
    plan, available, days, _ = sample
    checks = available["_rating_checks"]
    checks["price_metrics"] = dict(basis="PRICE_COMPONENT_ONLY", price_series=count, composite_verified=False,
                                   missing={k: "EMPTY" for k in risk.documents.INDEXES[count:]}, version=digest(count))
    before = digest(available)
    other = deepcopy(plan["dependencies"])
    other.pop(risk.FIELD)
    risk.adapt(*sample)
    review = plan["maintenance"]["risk_review"]
    assert review["actual_drawdown_pct"] == "25.00000000"
    assert (review["peak_date"], review["trough_date"]) == (days[0], days[-2])
    assert len(review["theme_members"]) == 12 and len(review["benchmark_ids"]) == 6
    assert not review["ranking_verified"] and review["score"] is None and not review["published"]
    assert digest(available) == before
    assert {k: v for k, v in plan["dependencies"].items() if k != risk.FIELD} == other
    gaps = rating_gaps({"plan": plan}, risk.FIELD, days[-1])
    assert gaps["dependencies"] == ["nav", "adjusted_return", "theme_group", "peer_benchmarks"]
    assert gaps["missing"] == ["peer_benchmarks"]
    assert not plan["ready"] and {"dividend", "cash_rate", "official_benchmark"} <= set(plan["missing"])
    risk.adapt(*sample)
    assert review == plan["maintenance"]["risk_review"] and digest(available) == before


@pytest.mark.parametrize("change", [
    "other_fund", "month", "wrong_peers", "not_replayed", "grant", "nav_basis", "zero", "incomplete",
    "bad_peak", "bad_value", "unconfirmed_theme", "theme_members", "wrong_receipt", "changed_reference",
    "partial_benchmarks", "unchecked_composites", "price_only",
])
def test_incomplete_or_changed_proof_never_replaces_dependencies(sample, change):
    plan, available, days, peers = sample
    checks = available["_rating_checks"]
    proof, group, rows = (checks[k] for k in ("adjusted_return", "theme_group", "peer_benchmarks"))
    window = proof["result"]["windows"]["three_year"]
    if change == "other_fund":
        plan["fund_code"] = "002112"
    elif change == "month":
        plan["as_of"] = "2026-12-31"
    elif change == "wrong_peers":
        peers = peers[:-1]
    elif change == "not_replayed":
        plan["maintenance"].pop("return_basis")
    elif change == "grant":
        proof["grant"] = digest("revoked")
    elif change == "nav_basis":
        proof["field"] = "fund_nav.unit_nav"
    elif change == "zero":
        proof["zero_inferred"] = True
    elif change == "incomplete":
        window["sessions"] -= 1
    elif change == "bad_peak":
        window["peak_date"] = days[-1]
    elif change == "bad_value":
        window["max_drawdown_pct"] = "NaN"
    elif change == "unconfirmed_theme":
        available["theme_group"] = False
    elif change == "theme_members":
        group["members"].remove("008282")
    elif change == "wrong_receipt":
        group["receipt"] = digest("other")
    elif change == "changed_reference":
        rows["references"] = digest("other")
    elif change == "partial_benchmarks":
        rows["benchmark_ids"].remove("990001")
    elif change == "unchecked_composites":
        available["peer_benchmarks"] = True
    else:
        rows["status"] = "PRICE_VERIFIED"
    before = deepcopy(plan)
    risk.adapt(plan, available, days, peers)
    assert plan == before and "risk_review" not in plan["maintenance"]
