"""008888 的新补件只验证同一份额、同一截点和真实原件，不授予评分用途。"""

from copy import deepcopy
from datetime import date, timedelta
from decimal import Decimal
from types import SimpleNamespace

import pytest
from app.services import fund_008888_supplement_rating as review

DAYS = ["2026-12-16", "2026-12-17", "2026-12-18"]
CUTOFF = review.applicable.REPLAY
GRANT = SimpleNamespace(verified=CUTOFF - timedelta(days=5), retention=365)


def row(day, price):
    value = Decimal(price)
    return SimpleNamespace(nav_date=date.fromisoformat(day), ann_date=date.fromisoformat(day), unit_nav=value,
                           accumulated_nav=value, adjusted_nav=value, accumulated_dividend=None, content_hash="a" * 64,
                           source_published_at=None, updated_at=CUTOFF, created_at=CUTOFF - timedelta(days=1))


def extend(monkeypatch, rows):
    monkeypatch.setattr(review, "now", lambda: CUTOFF)
    src = review.history.TS
    snap = SimpleNamespace(symbol="008888.OF", grants={src: GRANT}, navs=[(r, src) for r in rows], dividends=())
    return review._extend({DAYS[0]: Decimal(2)}, snap, GRANT, CUTOFF, DAYS)


def test_aligned_with_latest_recovery_and_missing_day(monkeypatch):
    rows = [row(d, v) for d, v in zip(DAYS, ("2", "1", "1.5"), strict=True)]
    levels, sources, overlap = extend(monkeypatch, rows)
    assert overlap == 1 and len(sources) == 3
    window = review._drawdown(levels, DAYS, 1)
    assert window["peak_date"] == DAYS[0] and window["trough_date"] == DAYS[1]
    assert window["max_drawdown_pct"] == "50.00000000" and window["current_drawdown_pct"] == "25.00000000"
    for attr, value in (("updated_at", CUTOFF + timedelta(seconds=1)), ("ann_date", CUTOFF.date()),
                        ("created_at", GRANT.verified - timedelta(seconds=1))):
        changed = deepcopy(rows)
        setattr(changed[1], attr, value)
        data, _, _ = extend(monkeypatch, changed)
        incomplete = review._drawdown(data, DAYS, 1)
        assert incomplete["missing"] == 1 and incomplete["first_missing"] == DAYS[1]
        assert "max_drawdown_pct" not in incomplete


@pytest.mark.parametrize("case", ("conflict", "gap", "duplicate", "adjustment", "source"))
def test_no_bridging_conflicts_or_missing_overlap(monkeypatch, case):
    rows = [row(DAYS[0], "2"), row(DAYS[1], "1")]
    if case == "conflict":
        rows[0] = row(DAYS[0], "3")
    elif case == "gap":
        rows.pop(0)
    elif case == "duplicate":
        rows.append(rows[1])
    elif case == "adjustment":
        rows[1].adjusted_nav = Decimal("2")
    else:
        rows[1].content_hash = None
    with pytest.raises(ValueError, match="CHIP_RISK_ORIGINALS"):
        extend(monkeypatch, rows)


def test_permission_coverage_never_pairs_across_missing_or_observed_dates():
    available = {"official_benchmark": [DAYS[0], DAYS[-1]],
                 "_observations": {"official_benchmark": {"dates": DAYS[:2]}}}
    coverage = review._coverage(DAYS, available)
    assert coverage["observed_unapproved"] == 1 and coverage["permitted"] == 2
    assert coverage["permitted_pairs"] == coverage["missing_original"] == 0
    available["_observations"] = {}
    assert review._coverage(DAYS, available)["first_missing"] == DAYS[1]
    available["official_benchmark"] = DAYS
    assert review._coverage(DAYS, available)["permitted_pairs"] == 2


def test_downside_is_relative_to_peer_not_contract():
    nav = dict(zip(DAYS, map(Decimal, ["100", "75", "90"]), strict=True))
    peer = dict(zip(DAYS, map(Decimal, ["100", "80", "88"]), strict=True))
    assert review._downside(nav, peer, DAYS) == dict(peer_down_days=1, fund_underperformed=1,
                                                   mean_spread_pp="-5.00000000")
    assert review._downside(nav, dict.fromkeys(DAYS, Decimal(1)), DAYS)["mean_spread_pp"] is None


def test_five_pending_reviews_do_not_change_plan_or_legacy(monkeypatch):
    scope = SimpleNamespace(fund_code="008888")
    fields = {k: dict(status="ACCESS_REQUIRED", missing=[dep]) for k, dep in (
        ("rating_risk", "peer_benchmarks"), ("rating_execution", "official_benchmark"),
        ("rating_cost", "purchase_fee"), ("rating_holdings", "peer_holdings"),
        ("rating_product_detail", "target_159995"))}
    checks = {"theme_group": {"members": ["008888", "012630"]}, "holdings": {"source_count": 2},
              "purchase_fee": dict(status="NO_PERMISSION", local_verification={"status": "PARTIAL"})}
    plan = dict(as_of=review.history.AS_OF, maintenance=dict(checks=checks, formula_review={}))
    frozen, previous = deepcopy(plan), deepcopy(fields)
    review.enrich(scope, plan, {"available": {}}, {}, fields)
    assert fields == previous
    options = {"available": {"_chip_formula": review.applicable.VERSION}}
    monkeypatch.setattr(review, "_peer_windows", lambda *_: (_ for _ in ()).throw(ValueError("old")))
    review.enrich(scope, plan, options, {"source": "test"}, fields)
    assert plan == frozen and all(v["local_review"]["score_eligible"] is False for v in fields.values())
    assert fields["rating_risk"]["local_review"]["peer_nav_status"] == "REVIEW_REQUIRED"
    assert fields["rating_cost"]["local_review"]["documents"]["purchase_fee"]["status"] == "NO_PERMISSION"
    assert fields["rating_holdings"]["local_review"]["peer_books_required"] == ["012630"]
    assert fields["rating_execution"]["local_review"]["contract"]["permitted_pairs"] == 0
    assert fields["rating_product_detail"]["local_review"]["target"] == "159995"
    assert {k: {p: v for p, v in item.items() if p != "local_review"} for k, item in fields.items()} == previous


def test_stop_signal_is_never_treated_as_missing_evidence():
    def stop():
        raise RuntimeError("budget")

    with pytest.raises(RuntimeError, match="budget"):
        review.analysis_risk(None, {}, guard=stop)
