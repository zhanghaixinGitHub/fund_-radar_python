"""按原目录逐页复核正文。缺少份额或适用性证明时只交付调查记录，禁止写业务台账。"""

import json
import re
from datetime import date, datetime, timedelta
from hashlib import sha256

from app.integrations.market_fund_reports import read_source
from app.integrations.public_fund_reports import BODY_URL, CATALOG_URL, announcement_body_version, announcement_params
from app.services.direction_1d_protocol import digest
from app.services.fund_exposure_common import read
from app.services.fund_stage3_terms import require
from app.services.fund_workflow_materials import workflow_root

ISSUES = {
    "002112": ("AN202612141832680800", "031931"),
    "008888": ("AN202612151832714704", "033193"),
    "017437": ("AN202612121832640477", None),
}


def catalog(code, documents, start, end):
    """窗口以外的第一条证明已翻过起点。刚好落在起点仍要看下一页。"""
    seen, rows, total, previous = set(), {}, None, end
    for n, page in enumerate(documents, 1):
        total = page["TotalCount"] if total is None else total
        data = page["Data"]
        require(
            page["ErrCode"] == 0
            and page["PageIndex"] == n
            and page["TotalCount"] == total
            and type(total) is int
            and isinstance(data, list)
            and 0 < len(data) <= 100,
            "PAGE_INVALID",
        )
        for row in data:
            key, published = row["ID"], str(row["PUBLISHDATEDesc"])[:10]
            require(
                re.fullmatch(r"AN[0-9]{18}", key)
                and key not in seen
                and row["FUNDCODE"] == code
                and bool(row["TITLE"].strip())
                and str(date.fromisoformat(published)) == published
                and published <= previous,
                "NOTICE_SCOPE",
            )
            seen.add(key)
            previous = published
            if published >= start:
                rows[key] = (published, row["TITLE"])
        require(len(seen) <= total and (n == len(documents) or len(data) == 100), "PAGE_DRIFT")
    require(bool(seen) and (len(seen) == total or previous < start), "PAGE_TRUNCATED")
    return rows


def body_check(code, article, entry, ref, raw, cutoff):
    published, title = entry
    require(
        ref["url"] == BODY_URL
        and ref["params"] == announcement_params(article)
        and sha256(raw).hexdigest() == ref["sha256"],
        "BODY_RECEIPT",
    )
    obj = json.loads(raw)
    data = obj["data"]
    require(
        obj["success"] == 1
        and data["art_code"] == article
        and data["notice_title"] == title
        and data["notice_date"][:10] == published
        and len(data["notice_content"].strip()) >= 50,
        "BODY_CHANGED",
    )
    version = announcement_body_version(title, published)
    require(ref.get("original_version") in (None, version), "BODY_VERSION")
    received = datetime.fromisoformat(ref["received_at"])
    require(received.tzinfo is not None and received.date() >= date.fromisoformat(published), "BODY_TIME")
    listed = code in {v.get("stock") for v in data.get("security", [])}
    return {
        "article": article,
        "published_day": published,
        "received_at": ref["received_at"],
        "listed": listed,
        "version": version,
        "recorded_version": bool(ref.get("original_version")),
        "sha256": ref["sha256"],
        "received_by_old_cutoff": received <= cutoff,
        "terms_accepted": False,
    }, data


def applicability(code, data, old):
    target, t_code = ISSUES[code]
    require(data["art_code"] == target, "ARTICLE")
    body = "".join(data["notice_content"].split())
    if t_code:
        facts = old["funds"][code]
        terms = facts["terms"]
        require(
            facts["notice"]["article"] == target
            and terms["t_code"] == t_code
            and t_code in body
            and terms["t_terms_apply_to_c"] is False,
            "WRONG_SHARE",
        )
        return {
            "scope": "NEW_T_SHARE",
            "t_code": t_code,
            "reviewed_c_contract": facts["contract"]["sha256"],
            "t_terms_apply_to_c": False,
            "next": "仅核 C 类修订条文和生效日。T 类费率和开放安排不得套用。",
        }
    affected = ["00853", "02172", "02252"]
    require(
        "停牌" in body and "估值调整" in body and "2026年12月14日" in body and all(s in body for s in affected),
        "VALUATION_SCOPE",
    )
    return {
        "scope": "CONDITIONAL_VALUATION",
        "hk_codes": affected,
        "from": "2026-12-14",
        "direct_fund_impact": None,
        "next": "核当日是否实际持有三只港股、估值及复牌条件。公告另述 159137 的参考净值，不是 017437 的净值结论。",
    }


def inspect(code, old):
    root = workflow_root() / "news"
    state_file = root / "funds" / (code + ".json")
    state = read(state_file)
    start, end = (state["coverage"][key] for key in ("start", "end"))
    cutoff = datetime.fromisoformat("2026-12-16T00:30:00+08:00")  # 旧批次始终保留原截点。
    require(
        state["fund_code"] == code and end == str(cutoff.date()) and start == str(cutoff.date() - timedelta(days=30)),
        "NOTICE_WINDOW",
    )
    items = {k: v for k, v in state["items"].items() if v["entry"]["published"] >= start}
    pages = {}
    for item in items.values():
        source = item["entry"]["catalog_source"]
        page = source["params"]["pageIndex"]
        require(
            type(page) is int
            and 1 <= page <= 20
            and source["url"] == CATALOG_URL
            and source["params"] == {"pageIndex": page, "pageSize": 100, "fundcode": code, "type": 0}
            and state["started_at"] <= source["received_at"] <= state["finished_at"]
            and pages.setdefault(page, source) == source,
            "CATALOG_RECEIPT",
        )
    docs = [json.loads(read_source(root, pages[k])) for k in sorted(pages)]
    rows = catalog(code, docs, start, end)
    unresolved = set(rows) - items.keys()
    require(
        unresolved == {ISSUES[code][0]} == {e["article_id"] for e in state["errors"]} and items.keys() <= rows.keys(),
        "NOTICE_LEDGER_CHANGED",
    )
    receipts, finding = [], None
    for article, entry in rows.items():
        ref = read(root / "body-receipts" / code / (article + ".json"))
        receipt, data = body_check(code, article, entry, ref, read_source(root, ref), cutoff)
        if article in unresolved:
            require(not receipt["listed"], "NOTICE_SCOPE_CHANGED")
            if code in old["funds"]:
                require(old["funds"][code]["notice"]["sha256"] == receipt["sha256"], "WRONG_NOTICE_VERSION")
            finding = applicability(code, data, old)
        else:
            item = items[article]
            require(item["source"] == ref and item["body"] == data["notice_content"], "NOTICE_LEDGER_BODY")
        receipts.append(receipt)
    require(read(state_file) == state, "NOTICE_STATE_CHANGED")
    return {
        "catalog": state["coverage"],
        "state_hash": digest(state),
        "ledger_status": state["status"],
        "pages": [{"hash": p["sha256"], "received": p["received_at"]} for p in pages.values()],
        "catalog_hits": len(rows),
        "body_matches": len(receipts),
        "originals": receipts,
        "unresolved_in_old_ledger": sorted(unresolved),
        "review": finding,
        "production_accepted": 0,
        "recheck": "下一轮按同份额、全部分页、原件、目录修订和持仓另验。目录页及正文可读不等于条款已适用。",
    }
