"""仅使用隔离的小样本，不访问账户、数据库、真实原件或网络。"""

import json
from copy import deepcopy
from datetime import datetime, timedelta
from decimal import Decimal

import pytest
from app.services import fund_008888_company_evidence as company

CUTOFF = datetime.fromisoformat("2026-12-20T00:30:00+08:00")
END = CUTOFF + timedelta(minutes=30)
ORDER = "公司近日收到A客户关于激光器芯片产品的采购订单，订单金额约为17.80亿元人民币（不含税）。"


def test_two_column_statements_use_consolidated_section_units_and_comparison_base():
    pages = [
        "存货 1,000 2,000\n合并资产负债表\n存货 3,100 2,000",
        "合并年初到报告期末利润表\n五、净利润（净亏损以“－”号填\n列）\n1,230.50 1,200.00",
    ]
    pair = company._statement(pages, "存货", "千元", "资产负债表")
    assert pair == (Decimal("3100000"), Decimal("2000000"), 1)
    assert company._pair(*pair, "vs_year_end_pct")["vs_year_end_pct"] == "55.0000"
    profit = company._statement(pages, "五、净利润（净亏损以“-”号填列）", "元", "利润表")
    assert profit == (Decimal("1230.50"), Decimal("1200.00"), 2)
    assert company._ratio(Decimal("-615.25"), profit[0]) == "-0.5000"
    assert company._pair(Decimal(100), Decimal(-30), 1)["yoy_pct"] is None
    assert company._ratio(100, 0) is None


@pytest.mark.parametrize(
    "row", ["存货 3,1002,000", "存货 3,100 2,000\n存货 4,100 2,000", "存货 3,100 2,000.10", "存货 3,100"]
)
def test_ambiguous_unit_or_missing_value_is_not_zero(row):
    with pytest.raises(ValueError, match="STATEMENT_ROW"):
        company._statement(["合并资产负债表\n" + row], "存货", "千元", "资产负债表")


def test_stages_are_independent_and_do_not_turn_prospects_into_receipts():
    facts = company._stages(ORDER + "预计将交付。有待验收。未确认收入。公司尚未收到货款。")
    assert facts["customer"] == "A客户" and facts["approximate"]
    assert Decimal(facts["amount_ex_tax_cny"]) == 1780000000
    assert set(facts) & set(company.STAGES) == {"order"}
    assert company._stages("本批订单已通过客户验收。尚未收到货款。") == {"acceptance": "本批订单已通过客户验收"}
    assert set(company._stages("本批订单已完成交付。本批订单货款已全部到账。")) == {"delivery", "collection"}
    assert set(company._stages("产品“芯片”。目前处于客户送样及生态适配阶段。尚未形成规模化销售收入。")) == {
        "sample",
        "product",
    }
    with pytest.raises(ValueError, match="MULTIPLE_ORDERS"):
        company._stages(ORDER + ORDER.replace("A客户", "B客户"))


def test_company_recomputes_from_original_and_distinguishes_group_profit(monkeypatch):
    received = "2026-12-04T12:00:00+08:00"
    stock = dict(code="688000.SH", name="测试公司", combined_pct="3.12")
    filename = "finalpage/2026-10-26/123456.PDF"
    url = company.CNINFO + filename
    public = datetime.fromisoformat("2026-10-26T00:00:00+08:00")
    entry = dict(
        secCode="688000",
        secName="测试公司",
        announcementTitle="三季报",
        announcementId="123456",
        announcementTime=public.timestamp() * 1000,
        adjunctUrl=filename,
    )
    pages = [
        "688000 测试公司 2026年第三季度报告\n合并资产负债表 单位：千元\n存货 1,050 1,000\n"
        "应收账款 800 700\n合同负债 500 800",
        "合并年初到报告期末利润表 单位：千元\n营业总收入 8,000 4,000\n"
        "五、净利润（净亏损以“-”号填列） 2,000 1,000\n归属于母公司股东的净利润 1,800 900",
        "合并年初到报告期末现金流量表 单位：千元\n销售商品、提供劳务收到的现金 3,000 4,000\n"
        "经营活动产生的现金流量净额 -1,000 1,000",
    ]
    monkeypatch.setattr(company, "_raw", lambda *args: {"announcements": [entry]})
    monkeypatch.setattr(company, "_pdf", lambda report: (pages, "VERIFIED_STORED_TEXT"))
    report = {
        "id": "123456",
        "pages": 3,
        "title": "三季报",
        "published": "2026-10-26",
        "url": url,
        "values": {
            "endDate": company.Q3,
            "sourceUrl": url,
            "publishedDate": "2026-10-26",
            "revenue": 8000000,
            "netProfit": 1800000,
            "operatingCashflow": -1000000,
        },
        "catalog": {
            "url": "https://www.cninfo.com.cn/new/hisAnnouncement/query",
            "sha256": "f" * 64,
            "received_at": received,
            "file": "raw/" + "f" * 64 + ".json",
        },
        "from": {
            "revenue": dict(unit="千元", page=2, previous=4000000, line="8,000 4,000"),
            "netProfit": dict(unit="千元", page=2, previous=900000, line="1,800 900"),
            "operatingCashflow": dict(unit="千元", page=3, previous=1000000, line="-1,000 1,000"),
        },
        "original": {"received_at": received, "sha256": "9" * 64, "request_hash": "1" * 64},
    }
    row = company._company(stock, report, CUTOFF, END)
    assert row["cash_to_profit"] == "-0.5000" and row["previous_cash_to_profit"] == "1.0000"
    assert row["flows"]["salesCash"]["yoy_pct"] == "-25.0000"
    assert row["balance"]["inventory"]["vs_year_end_pct"] == "5.0000"
    assert row["flows"]["netProfit"]["current_cny"] == "1800000"
    assert row["flows"]["consolidatedProfit"]["current_cny"] == "2000000"
    report["values"]["operatingCashflow"] = 1000000
    with pytest.raises(ValueError, match="STATEMENT"):
        company._company(stock, report, CUTOFF, END)


def _sources(monkeypatch):
    key, name, code = "112233", "测试公司", "688000.SH"
    url = f"{company.CNINFO}finalpage/2026-12-16/{key}.PDF"
    received = "2026-12-20T00:39:00+08:00"
    version = "a" * 64
    receipt = dict(
        sha256=version,
        byte_count=3,
        request_hash=company._identities(url, "pdf", None, None)[1],
        received_at=received,
        file=f"raw/{version}.pdf",
    )
    item = dict(
        key=key,
        url=url,
        listed_date="2026-12-16",
        public_time_hint="2026-12-15T18:00:00+08:00",
        raw_path=str(company.ROOT / receipt["file"]),
        raw_sha256=version,
        received_at=received,
        match=["激光器芯片", "17.80亿元人民币"],
        record=dict(
            business_eligible=True,
            verification_mode="SOURCE_AND_NUMERIC_CROSSCHECK",
            published_date="2026-12-15",
            first_received_at=received,
            source_url=url,
            content_hash=version,
        ),
    )
    source = dict(id=key, url=url, receipt=receipt, code=code[:6], listed_at="2026-12-16T00:00:00+08:00")
    monkeypatch.setattr(company, "read_original_receipt", lambda *args: (b"pdf", receipt.copy()))
    monkeypatch.setattr(
        company, "native_pdf_pages", lambda *args, **kwargs: ["证券代码：688000证券简称：测试公司" + ORDER]
    )
    return item, source, {code: {"name": name}}


@pytest.mark.parametrize(
    "fault",
    [
        "unverified",
        "mismatch",
        "late_public",
        "late_receipt",
        "other_issuer",
        "no_public_time",
        "changed_url",
        "missing_quote",
        "wrong_id",
    ],
)
def test_event_rejects_unreviewed_late_or_mismatched_source(monkeypatch, fault):
    item, source, stocks = _sources(monkeypatch)
    result = company._event(item, source, stocks, CUTOFF, END)
    assert result["missing"] == ["delivery", "acceptance", "revenue", "collection"]
    if fault == "unverified":
        item["record"]["business_eligible"] = False
    elif fault == "mismatch":
        item["record"]["content_hash"] = "c" * 64
    elif fault == "late_public":
        item["public_time_hint"] = END.isoformat()
    elif fault == "late_receipt":
        item["received_at"] = source["receipt"]["received_at"] = (END + timedelta(seconds=1)).isoformat()
    elif fault == "other_issuer":
        source["code"] = "688999"
    elif fault == "no_public_time":
        item["public_time_hint"] = None
    elif fault == "changed_url":
        item["url"] = item["url"].replace("112233", "112234")
    elif fault == "missing_quote":
        item["match"].append("款项已收讫")
    else:
        source["id"] = "123456"
    with pytest.raises(ValueError):
        company._event(item, source, stocks, CUTOFF, END)


def test_early_receipt_with_no_exact_publication_time_is_context_only(monkeypatch):
    item, source, stocks = _sources(monkeypatch)
    item["public_time_hint"] = None
    source["receipt"]["received_at"] = item["received_at"] = item["record"]["first_received_at"] = (
        CUTOFF - timedelta(days=1)
    ).isoformat()
    source["original_entry"] = item["record"].copy()
    assert company._event(item, source, stocks, CUTOFF, END)["source"]["use"] == "PRIOR_CONTEXT_ONLY"
    source["original_entry"]["business_eligible"] = False
    with pytest.raises(ValueError, match="PREVIOUS_SOURCE"):
        company._event(item, source, stocks, CUTOFF, END)


def _frozen(monkeypatch):
    rows = [
        dict(code=f"68800{i}.SH", name=f"公司{i}", direct_pct="0.2", etf_pct="5", combined_pct="4.7") for i in range(10)
    ]
    reports = {
        c: dict(version=c, published_on="2026-10-27", received_at="2026-10-30T00:00:00+08:00")
        for c in (company.CODE, company.ETF)
    }
    holdings = dict(as_of=company.Q3, top10=rows, reports=reports, covered_pct="47.00", target_fund_pct="90")
    frozen = dict(
        as_of=company.Q3,
        watch=[dict(r, security=r["code"]) for r in rows],
        reports={c: dict(id=c, publishedDate=v["published_on"]) for c, v in reports.items()},
        coverage_pct=47,
        target_fund_pct=90,
    )
    profile = dict(market_cutoff=CUTOFF.isoformat(), market_portfolio=frozen)
    monkeypatch.setattr(company, "_verified", lambda entry, cutoff: deepcopy(frozen))
    monkeypatch.setattr(company, "_disclosed", lambda cutoff: (holdings, []))
    monkeypatch.setattr(
        company,
        "identity",
        lambda state: {"day": "2026-12-20", "scope": [company.CODE], "window": {"window_open_at": CUTOFF.isoformat()}},
    )

    def read(path):
        if path.name == "run.json":
            return {}
        if path.name == "fund-profiles.json":
            return {company.CODE: profile}
        raise FileNotFoundError(path)

    monkeypatch.setattr(company, "read", read)
    return profile, holdings


@pytest.mark.parametrize("fault", ["date", "version", "weight", "duplicates", "changed_profile", "late_report"])
def test_future_batch_must_match_both_disclosures_and_frozen_profile(tmp_path, monkeypatch, fault):
    profile, holdings = _frozen(monkeypatch)
    if fault == "date":
        profile["market_cutoff"] = END.isoformat()
    elif fault == "version":
        holdings["reports"][company.ETF]["version"] = "new"
    elif fault == "weight":
        holdings["top10"][0]["combined_pct"] = "4.6"
    elif fault == "duplicates":
        holdings["top10"][0] = holdings["top10"][1]
    elif fault == "changed_profile":
        monkeypatch.setattr(company, "_verified", lambda entry, cutoff: {})
    else:
        holdings["reports"][company.CODE]["received_at"] = END.isoformat()
    assert company.analyze(tmp_path, CUTOFF, END)["brief"]["verified_companies"] == 0


def test_future_batch_without_handwritten_checks_keeps_event_gap(tmp_path, monkeypatch):
    _, h = _frozen(monkeypatch)
    index = dict(
        fundCode=company.CODE,
        fundReportId=company.CODE,
        storage={"read_succeeded": True, "checked_at": CUTOFF.isoformat()},
        sources={row["code"]: {"financials": [{"values": {"endDate": company.Q3}}]} for row in h["top10"]},
    )
    monkeypatch.setattr(company, "_local", lambda path: index)
    monkeypatch.setattr(company, "ISSUER_REFS", company.digest(index))
    monkeypatch.setattr(
        company,
        "_company",
        lambda row, *args: dict(
            name=row["name"],
            weight_pct=row["combined_pct"],
            period=company.Q3,
            flows={"operatingCashflow": {"current_cny": "-1"}, "salesCash": {"change_cny": "4"}},
        ),
    )
    result = company.analyze(tmp_path, CUTOFF, END)
    assert result["brief"]["verified_companies"] == 10
    assert Decimal(result["brief"]["negative_cash"]["weight_pct"]) == 47
    assert not result["events"] and any("同批回执" in msg for msg in result["brief"]["missing"])
    assert not list(tmp_path.iterdir())
    json.dumps(result, allow_nan=False)
