"""核对已经逐篇复核的联合公告。适用凭据只证明目录归属，不证明任何条款或当前持仓。"""

import json
from datetime import datetime
from hashlib import sha256

from app.integrations.market_fund_reports import read_source
from app.integrations.public_fund_reports import BODY_URL, CATALOG_URL, announcement_body_version, announcement_params
from app.services.direction_1d_protocol import ZONE, digest

# 固定到第三阶段读回的原始响应。换版、修订、换管理人或新增类似标题都需独立复核。
REVIEWED = {
    "002112": (
        "AN202612141832680800",
        "德邦基金管理有限公司",
        "2502e5b00b9e4189f484e6fb0cd2fe4409588518c64746fb1ede1dca8c5b7397",
        ("德邦鑫星价值灵活配置混合型证券投资基金", "德邦鑫星价值T031931"),
        "031931",
    ),
    "008888": (
        "AN202612151832714704",
        "华夏基金管理有限公司",
        "6977fd8911c40e2b3ac64e17b57917befebd0411da6b8df9b8d07227da1ed0ad",
        ("华夏国证半导体芯片交易型开放式", "华夏国证半导体芯片ETF联接T033193"),
        "033193",
    ),
    "017437": (
        "AN202612121832640477",
        "华宝基金管理有限公司",
        "1abc55223116f34fa044ef79fca4a2b73d2f21fa2ca02f9b1dd831997672d091",
        ("停牌", "估值调整", "2026年12月14日", "00853", "02172", "02252"),
        None,
    ),
}


def reviewed_scope(root, code, entry, source, *, profile, clock):
    """旧台账维持原样。新的本份额目录重新命中后才允许用同版核验结果。"""
    if code not in REVIEWED or entry.get("id") != REVIEWED[code][0]:
        return None
    article, manager, expected, required, other = REVIEWED[code]
    catalog = entry.get("catalog_source") or {}
    params = catalog.get("params") or {}
    if (
        source.get("sha256") != expected
        or source.get("url") != BODY_URL
        or source.get("params") != announcement_params(article)
        or catalog.get("url") != CATALOG_URL
        or type(params.get("pageIndex")) is not int
        or not 1 <= params["pageIndex"] <= 20
        or params != {"pageIndex": params["pageIndex"], "pageSize": 100, "fundcode": code, "type": 0}
    ):
        return None
    observed = datetime.fromisoformat(catalog["received_at"])
    received = datetime.fromisoformat(source["received_at"])
    if (
        observed.tzinfo is None
        or received.tzinfo is None
        or not datetime(2026, 12, 18, tzinfo=ZONE) <= observed <= clock()
        or received > clock()
    ):
        return None
    from app.services.fund_news_identity import _catalog

    _catalog(root, code, entry, catalog)
    raw = read_source(root, source)
    obj = json.loads(raw)
    data = obj["data"]
    version = announcement_body_version(entry["title"], entry["published"])
    if (
        sha256(raw).hexdigest() != expected
        or obj.get("success") != 1
        or data["art_code"] != article
        or data["notice_title"] != entry["title"]
        or data["notice_date"][:10] != entry["published"]
        or source.get("original_version") not in (None, version)
        or manager not in entry["title"]
        or received.astimezone(ZONE).date().isoformat() < entry["published"]
        or not all(t in "".join(data["notice_content"].split()) for t in required)
    ):
        return None
    current = profile(code)
    if current.get("management_company_name") != manager or not current.get("content_hash"):
        return None
    proof = dict(
        kind="JOINT_NOTICE_DIRECTORY_ONLY",
        fund_code=code,
        article=article,
        manager=manager,
        scope="PRODUCT_OTHER_SHARE" if other else "MANAGER_CONDITIONAL_VALUATION",
        other_share=other,
        profile_version=str(current["content_hash"]),
        source_sha256=expected,
        catalog_sha256=catalog["sha256"],
        terms_verified=False,
        affects_c=None,
        does_not_determine_direction=True,
        does_not_confirm_current_portfolio_application=True,
    )
    if other:
        proof.update(other_share_terms_apply_to_c=False, next_check="核 C 类修订、生效日和适用渠道。")
    else:
        proof.update(conditional_securities=list(required[-3:]), next_check="逐只核当日实际持仓、估值及复牌安排。")
    return dict(**proof, version=digest(proof))
