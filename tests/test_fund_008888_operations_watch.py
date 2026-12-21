"""隔离检验报表列序、跨季相减、原件与公告签收边界。"""

import json
from contextlib import nullcontext
from datetime import date, datetime
from decimal import Decimal
from hashlib import sha256
from types import SimpleNamespace

import pytest
from app.services import fund_008888_operations_watch as watch

AT = datetime.fromisoformat("2026-12-20T08:00:00+08:00")
CUTOFF = datetime.fromisoformat("2026-12-19T00:30:00+08:00")
CHECKED = datetime.fromisoformat("2026-12-19T01:00:00+08:00")
STOCK = {"code": "688498.SH", "name": "源杰科技", "combined_pct": "4.20"}


def _period(end, cash, profit, sales, revenue):
    values = dict(operatingCashflow=cash, consolidatedProfit=profit, salesCash=sales, revenue=revenue,
                  netProfit=(999, 998))
    flows = {k: watch.company._pair(Decimal(v[0]), Decimal(v[1]), 7) for k, v in values.items()}
    return watch._metrics(flows, date(end.year, 1, 1), end)


def test_single_quarter_keeps_negative_cash_and_uses_consolidated_profit():
    ytd = _period(date(2027, 9, 30), (10, 12), (8, 3), (40, 50), (40, 30))
    prior = _period(date(2027, 6, 30), (12, 2), (4, 3), (15, 10), (20, 18))
    result = watch._quarter(ytd, prior)
    assert result["start"] == "2027-07-01" and result["end"] == "2027-09-30"
    assert result["cash_to_profit"] == "-0.5000" and result["previous_cash_to_profit"] is None
    assert result["sales_cash_to_revenue"] == "1.2500"
    assert result["flows"]["operatingCashflow"]["previous_cny"] == "10"
    assert result["flows"]["salesCash"]["change_cny"] == "-15"
    assert result["flows"]["netProfit"]["yoy_pct"] is None
    assert watch._group([dict(quarter=result, **{"name": "甲", "weight_pct": "2.5"})], "quarter",
                        "operatingCashflow", "current_cny") == {"names": ["甲"], "weight_pct": "2.5"}
    assert watch._group([], "quarter", "operatingCashflow", "current_cny")["weight_pct"] is None


@pytest.mark.parametrize("earlier", [date(2026, 6, 30), date(2027, 3, 31), date(2027, 9, 30)])
def test_disallow_nonadjacent_subtraction(earlier):
    args = ((10, 12), (8, 3), (40, 50), (40, 30))
    with pytest.raises(ValueError):
        watch._quarter(_period(date(2027, 9, 30), *args), _period(earlier, *args))


def test_only_consolidated_rows_correct_period_and_units():
    pages = {1: "合并资产负债表2027年6月30日单位：千元项目2027年6月30日2026年12月31日"
                "应收账款 七、5 1,500 900\n母公司资产负债表应收账款 8,000 5,000",
             2: "合并利润表单位：千元项目2027年半年度2026年半年度\n五、净利润（净亏损以“-”号填列） 42 12",
             3: "合并现金流量表单位：千元项目2027年半年度2026年半年度"
                "销售商品、提供劳务收到的\n现金 12,000 7,800\n经营活动产生的现金流量净额 七、79 -100 150"}
    end = date(2027, 6, 30)
    table = watch._tables(pages, end, "千元")
    assert watch._line(table["资产负债表"], "应收账款", "千元") == (1500000, 900000, 1)
    assert watch._line(table["现金流量表"], "经营活动产生的现金流量净额", "千元") == (-100000, 150000, 3)
    assert watch._line(table["现金流量表"], "销售商品、提供劳务收到的现金", "千元") == (12000000, 7800000, 3)
    for old, new in [("2027年半年度2026年半年度", "2026年半年度2027年半年度"), ("千元", "万元")]:
        with pytest.raises(ValueError):
            watch._tables({**pages, 2: pages[2].replace(old, new)}, end, "千元")


@pytest.mark.parametrize("line", ["合同负债 3,400", "合同负债 3,400 1,200\n合同负债 1,300 785", "合同负债 1,2345,670"])
def test_ambiguous_amount_is_not_a_zero(line):
    with pytest.raises(ValueError):
        watch._line([(2, line)], "合同负债", "千元")


def _ref():
    return dict(url="https://www.cninfo.com.cn/new/hisAnnouncement/query",
                sha256="a" * 64, file="raw/" + "a" * 64 + ".json",
                params=dict(stock="688498,12345", pageNum=1, seDate="2026-12-08~2026-12-19"),
                received_at="2026-12-19T00:35:00+08:00")


def _announcement(title):
    return dict(announcementId="123456", announcementTime=int(datetime.fromisoformat(
        "2026-12-16T00:00:00+08:00").timestamp() * 1000), announcementTitle=title,
        adjunctUrl="finalpage/2026-12-16/123456.PDF", secCode="688498", secName="源杰科技")


def test_catalog_is_only_a_signal_for_correction_and_incompleteness(monkeypatch):
    item = _announcement("关于订单履行的更正公告")
    row = dict(id=item["announcementId"], listed_at="2026-12-16T00:00:00+08:00",
               title=item["announcementTitle"], url=watch.company.CNINFO + item["adjunctUrl"])
    doc = dict(complete=False, receipt=_ref(), rows=[row])
    monkeypatch.setattr(watch.exposure, "_raw",
                        lambda *a: dict(announcements=[item], hasMore=True, totalAnnouncement=3))
    result, _ = watch._catalog_events(doc, STOCK, CHECKED, CUTOFF)
    assert result["missing"] == 2 and not result["complete"] and result["corrections"] == ["123456"]
    assert "stages" not in result
    doc["receipt"]["received_at"] = "2026-12-20T00:00:00+08:00"
    with pytest.raises(ValueError):
        watch._catalog_events(doc, STOCK, CHECKED, CUTOFF)


def test_report_rejects_wrong_security_and_late_receipt(monkeypatch):
    item = _announcement("三季度报告")
    monkeypatch.setattr(watch.exposure, "_raw", lambda *a: {"announcements": [item]})
    url = watch.company.CNINFO + item["adjunctUrl"]
    report = dict(id=item["announcementId"], title=item["announcementTitle"], catalog=_ref(), url=url,
                  original={"received_at": "2026-12-19T00:55:00+08:00"}, published="2026-12-16",
                  values=dict(publishedDate="2026-12-16", endDate="2026-09-30", sourceUrl=url))
    watch._catalog(STOCK, report, CHECKED)
    with pytest.raises(ValueError):
        watch._catalog({**STOCK, "code": "688041.SH"}, report, CHECKED)
    report["original"]["received_at"] = "2026-12-20T01:00:00+08:00"
    with pytest.raises(ValueError):
        watch._catalog(STOCK, report, CHECKED)


def test_signing_and_contract_terms_do_not_imply_performance(monkeypatch):
    body = ("关于签订日常经营重大订单的公告。本次交易属于公司签订日常经营销售订单行为。"
            "公司近日收到A客户关于大功率激光器芯片产品的采购订单，订单金额约为17.80亿元人民币（不含税）。"
            "预计本批订单已完成交付。合同约定验收。计划确认收入。尚未收到全部货款。")
    proof = {"sha256": sha256(body.encode()).hexdigest(), "received_at": CHECKED.isoformat(), "receipt": "a"}
    monkeypatch.setattr(watch.company, "read_original_receipt", lambda *a: (body.encode(), proof))
    monkeypatch.setattr(watch.company, "native_pdf_pages", lambda *a, **kw: [body])
    event = watch._stages(dict(facts=watch.company._stages(body), source=proof))
    assert event["facts"]["amount_ex_tax_cny"] == "1780000000.00"
    assert event["stages"]["order"] and event["stages"]["signing"]
    assert event["missing"] == ["delivery", "acceptance", "revenue", "collection"]
    sample = watch._stages(dict(facts={"sample": "客户送样"}))
    assert not any(sample["stages"].values())
    done = watch._stages(dict(facts=watch.company._stages("本批订单货款已全部到账。")))
    assert done["stages"]["collection"] and "acceptance" in done["missing"] and "revenue" in done["missing"]


def test_no_double_counting_or_merging_revised_versions():
    def event(key, sha):
        return dict(code=STOCK["code"], source=dict(id=key, sha256=sha), facts={"order": "已收订单"})

    items, blocked = {}, set()
    assert watch._add_event(items, blocked, event("A", "123")) == 0
    assert watch._add_event(items, blocked, event("A", "123")) == 1
    watch._add_event(items, blocked, event("B", "987"))
    watch._add_event(items, blocked, event("A", "456"))
    watch._add_event(items, blocked, event("A", "123"))
    assert list(items) == ["B"] and blocked == {"A"}


def test_missing_earlier_period_keeps_verified_ytd(monkeypatch):
    args = ((10, 12), (8, 3), (40, 50), (40, 30))
    period = date(2026, 9, 30)
    entry = _period(period, *args)
    monkeypatch.setattr(watch, "_report", lambda *a: (entry, {}, {"id": "actual"}))
    index = dict(storage=dict(checked_at=CHECKED.isoformat()), sources={
        STOCK["code"]: dict(financials=[{"values": {"endDate": str(period)}}])})
    gaps = []
    row = watch._stock(STOCK, index, period, {}, gaps)
    assert row["ytd"] == entry and row["quarter"] is None and gaps
    index["sources"][STOCK["code"]]["financials"].append({"values": {"endDate": "2026-12-31"}})
    with pytest.raises(ValueError):
        watch._stock(STOCK, index, period, {}, [])


def test_history_change_and_no_fresh_events_are_visible(monkeypatch, tmp_path):
    book = dict(as_of="2026-09-30", reports={}, top10=[STOCK], history_check={"excluded": {STOCK["code"]: "changed"}})
    monkeypatch.setattr(watch, "verified_book", lambda *a: (book, dict(storage={"checked_at": CHECKED.isoformat()})))
    monkeypatch.setattr(watch, "ROOT", tmp_path)
    monkeypatch.setattr(watch, "_stock", lambda *a: pytest.fail("不得用旧季报替代新版本"))
    out = watch.analyze({}, AT)
    assert out["brief"]["verified_companies"] == 0
    assert out["brief"]["latest_event_date"] is None and out["brief"]["events_checked_through"] is None
    assert "不能由此推断无变化" in "".join(out["gaps"])
    assert json.loads(json.dumps(out)) == out
    assert "跨季" in "".join(watch.analyze({}, AT.replace(year=2027))["gaps"])


def test_packet_must_not_look_ahead_or_mix_owners(monkeypatch, tmp_path):
    path = tmp_path / "daily-prediction-20261219-fund-008888/worker-evidence/008888/derived/checked-events.json"
    path.parent.mkdir(parents=True)
    path.write_bytes(b"{}")
    binding = dict(day="2026-12-19", owner_hash="owner", scope=["008888"], window="window")
    packet = dict(identity=binding, cutoff=CUTOFF.isoformat(), checked_at=CHECKED.isoformat())
    monkeypatch.setattr(watch, "read", lambda path: packet)
    monkeypatch.setattr(watch.company, "identity", lambda state: binding)
    assert watch._packet(path, dict(owner_hash="owner"), CUTOFF) is None
    with pytest.raises(ValueError):
        watch._packet(path, dict(owner_hash="somebody_else"), AT)


def test_cross_day_overlap_preserves_unreceived_page_and_refuses_changed_titles():
    def entry(key, day="08"):
        return dict(id=key, listed_at=f"2026-12-{day}T00:00:00+08:00", title=f"公告{key}", url=f"/{key}.PDF")

    rows = {"1": entry("1"), "4": entry("4", "09")}
    previous = {"1": entry("1"), "2": entry("2"), "3": entry("3"), "5": entry("5", "07")}
    union = watch._overlap(rows, previous, "2026-12-08", 2)
    assert union["received"] == len(rows) == 2 and union["total"] == union["union_count"] == 4
    assert union["overlap"] == 1 and [r["id"] for r in union["added"]] == ["2", "3"]
    with pytest.raises(ValueError):
        watch._overlap(rows, previous, "2026-12-08", 1)
    previous["1"]["title"] += "更正"
    with pytest.raises(ValueError):
        watch._overlap(rows, previous, "2026-12-08", 2)


LIABILITIES = """流动负债：
应付账款 七、36 100.00 100.00
预收款项 七、37 100.00 100.00
合同负债 七、38 45.00
应付职工薪酬 100.00 100.00
应交税费 100.00 100.00
其他应付款 100.00 100.00
其中：应付利息 10.00
应付股利 11.00
一年内到期的非流动负债 100.00 100.00
流动负债合计 600.00 645.00
非流动负债："""


def test_contract_reconciliation_is_not_a_reported_zero(monkeypatch):
    note = "38.合同负债(1)合同负债情况单位：元币种：人民币项目期末余额期初余额1年以内（含1年）45.00合计45.00"
    raw = b"one PDF"
    proof = dict(sha256=sha256(raw).hexdigest(), byte_count=len(raw))
    report = {"original": proof, "url": "url", "id": "id", "values": {"endDate": "2027-06-30"},
              "from": {"totalLiabilities": {"page": 2, "unit": "元"}}}
    monkeypatch.setattr(watch.exposure, "lookup_original", lambda *a, **kw: (raw, proof))

    class Page:
        def __init__(self, body):
            self.get_text_bounded = lambda: body

        def get_textpage(self):
            return self

        def close(self):
            pass

    class Book:
        def __getitem__(self, index):
            return Page({1: LIABILITIES, 2: note}[index])

        def get_toc(self):
            yield SimpleNamespace(get_title=lambda: "38. 合同负债",
                                  get_dest=lambda: SimpleNamespace(get_index=lambda: 2))

    left, right = (12, 20), (112, 120)
    positions = {"600.00": [left], "645.00": [right], "45.00": [right],
                 "期末余额": [(5, 15)], "期初余额": [(65, 75)]}
    monkeypatch.setattr(watch.exposure, "document_pdfium", lambda data: nullcontext(Book()))
    monkeypatch.setattr(watch, "_positions", lambda p, k: positions[k] * (2 if p.get_text_bounded() == note else 1))
    result = watch._contract_blank(report, "45.00")
    assert result["opening_cny"] == "45.00" and result["closing_cny"] is None
    assert result["residual_cny"] == "0.00" and result["pages"] == [2, 3]
    positions["45.00"] = [left]
    with pytest.raises(ValueError):
        watch._contract_blank(report, "45.00")


@pytest.mark.parametrize("changed", [
    LIABILITIES.replace("645.00", "646.00"), LIABILITIES.replace("600.00", "600.01"),
    LIABILITIES.replace("45.00\n", "45.00 45.00\n"), LIABILITIES.replace("应付账款", "借款"),
])
def test_unexplained_balances_stay_unverified(changed):
    with pytest.raises(ValueError):
        watch._liabilities(changed, "45.00")
