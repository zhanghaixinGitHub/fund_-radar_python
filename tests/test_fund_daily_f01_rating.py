"""历史评分来源的内存样例，不连接业务数据库。"""

from decimal import Decimal as D

import pytest
from app.commands import fund_daily_f01_rating as audit

PARAMS = dict(ts_code="002112.OF", start_date="20261125", end_date="20261130")
ROW = dict(ts_code="002112.OF", nav_date="20261130", ann_date="20261201", unit_nav=1, accum_nav=1, adj_nav=1)


def test_quarantine_range_preserves_original_rows():
    rows = [dict(ROW, nav_date="20261124"), ROW, dict(ROW, nav_date="20261201")]
    inside, outside = audit.split_nav(rows, PARAMS)
    assert set(inside) == {"2026-11-30"} and set(outside) == {"2026-11-24", "2026-12-01"}
    assert len(rows) == 3


@pytest.mark.parametrize("change", [{}, {"ts_code": "002112.SH"}, {"unit_nav": "NaN"}, {"ann_date": "20261217"}])
def test_invalid_or_duplicate_nav(change):
    rows = [ROW, ROW] if not change else [dict(ROW, **change)]
    with pytest.raises(ValueError, match="F01_RATING_NAV"):
        audit.split_nav(rows, PARAMS)


@pytest.mark.parametrize("issue", ["page", "request", "columns"])
def test_provider_must_match_request(issue):
    doc = dict(code=0, data=dict(has_more=issue == "page", fields=["x", "x"] if issue == "columns" else ["x"],
                                 items=[]))
    ref = dict(api_name="fund_nav", http_status=200, archive_kind="ORIGINAL", params=PARAMS,
               params_without_credentials={} if issue == "request" else PARAMS)
    with pytest.raises(ValueError, match="TABLE"):
        audit.table(doc, ref, "fund_nav")


@pytest.mark.parametrize("values", [["0"], ["0", "0"]])
def test_duplicate_or_short_benchmark(values):
    with pytest.raises(ValueError, match="BENCHMARK"):
        audit.benchmark_values(dict(ShowData=["2026-10-30", "2026-10-30"], JiZhunName=values))


@pytest.mark.parametrize("change, status", [("0", "OFFICIAL_GAP"), ("0.0001", "CONFLICT")])
def test_reconstruction_is_not_published(change, status):
    days = ["2026-11-26", "2026-11-27", "2026-11-30"]
    nav = dict.fromkeys(days, (D(1),))
    published = dict.fromkeys(days[:2], D(1))
    report = audit.tracking(days, nav, published, [(days[1], change)], dict.fromkeys(days, D(100)))
    assert report["status"] == status and report["missing"] == 1 and days[-1] not in published


@pytest.mark.parametrize("error", ["share", "title", "terms", "effect", None])
def test_class_specific_fee_terms(error):
    contract = dict(security=[dict(stock="032204" if error == "share" else "017437")],
                    notice_title=("其他基金" if error == "title" else audit.PRODUCT) + "基金合同",
                    notice_content="C类基金份额:指在投资者认购、申购时不收取认购费、申购费"
                                   "二、基金费用计提方法、计提标准和支付方式"
                                   "本基金的管理费按前一日基金资产净值的1.20%年费率"
                                   "本基金的托管费按前一日基金资产净值的0.20%的年费率"
                                   "C类基金份额的销售服务费年费率为0.40%三、不列入基金费用")
    amendment = dict(notice_title="关于增加T类份额的公告",
                     notice_content=audit.PRODUCT + "032204自2026年11月30日起上述基金现有的各类基金份额保持不变")
    if error == "terms":
        contract["notice_content"] = contract["notice_content"].replace("C类基金份额的销售", "T类基金份额的销售")
    if error == "effect":
        amendment["notice_content"] = amendment["notice_content"].replace("11月30日", "12月2日")
    if error:
        with pytest.raises(ValueError, match="HB_"):
            audit.hb_terms(contract, amendment)
    else:
        assert audit.hb_terms(contract, amendment)["service_pct"] == "0.40"


def test_mismatched_link_not_accepted(monkeypatch):
    monkeypatch.setattr(audit, "shared", lambda *_: (None, dict(status="NO_EXACT_RECEIPT")))
    item = dict(sources=[dict(url="https://example.test/f?fundcode=159973", publishedOn=None)],
                values=dict(one_year=dict(peers=[dict(code="012630")])))
    row, = audit.chip_links(None, {"return": item}, {})
    assert row["scope_warning"] and row["embedded_hash"] is None
