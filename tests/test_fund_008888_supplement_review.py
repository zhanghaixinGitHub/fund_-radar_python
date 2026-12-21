"""008888 已核部分与正式通过分开，原件异常或停止时不能继续。"""

from datetime import datetime
from decimal import Decimal
from types import SimpleNamespace

import pytest
from app.services import fund_008888_auto_account as account
from app.services import fund_008888_supplement_breadth as breadth
from app.services import fund_008888_supplement_operations as operations
from app.services import fund_008888_supplement_review as review
from app.services.direction_1d_protocol import digest

STAMP = "2026-12-21T00:30:00+08:00"
DAY = "2026-12-21"


def pair(x, y, page=1):
    return operations.company._pair(Decimal(x), Decimal(y), page)


def test_read_columns_only_in_the_known_units():
    tables = {"利润表": [(1, "营业收入 100 90\n营业成本 50 54\n研发费用 8 10")],
              "现金流量表": [(2, "购建固定资产、无形资产和其他\n长期资产支付的现金 23 15")]}
    rows = operations.extract(tables, "千元", {"revenue": pair(100000, 90000)})
    assert rows["purchases"] == pair(23000, 15000, 2)
    period = operations._period({"flows": {"operatingCashflow": pair(20000, 6000)}}, rows)
    assert period["margin_pct"] == ["50.0000", "40.0000", "10.0000"]
    assert period["cash_less_purchases_cny"] == ["-3000", "-9000"]
    assert period["rd_pct"] == ["8.0000", "11.1111", "-3.1111"]
    tables["利润表"].append((2, "营业成本 51 54"))
    rows = operations.extract(tables, "千元", {"revenue": pair(1, 90000)})
    assert set(rows) == {"purchases", "rd"}
    assert "margin_pct" not in operations._period({"flows": {"operatingCashflow": pair(1, 1)}}, rows)


def test_each_quarter_compares_both_periods_and_preserves_unknowns():
    rows = operations._diff({"sales": pair(100, 120, 3), "purchases": pair(10, 20), "rd": pair(6, 5)},
                            {"sales": pair(60, 50, 6), "purchases": pair(15, 10)})
    assert rows == {"sales": pair(40, 70, [3, 6])}
    assert "margin_pct" not in operations._period({}, dict(sales=pair(0, 50), cost=pair(0, 10)))
    assert operations._counts({"x": {"quarter": None}}, "quarter")["margin"]["known"] == 0


@pytest.mark.parametrize("bad", [None, [], ["30"], ["0", "1"], ["-1", "1"], ["40", "30"]])
def test_no_stress_on_unusable_valuation(bad):
    assert operations._stress(bad) is None


def test_stress_is_price_held_constant():
    result = operations._stress(["99", "198"])
    assert result == {"-10": ["110.00", "220.00"], "0": ["99.00", "198.00"], "10": ["90.00", "180.00"]}


def test_revised_or_missing_report_does_not_leak_into_counts():
    facts = dict(details=dict(stocks={}))
    result = operations.evaluate(facts, {"excluded": {"2026-09-30": {"sales": pair(5, 6)}}}, {"period": "2026-09-30"})
    assert not result["companies"] and not result["formal"] and result["summary"]["reports"] == 0


def test_overlap_paired_by_security_and_portfolio_denominator(monkeypatch):
    own = dict(watch=[dict(security="A", combined_pct=30), dict(security="B", combined_pct=20)],
               reports={k: dict(endDate="2026-09-30") for k in (account.CODE, account.TARGET)},
               target_fund_pct=90, basis="DISCLOSED_ONLY", weight_missing=[])
    other = dict(own, reports={"B": dict(endDate="2026-09-30")},
                 watch=[dict(security="A", combined_pct=10), dict(security="B", combined_pct=40)])
    invalid = dict(other, reports={"C": dict(endDate="2026-09-30")}, watch=other["watch"] * 2)
    books = {account.CODE: own, "B": other, "C": invalid}
    profile = dict(own, fund_code=account.CODE, share="C", target=account.TARGET)
    monkeypatch.setattr(account, "read", lambda p: {account.CODE: {"market_portfolio": profile}})
    monkeypatch.setattr(account, "exposure", lambda code, _: books[code])
    row = account._overlap(account.Path("here"), None, books, dict.fromkeys(books, Decimal(100)), lambda: None)
    data = row["observations"]
    assert row["status"] == "REVIEW_REQUIRED" and data["missing"] == 1
    assert data["paired_pct"] == "10.000000" and data["common_exposure_pct"] == "16.666667"
    assert not data["complete_industry_coverage"] and not data["operation_effect_reviewed"]


@pytest.mark.parametrize("valid", [True, False])
def test_prospectus_does_not_authorize_execution(valid):
    terms = dict(article_id="v1", transfer_is_arrival=False, subscription_pct="0", other_channels_set_limits=True,
                 redemption_lt7_pct="1.50", redemption_ge7_pct="0")
    basics = dict(auto_receipt="x", observations={"terms": terms}, information_cutoff=STAMP if valid else "old")
    row = dict(status="REVIEW_REQUIRED", observations=dict(registered_bands_match=True, execution_approved=False))
    account.attach_terms({("008888", "advice_conditions", DAY): row}, {("008888", "discovery_basics", DAY): basics},
                         datetime.fromisoformat(STAMP))
    assert ("prospectus" in row["observations"]) is valid
    assert row["status"] == "REVIEW_REQUIRED" and row["observations"]["execution_approved"] is False


def test_bound_summary_rejects_modified_receipt_and_hides_amounts():
    row = dict(field="advice_overlap", status="REVIEW_REQUIRED", auto_receipt="v1",
               observations=dict(paired_pct="0.123", amount="secret"))
    state = dict(chip_auto_receipts=dict(groups={"account": dict(hashes={"advice_overlap": digest(row)})}))
    data = review.bound_summary(state, [row])
    assert "secret" not in str(data) and data["overlap"]["paired_pct"] == "0.123"
    row["status"] = "NEW_VERIFIED"
    with pytest.raises(ValueError, match="SUMMARY_CHANGED"):
        review.bound_summary(state, [row])


def test_progress_does_not_create_receipts_for_unattempted_fields():
    rows = [dict(field=k, status="NOT_ATTEMPTED") for k in review.RECHECK]
    result = review.progress(rows)
    assert len(result) == 24 and all(v["next"] and not v["checked"] for v in result.values())
    assert not review.signals(result)


def test_no_verified_breadth_on_missing_source_or_one_shot_stop(monkeypatch, tmp_path):
    monkeypatch.setattr(breadth, "scope_of", lambda _: SimpleNamespace(cutoff=STAMP))
    monkeypatch.setattr(breadth, "read", lambda _: {"008888": dict(
        market_cutoff=STAMP, market_portfolio=dict(basis="DISCLOSED_ONLY", target="159995", watch=[{}] * 10))})
    monkeypatch.setattr(breadth, "trading_day", lambda *_: "2026-12-18")
    tasks = [dict(field=breadth.FIELD, fund_code="008888", information_cutoff=STAMP, required_date=DAY)]
    state = dict(window=dict(base_nav_date="2026-12-18"))
    calls = []

    def stop():
        calls.append(1)
        if len(calls) == 2:
            raise ValueError("EXPIRED")

    assert not breadth.collect(tmp_path, state, tasks, {}, lambda: None)
    with pytest.raises(ValueError, match="EXPIRED"):
        breadth.collect(tmp_path, state, tasks, {}, stop)
    assert len(calls) == 2
