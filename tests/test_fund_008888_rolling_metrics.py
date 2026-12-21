"""内存样本，不读取原批次、账号或外部服务。"""

import json
from copy import deepcopy

import pytest
from app.services.fund_008888_quotes import SYMBOLS, TARGET
from app.services.fund_008888_rolling_metrics import calculate

DAYS = [f"2026-12-{d}" for d in (11, 14, 15, 16, 17, 18)]
STOCKS = SYMBOLS[1:]
PEER, OTHER = "159801.SZ", "159813.SZ"


def _prices(closes, amount=1):
    points = {}
    for day, prev, close in zip(DAYS, [100, *closes[:-1]], closes, strict=True):
        points[day] = dict(pre_close=prev, close=close, pct_chg=round((close / prev - 1) * 100, 4), amount=amount)
    return points


@pytest.fixture
def sample():
    prices = {s: _prices([100] * 6) for s in STOCKS}
    prices[TARGET] = _prices([100, 120, 90, 110, 105, 110], 4.5)
    prices[STOCKS[0]] = _prices([100, 110, 90, 100, 110, 120], 11)
    prices[STOCKS[1]] = _prices([100, 100, 100, 100, 100, 90])
    for s in STOCKS:
        del prices[s][DAYS[0]]  # 股票仅有首日昨收。
    shares = {s: dict(zip(DAYS, values, strict=True)) for s, values in [
        (TARGET, [100, 101, 101, 98, 104, 106]), (PEER, [10, 10, 9, 10, 9, 5]), (OTHER, [10, 20, 30, 40, 50, 60])]}
    return dict(days=DAYS, prices=prices, shares=shares, eligible=[TARGET, PEER], weights=dict.fromkeys(STOCKS, "5"))


def test_five_day_contribution_drawdown_breadth_turnover_and_persistence(sample):
    original = deepcopy(sample)
    result = calculate(**sample)
    assert not result["gaps"] and original == sample
    top = result["details"]["top10"]
    assert top["coverage_pct"] == 50
    assert [d["breadth"]["up"] for d in top["daily"]] == [1, 0, 1, 1, 1]
    assert top["daily"][0]["turnover_cny"] == 20000
    assert top["daily"][0]["combined_pp"] == 0.5
    assert top["daily"][0]["largest_turnover_pct"] == 55
    five = top["five_day"]
    assert five["breadth"] == dict(date=DAYS[-1], matched=10, up=1, flat=8, down=1, missing=[])
    assert five["combined_pp"] == 0.5 and five["largest_abs_contributor"] == STOCKS[0]
    assert five["by_stock"][STOCKS[0]]["contribution_pp"] == 1
    assert five["turnover_cny"] == 100000 and five["largest_turnover_pct"] == 55
    assert top["persistence"]["more_up_days"] == 3 and top["persistence"]["more_down_days"] == 1
    assert top["by_stock"][STOCKS[0]]["trailing_positive_days"] == 3
    etf = result["brief"]["etf"]
    assert etf == dict(base=DAYS[0], through=DAYS[-1], return_pct=10, max_drawdown_pct=-25,
                       peak=DAYS[1], trough=DAYS[2], turnover_cny=22500)
    assert len(json.dumps(result["brief"], ensure_ascii=False).encode()) <= 1536
    assert "行业资金流" in result["brief"]["limits"]
    assert "classified_net_cny" not in json.dumps(result, allow_nan=False)


def test_share_changes_use_only_the_fixed_confirmed_group(sample):
    units = calculate(**sample)["details"]["shares"]
    target = units["by_code"][TARGET]
    assert [d["state"] for d in target["daily"].values()] == ["净增", "持平", "净减", "净增", "净增放缓"]
    assert target["five_day_delta_10k"] == 6
    assert units["by_code"][OTHER]["five_day_delta_10k"] == 50
    assert units["aggregate"]["daily"][DAYS[-1]] == dict(delta_10k=-2, state="净减")
    assert units["aggregate"]["five_day_delta_10k"] == 1
    assert units["aggregate"]["levels_10k"][DAYS[-1]] == 111


def test_breadth_and_weighted_contribution_can_disagree(sample):
    sample["weights"][STOCKS[1]] = "25"
    sample["prices"][STOCKS[2]] = _prices([100, 100, 100, 100, 100, 101])
    result = calculate(**sample)["details"]["top10"]
    assert result["five_day"]["breadth"]["up"] == 2 and result["five_day"]["combined_pp"] < 0
    assert result["five_day"]["breadth_divergence"] and result["daily"][-1]["breadth_divergence"]


def test_peer_fund_uses_fund_quote_precision_and_isolates_a_break(sample):
    sample["prices"][PEER] = _prices([100, 103, 106, 110, 115, 120])
    for row in sample["prices"][PEER].values():
        row["pct_chg"] = round(row["pct_chg"], 2)
    assert not calculate(**sample)["gaps"]
    sample["prices"][PEER][DAYS[3]].update(pre_close=100, pct_chg=10)
    units = calculate(**sample)["details"]["shares"]
    assert units["aggregate"]["five_day_delta_10k"] is None
    assert units["by_code"][TARGET]["five_day_delta_10k"] == 6


@pytest.mark.parametrize("eligible", [[], [TARGET], [TARGET, TARGET], [TARGET, "159801"]])
def test_missing_same_index_identity_never_invents_a_group(sample, eligible):
    sample["eligible"] = eligible
    out = calculate(**sample)
    assert out["details"]["shares"]["aggregate"] is None and "aggregate" not in out["brief"]["shares"]
    assert out["brief"]["shares"][TARGET]["five_day_delta_10k"] == 6 and out["gaps"]


def test_missing_interior_day_no_replacement_no_zero_no_two_day_delta(sample):
    del sample["shares"][PEER][DAYS[3]]
    del sample["prices"][STOCKS[0]][DAYS[3]]
    del sample["prices"][TARGET][DAYS[3]]
    result = calculate(**sample)
    top, etf, units = (result["details"][k] for k in ("top10", "etf", "shares"))
    assert result["gaps"] and top["five_day"]["combined_pp"] is None
    assert top["daily"][2]["breadth"] == dict(date=DAYS[3], matched=9, up=0, down=0, flat=9, missing=[STOCKS[0]])
    assert top["daily"][2]["turnover_cny"] is None
    assert etf["daily"][DAYS[3]] is etf["daily"][DAYS[4]] is None
    assert list(etf["periods"]) == ["1"]
    assert units["aggregate"]["five_day_delta_10k"] is None
    assert units["by_code"][TARGET]["five_day_delta_10k"] == 6
    for series in [units["aggregate"], units["by_code"][PEER]]:
        assert series["daily"][DAYS[3]]["delta_10k"] is series["daily"][DAYS[4]]["delta_10k"] is None
        assert series["daily"][DAYS[5]]["state"] == "净减"


def test_etf_base_must_be_a_real_close(sample):
    del sample["prices"][TARGET][DAYS[0]]
    out = calculate(**sample)
    assert out["brief"]["etf"] is None and out["gaps"]
    assert set(out["details"]["etf"]["periods"]) == {"1", "2"}
    assert out["brief"]["top10"]["combined_pp"] == 0.5


@pytest.mark.parametrize("event", ["pre_close", "split", "corporate_action"])
def test_breaks_isolate_only_the_affected_intervals(sample, event):
    for s in (TARGET, STOCKS[0]):
        row = sample["prices"][s][DAYS[2]]
        if event == "pre_close":
            row.update(pre_close=100, pct_chg=-10)
        else:
            row[event] = True
    out = calculate(**sample)
    assert len(out["details"]["excluded"]) == 2
    assert out["brief"]["etf"] is None and out["brief"]["top10"]["combined_pp"] is None
    assert "2" in out["details"]["etf"]["periods"]
    assert out["details"]["top10"]["daily"][1]["breadth"]["missing"] == [STOCKS[0]]
    units = out["details"]["shares"]
    assert units["by_code"][TARGET]["daily"][DAYS[2]]["state"] is None
    assert units["aggregate"]["five_day_delta_10k"] is None
    assert units["by_code"][PEER]["five_day_delta_10k"] == -5


def test_known_target_split_cannot_be_counted_as_a_share_increase_without_quotes():
    days = ["2026-07-03", "2026-07-06", "2026-07-07", "2026-07-08", "2026-07-09", "2026-07-10"]
    shares = {TARGET: dict(zip(days, [100, 200, 210, 211, 209, 210], strict=True))}
    out = calculate(days, {}, shares, [TARGET], {})
    target = out["details"]["shares"]["by_code"][TARGET]
    assert target["daily"][days[1]]["state"] is None and target["five_day_delta_10k"] is None
    assert target["daily"][days[2]] == dict(delta_10k=10, state="净增")


def test_non_finite_and_false_identity_are_not_observations(sample):
    sample["shares"][TARGET][DAYS[3]] = float("nan")
    sample["prices"][TARGET][DAYS[3]]["amount"] = float("inf")
    sample["prices"][STOCKS[0]][DAYS[3]]["ts_code"] = STOCKS[1]
    sample["prices"][STOCKS[1]][DAYS[3]]["trade_date"] = DAYS[4]
    out = calculate(**sample)
    assert out["details"]["top10"]["five_day"]["breadth"]["matched"] == 8
    assert out["brief"]["etf"] is None and out["brief"]["shares"][TARGET]["five_day_delta_10k"] is None
    json.dumps(out, allow_nan=False)


@pytest.mark.parametrize("days", [DAYS[1:], DAYS[::-1], [DAYS[1], *DAYS[1:]], ["2026-12-12", *DAYS[1:]]])
def test_bad_window_returns_only_a_gap(sample, days):
    sample["days"] = days
    out = calculate(**sample)
    assert out["gaps"] and not out["brief"] and not out["details"]
