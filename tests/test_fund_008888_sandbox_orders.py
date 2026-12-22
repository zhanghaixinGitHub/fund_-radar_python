"""两笔订单只证明原文中的已发生事实，缺页、错款或晚收时不生成证明。"""

from hashlib import sha256

import pytest
from app.services import fund_008888_sandbox_orders as orders
from app.services.fund_008888_round_prepare import cutoff_for

AT = cutoff_for("2026-12-21")


@pytest.fixture
def source(monkeypatch):
    key = "1225727429"
    url = f"{orders.company.CNINFO}finalpage/2026-12-16/{key}.PDF"
    raw = b"test-only"
    value = sha256(raw).hexdigest()
    ref = dict(sha256=value, byte_count=len(raw), received_at="2026-12-17T08:00:00+08:00",
               request_hash=orders.company._identities(url, "pdf", None, key)[1])
    row = dict(source_url=url, event_id="008888-" + key, content_hash=value, published_date="2026-12-15",
               business_eligible=True, first_received_at="2026-12-18T08:00:00+08:00",
               verification_mode="SOURCE_AND_NUMERIC_CROSSCHECK")
    index = dict(items=[row], checked_at="2026-12-19T08:00:00+08:00")
    pages = ["证券代码：688498证券简称：源杰科技陕西源杰半导体科技股份有限公司关于签订日常经营重大订单的公告。"
             "公司近日收到A客户关于大功率激光器芯片产品的采购订单，订单金额约为17.80亿元人民币（不含税）。"
             "本次交易属于公司签订日常经营销售订单行为。订单履行受产能爬坡影响。董事会2026年12月16日"]
    monkeypatch.setattr(orders, "lookup_original", lambda *a, **kw: (raw, ref))
    monkeypatch.setattr(orders.company, "native_pdf_pages", lambda *a, **kw: pages)
    return key, ref, index, pages


def test_records_first_receipt_and_eligibility_separately(source):
    key, ref, index, _ = source
    item = orders._order(index, key, AT)
    assert item["stage"] == "ORDER_ONLY" and item["approximate"]
    assert item["received_at"] == ref["received_at"] < item["registered_at"]
    assert item["amount_ex_tax_100m_cny"] == "17.80"


@pytest.mark.parametrize("change", ["hash", "date", "amount", "issuer", "status", "denied", "other"])
def test_mismatch_never_turns_into_verified_collection(source, change):
    key, ref, index, pages = source
    if change == "hash":
        ref["sha256"] = "0" * 64
    elif change == "date":
        ref["received_at"] = "2026-12-21T00:31:00+08:00"
    elif change == "denied":
        index["items"][0]["business_eligible"] = False
    else:
        before, after = {"amount": ("17.80", "17.89"), "issuer": ("688498", "688499"),
                         "status": ("董事会", "本批订单货款已全部到账。董事会"),
                         "other": ("A客户", "B客户")}[change]
        pages[0] = pages[0].replace(before, after)
    with pytest.raises(ValueError, match="FRESH_ORDER"):
        orders._order(index, key, AT)
