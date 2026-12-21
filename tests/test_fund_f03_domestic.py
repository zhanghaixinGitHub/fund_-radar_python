"""T12 和 T13 以程序核准的日历和合成的原件事实做专项测试。"""

from decimal import Decimal

import pytest
from app.commands.fund_daily_f03_review import CUT, example
from app.services.direction_1d_protocol import digest
from app.services.fund_f03_domestic import INDICES, analyze, overlap


@pytest.mark.parametrize("code", ["002112", "008888"])
def test_share_clause_and_whole_product_are_independent(code):
    data = example(code)
    result = analyze(data, cutoff=CUT)
    assert result["ready"]
    wrong, product = result["metrics"]["notices"]
    assert not wrong["affects_c"] and not wrong["effective_for_c"]
    assert product["affects_c"] and product["effective_for_c"]
    data["notices"][0]["clauses"][0]["share"] = code
    with pytest.raises(ValueError, match="NOTICE_SHARE"):
        analyze(data, cutoff=CUT)


@pytest.mark.parametrize("label", ["Ｔ类", "T 类", "A类", "031931", "033193"])
def test_product_text_cannot_extend_single_share_terms(label):
    data = example("002112")
    notice = data["notices"][0]
    notice["body"] = notice["body"].replace("更新托管人信息", label + "专属")
    notice["clauses"][1]["text"] = label + "专属"
    with pytest.raises(ValueError, match="PRODUCT_CLAUSE"):
        analyze(data, cutoff=CUT)


def test_duplicate_event_retains_other_original_and_rejects_conflicting_version():
    data = example("008888")
    row = data["notices"][0]
    data["notices"].append(dict(row, ref="second"))
    assert len(analyze(data, cutoff=CUT)["metrics"]["notices"][0]["refs"]) == 2
    data["notices"][1]["clauses"] = [dict(row["clauses"][1], effective="2027-01-01")]
    with pytest.raises(ValueError, match="NOTICE_CONFLICT"):
        analyze(data, cutoff=CUT)


@pytest.mark.parametrize("code", ["002112", "008888"])
@pytest.mark.parametrize("index", [-1, 3])
def test_self_declared_calendar_cannot_skip_actual_session(code, index):
    data = example(code)
    calendar = data["calendar"]
    calendar["sessions"].pop(index)
    calendar["last_completed"] = calendar["sessions"][-1]
    with pytest.raises(ValueError, match="CALENDAR"):
        analyze(data, cutoff=CUT)


@pytest.mark.parametrize("symbol", INDICES)
def test_daily_missing_on_one_index_does_not_disappear(symbol):
    data = example("002112")
    removed = data["indices"][symbol]["points"].pop(1)
    result = analyze(data, cutoff=CUT)
    assert not result["ready"] and result["metrics"]["index_missing"][symbol] == [removed["date"]]
    assert sum(map(len, result["metrics"]["index_missing"].values())) == 1


def test_explicit_bond_identity_and_two_monthly_curves():
    data = example("002112")
    data["indices"]["CBA00203"]["identity_confirmed"] = False
    data["navs"]["000001"]["points"].pop(0)
    result = analyze(data, cutoff=CUT)
    assert "BOND_INDEX_IDENTITY" in result["gaps"] and "PEER_NAV" in result["gaps"]
    own = result["metrics"]["peers"]["002112"]
    assert own["month_ends"]["2026-11-30"] == "1" and not own["missing_dates"]
    assert result["metrics"]["peers"]["000001"]["month_ends"]["2026-11-30"] is None
    data["calendar"]["month_ends"].append("2026-12-15")
    with pytest.raises(ValueError, match="MONTH_END"):
        analyze(data, cutoff=CUT)


def test_exposure_and_four_reversals_not_a_real_position_change():
    metrics = analyze(example("002112"), cutoff=CUT)["metrics"]
    assert metrics["hypothetical"] and metrics["denominator"] == "TOTAL_ASSETS"
    assert {k: Decimal(v["equity_pct"]) for k, v in metrics["exposures"].items()} == {
        "disclosed": 45, "higher": 50, "lower": 40}
    assert len(metrics["periods"]) == 4
    assert all(v["confidence_cap"] == "LOW" and v["direction_unstable"] for v in metrics["periods"].values())
    # 债券占 45%，久期 2 年，收益率和信用利差合计上行 15 个基点。
    assert Decimal(metrics["bond_stress_pp"]) == -Decimal("0.45") * 2 * 15 / 100


@pytest.mark.parametrize("event", ["SUSPENDED", "DELISTED", "CONVERTED"])
def test_stale_or_retired_quote_is_not_reused(event):
    data = example("002112")
    data["positions"][0]["event"]["type"] = event
    data["quotes"]["A.SH"] = dict(data["quotes"]["B.SH"], code="A.SH")
    data["quotes"]["B.SH"]["date"] = "2026-12-15"
    record = analyze(data, cutoff=CUT)["metrics"]["securities"][0]
    assert record["change_pct"] is None and not record["tradable"]
    assert record["code"] == ("B.SH" if event == "CONVERTED" else None)


def test_three_risk_measures_and_coverage():
    metrics = analyze(example("008888"), cutoff=CUT)["metrics"]
    risk = metrics["risk"]
    assert risk["fund_trough"] != risk["benchmark_trough"]
    assert len({risk["max_drawdown_difference_pp"], risk["extra_loss_during_benchmark_drawdown_pp"],
                risk["down_day_mean_deviation_pp"]}) == 3
    assert metrics["covered_pct"] == "30.000000" and metrics["unknown_pct"] == "70.000000"
    assert metrics["breadth_pct"] == {"UP": "10.000000", "DOWN": "20.000000", "FLAT": "0.000000"}
    assert metrics["flow"]["net_cash"] is None and metrics["flow"]["share_change_pct"] == "5.000000"
    assert metrics["flow"]["exchange_price"] != metrics["flow"]["unit_nav"]


def test_no_weight_is_unknown_and_no_traded_weight_is_priced():
    data = example("008888")
    data["chain"]["direct"].pop("A.SZ")
    data["quotes"]["B.SH"]["status"] = "SUSPENDED"
    del data["operations"]["A.SZ"]["CASH"]
    result = analyze(data, cutoff=CUT)
    assert {"UNKNOWN_WEIGHT_A.SZ", "OPERATIONS_A.SZ"} <= set(result["gaps"])
    assert result["metrics"]["unknown_pct"] == "80.000000"
    assert result["metrics"]["unpriced_pct"] == "20.000000"
    assert result["metrics"]["known_contribution_pp"] is None
    data["chain"]["target_pct"] = None
    assert analyze(data, cutoff=CUT)["metrics"]["flow"]["hint_only"]


@pytest.mark.parametrize("problem", ["basis", "wrong_quarter", "overweight", "late"])
def test_reject_unrelated_or_future_benchmark(problem):
    data = example("008888")
    if problem == "basis":
        data["benchmark"]["basis"] = "INDEX_CLOSE"
    elif problem == "wrong_quarter":
        data["chain"]["fund_as_of"] = "2026-06-30"
    elif problem == "overweight":
        data["chain"]["target_pct"] = 99
    else:
        data["benchmark"]["published_at"] = "2026-12-17T00:31:00+08:00"
    with pytest.raises(ValueError):
        analyze(data, cutoff=CUT)


def test_overlap_has_no_imputed_holdings_and_checks_owner():
    owner = digest("account")
    row = dict(owner_hash=owner, checked_at=CUT.isoformat(), version=digest("business"), shares=1)
    positions = [dict(row, fund_code="008888", weights={"A": 12, "B": 18, "C": None}),
                 dict(row, fund_code="017437", weights={"A": 20, "B": None})]
    result = overlap(positions, owner_hash=owner, as_of=CUT)["017437"]
    assert Decimal(result["known_overlap_pct"]) == 12 and Decimal(result["primary_unknown_pct"]) == 70
    with pytest.raises(ValueError, match="OVERLAP_SCOPE"):
        overlap(positions, owner_hash=digest("other"), as_of=CUT)
