from decimal import Decimal

import pytest

from app.services.fund_rating_002112_execution import combined_issuer_exposure, qualified_cash, compile_observations, positive_compliance


def test_stock_and_corporate_bond_are_combined_under_same_legal_issuer():
    rows = [dict(security="600001", amount_cny="8"), dict(security="110001", amount_cny="4")]
    result = combined_issuer_exposure(rows, {"600001": "甲公司", "110001": "甲公司"}, "100")
    assert result["maximum_pct"] == "12.00"
    assert result["amounts"] == {"甲公司": "12"}


def test_same_controller_is_not_same_legal_issuer():
    rows = [dict(security="600001", amount_cny="8"), dict(security="600002", amount_cny="4")]
    result = combined_issuer_exposure(rows, {"600001": "甲公司", "600002": "乙公司"}, "100")
    assert Decimal(result["maximum_pct"]) == 8


def test_unknown_bond_issuer_cannot_disappear_behind_stock_only_check():
    result = combined_issuer_exposure([dict(security="110001", amount_cny="40")], {}, "100")
    assert result["missing_securities"] == ["110001"]


def test_explicit_government_is_not_a_company_but_unidentified_bond_is_unknown():
    result = combined_issuer_exposure([
        dict(security="019709", amount_cny="30", issuer_kind="CENTRAL_GOVERNMENT"),
        dict(security="123456", amount_cny="20")], {}, "100")
    assert result["missing_securities"] == ["123456"]


def test_cash_uses_actual_maturity_and_principal_not_all_bond_market_value():
    value, missing = qualified_cash("3", [
        dict(security="1", amount_cny="2", maturity="2024-07-25"),
        dict(security="2", amount_cny="80", maturity="2026-07-25")], "2024-06-30")
    assert value == 5 and not missing


def test_unknown_or_matured_bond_cannot_be_cash():
    value, missing = qualified_cash("3", [dict(security="1", amount_cny="20"),
        dict(security="2", amount_cny="30", maturity="2024-06-30")], "2024-06-30")
    assert value == 3 and missing == ["1"]


def test_other_fund_or_external_state_cannot_open_adapter(tmp_path):
    with pytest.raises(ValueError, match="002112_EXEC_SCOPE"):
        compile_observations(dict(fund_code="004605", execution_originals=dict(version="manual75")), root=tmp_path)


def test_normal_statement_does_not_hide_material_exception():
    positive = "依据基金合同，基金运作合法合规，无损害基金份额持有人利益的行为。"
    assert positive_compliance(positive)
    assert not positive_compliance(positive + "但是已见超限尚未整改。")
    assert not positive_compliance("依据基金合同，基金运作不合法合规。")


@pytest.mark.parametrize("damage", [None, "clause", "period", "benchmark"])
def test_contract_revisions_require_real_clauses_dates_and_benchmarks(damage):
    from types import SimpleNamespace

    from app.services.fund_rating_002112_execution import _review_contracts

    legal = "德邦鑫星价值灵活配置混合型证券投资基金"
    clauses = ["股票占基金资产的比例为0-95%", "不低于基金资产的5%",
               "本基金持有一家公司发行的证券,其市值不超过基金资产净值的10%",
               "到期日在一年以内的政府债券不低于基金资产净值的5%", "现金不包括结算备付金、存出保证金、应收申购款"]
    benchmarks = ["本基金业绩比较基准：一年期银行定期存款利率（税后）",
                  "本基金业绩比较基准：中国战略新兴产业成份指数收益率×85%+中债-综合全价(总值)指数收益率×15%"]
    notices = ["上述修改自2021年7月2日起生效", "三、上述基金修订后的基金合同自2026年11月30日起生效。"]
    bodies = {f"contract{n}": legal + "".join(clauses) + benchmarks[n] for n in range(2)}
    bodies.update({f"notice{n}": legal + notices[n] for n in range(2)})
    refs = {key: {"published_on": "2021-07-02" if key.endswith("0") else "2026-10-31"} for key in bodies}
    source = SimpleNamespace(sources=refs, original=lambda key: refs[key], body=lambda key: bodies[key])
    periods = [dict(effective_from="2021-07-02", contract_ref="contract0", effective_notice_ref="notice0",
                    effective_notice_quote=notices[0], benchmark_quote=benchmarks[0]),
               dict(effective_from="2026-11-30", contract_ref="contract1", effective_notice_ref="notice1",
                    effective_notice_quote=notices[1], benchmark_quote=benchmarks[1],
                    contract_article_id="AN202611301832175803", notice_article_id="AN202610301831238196")]
    inputs = dict(legal_name=legal, as_of_date="2026-11-30", execution_originals=dict(
        quarters={"2023-09-30": "q"}, full_reports={"2023-12-31": "f"}, contract_periods=periods))
    if damage == "clause":
        bodies["contract1"] = legal + benchmarks[1]
    elif damage == "period":
        periods[1]["effective_from"] = "2026-12-01"
    elif damage == "benchmark":
        periods[1]["benchmark_quote"] = "本基金业绩比较基准：不存在的基准"
    if damage:
        with pytest.raises(ValueError, match="002112_EXEC_"):
            _review_contracts(source, inputs)
    else:
        reviews, articles, first = _review_contracts(source, inputs)
        assert len(reviews) == 2 and first == "2021-07-02"
        assert articles == {"AN202611301832175803", "AN202610301831238196"}
