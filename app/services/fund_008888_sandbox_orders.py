"""仅核两份已登记的源杰科技订单原文。订单与交付、验收、确认收入、实际收款分别判断。"""

from datetime import date, datetime
from decimal import Decimal
from hashlib import sha256
from pathlib import Path

from app.core.config import get_settings
from app.services import fund_008888_company_evidence as company
from app.services.direction_1d_protocol import digest
from app.services.fund_008888_daily_scope import CODE, _verified
from app.services.fund_008888_sandbox_identity import bound, require
from app.services.fund_exposure_common import read
from app.services.fund_f03_preparation import scope_of
from app.services.original_downloads import lookup_original

SNAPSHOT = "414185ecdfaadf3f9b51e70cb011a4322d4c3fb5409b88478f325525b2146104"
ORDERS = {
    "1225727429": ("2026-12-16", "A客户", "17.80", True),
    "1225671575": ("2026-11-14", "B客户", "17.44", False),
}
UNPROVEN = ("delivery", "acceptance", "revenue", "collection")


def _index(cutoff):
    root = Path(get_settings().fund_insight_directory) / CODE / "material-news"
    pointer = read(root / "current.json")
    require(pointer["hash"] == SNAPSHOT, "ORDER_REGISTER_CHANGED")
    index = read(root / "snapshots" / (SNAPSHOT + ".json"))
    require(digest(index) == SNAPSHOT and index["fund_code"] == CODE
            and index["evidence_cutoff"] <= index["checked_at"][:10]
            and datetime.fromisoformat(index["checked_at"]) <= cutoff, "ORDER_INDEX")
    return index


def _order(index, key, cutoff):
    day, customer, amount, approximate = ORDERS[key]
    item, = [row for row in index["items"] if row["event_id"] == f"{CODE}-{key}"]
    url = f"{company.CNINFO}finalpage/{day}/{key}.PDF"
    registered = datetime.fromisoformat(item["first_received_at"])
    require(item["source_url"] == url and item["business_eligible"] is True
            and item["verification_mode"] == "SOURCE_AND_NUMERIC_CROSSCHECK"
            and date.fromisoformat(item["published_date"]) <= date.fromisoformat(day) < cutoff.date()
            and registered <= datetime.fromisoformat(index["checked_at"]) <= cutoff, "ORDER_REGISTRATION")
    result = lookup_original(url, "pdf", 20_000_000, version=key) or lookup_original(url, "pdf", 20_000_000)
    require(result, "ORDER_ORIGINAL")
    raw, ref = result
    received = datetime.fromisoformat(ref["received_at"])
    require(ref["request_hash"] in {company._identities(url, "pdf", None, v)[1] for v in (None, key)}
            and len(raw) == ref["byte_count"] and sha256(raw).hexdigest() == ref["sha256"] == item["content_hash"]
            and date.fromisoformat(day) <= received.date() and received <= registered <= cutoff, "ORDER_RECEIPT")
    pages = company.native_pdf_pages(raw, maximum=64, bounded=True, reader=lambda b: company.document_pdfium(b))
    text = company._text("".join(pages)).replace("\uf06c", "")
    listed = date.fromisoformat(day)
    require(text.startswith("证券代码：688498证券简称：源杰科技")
            and "陕西源杰半导体科技股份有限公司关于签订日常经营重大订单的公告" in text[:140]
            and text.endswith(f"董事会{listed.year}年{listed.month}月{listed.day}日")
            and "产能爬坡" in text, "ORDER_ISSUER")
    facts = company._stages(text)
    require(facts["customer"] == customer and facts["product"] == "大功率激光器芯片产品"
            and facts["approximate"] is approximate
            and Decimal(facts["amount_ex_tax_cny"]) == Decimal(amount) * 100_000_000
            and "签订日常经营销售订单行为" in text and not set(UNPROVEN).intersection(facts), "ORDER_TERMS")
    return dict(id=key, document_date=day, customer=customer, amount_ex_tax_100m_cny=amount,
                approximate=approximate, received_at=received.isoformat(), registered_at=registered.isoformat(),
                sha256=ref["sha256"], stage="ORDER_ONLY")


def verify(batch, state):
    scope = scope_of(bound(batch, state))
    cutoff = datetime.fromisoformat(scope.cutoff)
    profile = read(batch / "fund-profiles.json")[CODE]
    portfolio = profile["market_portfolio"]
    require(profile["market_cutoff"] == scope.cutoff and portfolio == _verified(profile, cutoff), "ORDER_HOLDINGS")
    watch = [r for r in portfolio["watch"] if r["security"] == "688498.SH" and r["name"] == "源杰科技"]
    orders, missing = [], []
    if len(watch) == 1:
        try:
            index = _index(cutoff)
        except company.INVALID:
            index = None
        for key in ORDERS:
            try:
                require(index, "ORDER_INDEX")
                orders.append(_order(index, key, cutoff))
            except company.INVALID:
                missing.append(key)
    else:
        missing = list(ORDERS)
    return dict(issuer="源杰科技", weight_pct=watch[0]["combined_pct"] if len(watch) == 1 else None,
                verified=len(orders) == 2, orders=orders, missing=missing, unproven=list(UNPROVEN),
                use="BACKGROUND_ONLY", prediction_eligible=False, formal=False,
                limits="两份大功率激光器芯片订单分别核对，金额为不含税亿元。产能爬坡影响交付。"
                       "未证实交付、验收、确认收入或回款，不合计推算收入，不能单独据此判方向。")
