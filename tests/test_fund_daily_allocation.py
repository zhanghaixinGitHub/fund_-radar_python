"""用本地合成季报及四周期假设验证股债敏感性，测试不联网、不写业务目录。"""

import json
from datetime import datetime
from decimal import Decimal

import pytest
from app.services.direction_1d_protocol import digest
from app.services.fund_daily_allocation import HORIZONS, analyze

CUTOFF = datetime.fromisoformat("2026-12-17T00:30:00+08:00")


def report(equity=60, bonds=20, deposits=15, *, name="quarter"):
    other = 100 - equity - bonds - deposits
    values = (equity, bonds, deposits, other)
    assert all(v >= 0 for v in values)
    debt = f"{bonds}.00 {bonds}.00" if bonds else "- -"
    body = f"""德邦鑫星价值灵活配置混合型证券投资基金 001412 002112
    本报告期自2026年7月1日起至9月30日止。
    4.期末基金资产净值 30.00 70.00
    5.1 报告期末基金资产组合情况
    1 权益投资 {equity}.00 {equity}.00
      其中：股票 {equity}.00 {equity}.00
    2 基金投资 - -
    3 固定收益投资 {debt}
      其中：债券 {debt}
    4 贵金属投资 - -
    5 金融衍生品投资 - -
    6 买入返售金融资产 - -
    7 银行存款和结算备付金合计 {deposits}.00 {deposits}.00
    8 其他资产 {other}.00 {other}.00
    9 合计 100.00 100.00
    5.2 报告期末按行业分类的股票投资组合"""
    return {"kind": "REPORT", "codes": ["002112"], "id": name,
            "url": "https://example.org/quarter", "published_date": "2026-10-27",
            "body": body, "body_scope": "FULL_TEXT", "body_hash": digest(body), "source_hash": digest(body)}


def data(*docs):
    return {"fund_code": "002112", "documents": list(docs or (report(),)),
            "report": {"endDate": "2026-09-30", "publishedDate": "2026-10-27"}}


def inputs():
    return {"allocation": {h: {"equity_return_pct": "1", "bond_return_pct": "-3" if h == "T1" else "-1",
                               "basis": f"{h} 假设债券与股票方向相反，检验仓位敏感度。", "refs": ["quarter"]}
                           for h in HORIZONS}}


def test_stock_bond_stress_per_horizon_and_rate_sensitivity():
    result = analyze(data(), CUTOFF, analysis=inputs())
    assert json.loads(json.dumps(result)) == result
    assert result["report"]["age_days"] == 78
    assert result["report"]["equity_nav_pct"] == "60.000000"
    assert result["report"]["qualified_cash_pct"] is None
    assert result["scenarios"]["lower"]["equity_pct"] == "55.000000"
    assert result["scenarios"]["higher"]["bond_pct"] == "15.000000"
    assert result["scenarios"]["lower"]["rate_shock_pp_per_year_per_100bp"] == "-0.250000"
    assert result["scenarios"]["lower"]["credit_shock_pp_per_1pct_loss_range"] == ["-0.250000", "0.000000"]
    assert result["scenarios"]["lower"]["deposit_buffer_above_5pct_pp"] == "10.000000"
    assert result["direction_unstable"] and result["confidence_cap"] == "LOW"
    assert "ALLOCATION_BOND_DURATION_CREDIT" in result["gaps"]
    day = result["horizons"]["T1"]
    assert day["direction_unstable"] is True and day["confidence_cap"] == "LOW"
    assert day["scenarios"]["disclosed"]["direction"] == "FLAT"
    assert day["scenarios"]["disclosed"]["equity_break_even_pct"] == "1.000000"
    assert day["scenarios"]["lower"]["combined_pp"] == "-0.200000"
    assert day["scenarios"]["higher"]["direction"] == "UP"
    assert result["horizons"]["M6_V1"]["direction_unstable"] is False


def test_disclosed_zero_debt_is_not_missing_and_cash_is_not_assumed_available():
    announcement = report(91, 0, 8)
    result = analyze({**data(announcement), "daily_analysis_inputs": inputs()}, CUTOFF)
    assert result["status"] == "COMPLETE"
    assert result["scenarios"]["disclosed"]["bond_pct"] == "0.000000"
    assert result["scenarios"]["lower"]["bond_pct"] == "5.000000"
    assert result["scenarios"]["higher"]["equity_pct"] == "94.000000"
    assert result["scenarios"]["higher"]["deposits_and_reserves_pct"] == "5.000000"
    assert result["horizons"]["T1"]["scenarios"]["disclosed"]["bond_pp"] == "0.000000"
    assert all(sum(Decimal(row[k]) for k in ("equity_pct", "bond_pct", "deposits_and_reserves_pct", "other_pct"))
               == 100 for row in result["scenarios"].values())


def test_lower_net_assets_cap_increase_and_no_double_count():
    doc = report(90, 0, 9)
    doc["body"] = doc["body"].replace("30.00 70.00", "30.00 66.00")
    doc["source_hash"] = doc["body_hash"] = digest(doc["body"])
    result = analyze(data(doc), CUTOFF, analysis=inputs())
    assert result["report"]["equity_nav_pct"] == "93.750000"
    assert result["scenarios"]["higher"]["equity_pct"] == "91.200000"
    assert result["scenarios"]["higher"]["other_pct"] == "1.000000"


def test_empty_assumptions_and_unavailable_upside_never_claim_stable():
    result = analyze(data(report(95, 0, 5)), CUTOFF)
    assert result["status"] == "PARTIAL"
    assert "higher" not in result["scenarios"]
    assert "ALLOCATION_HIGHER_BOUND" in result["gaps"]
    assert "ALLOCATION_ASSUMPTION_T1" in result["gaps"]
    assert result["direction_unstable"] is None and result["confidence_cap"] == "LOW"
    assert not result["horizons"]["T5_V1"]["scenarios"]


@pytest.mark.parametrize("change", ["period", "identity", "published", "later", "truncated", "missing_bond"])
def test_no_substitute_for_current_original(change):
    doc = report()
    if change == "period":
        doc["body"] = doc["body"].replace("9月30日", "8月31日")
    elif change == "identity":
        doc["codes"] = ["008888"]
    elif change == "published":
        doc["published_date"] = "2026-10-30"
    elif change == "later":
        doc["published_at"] = "2026-12-17T00:30:01+08:00"
    elif change == "truncated":
        doc["body_truncated"] = True
    elif change == "missing_bond":
        doc["body"] = doc["body"].replace("其中：债券", "未取得债券明细")
    doc["source_hash"] = doc["body_hash"] = digest(doc["body"])
    result = analyze(data(doc), CUTOFF)
    assert result["status"] == "PENDING"
    assert result["gaps"] == ["ALLOCATION_REPORT_REQUIRED"] and not result["scenarios"]


def test_mismatch_or_untraceable_scenario_rejected():
    with pytest.raises(ValueError, match="REPORT_CONFLICT"):
        analyze(data(report(), report(50, 30, name="second")), CUTOFF)
    doc = report()
    doc["body_hash"] = "0" * 64
    with pytest.raises(ValueError, match="SOURCE_IDENTITY"):
        analyze(data(doc), CUTOFF)
    invalid = inputs()
    invalid["allocation"]["T1"]["refs"] = ["nonexistent"]
    with pytest.raises(ValueError, match="SOURCE_UNRESOLVED"):
        analyze(data(), CUTOFF, analysis=invalid)


@pytest.mark.parametrize("invalid", ["NaN", "-Infinity", "Infinity", "-101", None, True])
def test_invalid_assumed_returns(invalid):
    assumptions = inputs()
    assumptions["allocation"]["M6_V1"]["bond_return_pct"] = invalid
    with pytest.raises(ValueError, match="RETURN_INVALID"):
        analyze(data(), CUTOFF, analysis=assumptions)
