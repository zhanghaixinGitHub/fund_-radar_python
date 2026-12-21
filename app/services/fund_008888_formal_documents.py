"""008888 的 11 月月评。原件能说明的事实和可以正式计分的用途分别核对。"""

from pypdf.errors import PyPdfError

from app.services import fund_008888_exposure as exposure
from app.services import fund_008888_history as history
from app.services import fund_008888_rating_documents as documents
from app.services.direction_1d_protocol import digest
from app.services.fund_evidence_index import stamp
from app.services.fund_exposure_common import now
from app.services.fund_rating_thematic_source import plain

CODE, ETF = history.CODE, history.TARGET
REPORTS = ("report", "holdings", "target_159995")
FIELDS = ("contract", *history.FEES, *REPORTS, "peer_holdings")
INVALID = (*exposure.INVALID, RuntimeError, PyPdfError)


def _result(field, basis, remaining, evidence):
    return dict(status="PARTIAL" if remaining else "CHECKED", basis=basis, remaining=remaining,
                version=digest([history.AS_OF, field, evidence]))


def _match_listing(archive, catalog, key):
    """目录须能按公告编号、标题和披露日定位这份正文。更正或同日多版不能静默沿用。"""
    data = archive.json(key)["data"]
    day, title = data["notice_date"][:10], data["notice_title"]
    rows = archive.json(catalog)["Data"]
    row, = [r for r in rows if r["TITLE"] == title]
    history._require(row["ID"] == data["art_code"] and row["PUBLISHDATEDesc"] == day
                     and archive.original(key)["published_on"] == day
                     and not any(r["PUBLISHDATEDesc"] >= day and any(
                         token in r["TITLE"] for token in ("更正", "修正", "勘误")) for r in rows),
                     "DOCUMENT_LISTING")
    return plain(data["notice_content"])


def _terms(item, at, rights):
    fees = history._fees(item, at)
    inputs = item["r5_inputs"]
    refs = {k: fees[k] for k in ("version", "supporting", "catalog", "quarterly")}
    archive = history._archive(inputs, (fees["supporting"], fees["catalog"], fees["quarterly"]), at)
    supporting = _match_listing(archive, fees["catalog"], fees["supporting"])
    report = _match_listing(archive, fees["catalog"], fees["quarterly"])
    history._require("基金主代码008887" in report and "联接C下属分级基金的交易代码008887008888" in report
                     and "基金合同的内容摘要" in supporting, "DOCUMENT_SHARE")
    basis = {
        "purchase_fee": f"月评 C 类申购费 {fees['purchase_pct']}%，不套用渠道折扣。",
        "redemption_365": (f"C 类不足 7 天赎回费 {fees['redemption_lt_7d_pct']}%，"
                           f"满 7 天含持有 365 天为 {fees['redemption_365_pct']}%。"),
        "annual_operation_fee": (f"C 类年综合运作费率 {fees['annual_operating_pct']}%，"
                                 "管理费和托管费扣除目标基金对应资产后计提。"),
        "share_terms": f"主代码 008887 下的 008888 为 C 类，销售服务费每年 {fees['service_pct']}%。",
    }
    # 沿用原四份材料的授权起点、留存和用途检查。部分许可不跨项目或跨版本借用。
    permitted = history._fee_permissions(rights, inputs, fees)
    rows = {key: _result(key, text, "" if key in permitted else
                         "华夏产品概要及东方财富目录、招募书和季报的留存与本项评分许可未全部通过。", refs)
            for key, text in basis.items()}
    rows["contract"] = _result("contract", "三季报核到 008887 与 008888 C 的关系，招募书载合同摘要。",
                               "缺 11 月末有效合同全文、修订记录及对应评分许可。12 月版本不回填。", refs)
    return rows


def _reports(scope, at, rights):
    registries, _, _, current = rights
    book, _, inputs, _ = exposure._review(scope, at, current)
    reports = book["reports"]
    catalog, = inputs["current_catalog_refs"]
    quarterly = inputs["performance"]["funds"][CODE]["contract_report_ref"]
    archive = history._archive(inputs, (catalog, quarterly), at)
    archive.original(catalog)
    _match_listing(archive, catalog, quarterly)
    history._require(reports[CODE]["version"] == quarterly
                     and book["basis"] == "DISCLOSED_ONLY" and book["full_portfolio"] is False,
                     "DOCUMENT_REPORT_VERSION")
    texts = {
        "report": f"已核 008888 三季报原文及月末目录，{reports[CODE]['published_on']} 披露。",
        "holdings": (f"三季报直接持仓与目标基金合并后，前十占净值 {book['covered_pct']}%，"
                     f"其余 {book['uncovered_pct']}% 未穿透。"),
        "target_159995": f"两份三季报核对一致，目标基金 {ETF} 占联接基金净值 {book['target_fund_pct']}%。",
    }
    results = {}
    for key, text in texts.items():
        grant = exposure._permit(registries.get("EASTMONEY_FUND"), scope, at, current, key, reports)
        results[key] = _result(key, text, "" if grant else "东方财富原版季报的历史留存与本项评分许可未通过。",
                               [exposure.REPORT_REFS, exposure.MONTHLY, catalog, reports, grant])
    return results


def _peers(at):
    inputs = documents._cohort(at)
    peers = exposure._peers(inputs, at)
    # 月评中有各只基金的前十合计。它不能还原底层逐股明细，半年报也不能补三季度。
    links = {code: peers["quarter_funds"][code] for code in history.PEERS}
    missing = sorted(set(documents.GROUP) - {CODE} - links.keys())
    targets = [r["target"] for r in links.values()]
    history._require(all(r["as_of"] == exposure.Q3 for r in links.values())
                     and targets == peers["same_index_missing_target_books"], "DOCUMENT_PEER_QUARTER")
    identified = "、".join(f"{c} 持 {r['target']} 占 {r['target_pct']}%" for c, r in links.items())
    return {"peer_holdings": _result("peer_holdings", "三季报已核 " + identified + "。",
            f"缺两只目标基金及其余 {len(missing)} 只样本的同季穿透持仓和评分许可。",
            [exposure.MONTHLY, links, missing, targets])}


def apply_existing(session, scope, cutoff, dates, available):
    """仅补充本次评分检查。不得凭上次摘要、试算、旧授权或别的来源新增可用项。"""
    checks = available.get("_rating_checks")
    if not checks or scope.fund_code != CODE:
        return
    for key in FIELDS:
        checks.get(key, {}).pop("local_verification", None)
    try:
        if (not dates or dates[-1] != history.AS_OF
                or not exposure.REVIEW_FROM <= cutoff < history.NEXT_MONTH or cutoff > now()
                or scope.owner_hash != digest(history.owner_id()) or stamp(scope.cutoff) != stamp(cutoff)
                or [d for d in dates if d >= history.START] != history._calendar()):
            return
        rights = history._rights(session, cutoff)
        history._require(rights[1] == scope.owner_hash and rights[2] == cutoff, "DOCUMENT_OWNER")
    except INVALID:
        return
    results = {}
    for verify in (lambda: _terms(history._inputs(cutoff), cutoff, rights),
                   lambda: _reports(scope, cutoff, rights), lambda: _peers(cutoff)):
        try:
            results.update(verify())
        except INVALID:
            # 一组原件失效仍可核对其他组。物理存储故障由原有存储保护处理。
            continue
    for key in FIELDS:
        row = checks.setdefault(key, dict(status="REVIEW_REQUIRED"))
        result = results.get(key)
        if not result:
            result = dict(status="REVIEW_REQUIRED", basis="", remaining="原件、版本或时间未核过，保留待办。",
                          version=None)
        # 原评分入口与二次原件核验必须一致。其他来源的检查不被这里的旧归档覆盖。
        owned = row.get("source") in (documents.SOURCE, "CHIP_DISCLOSURE")
        if result["status"] == "CHECKED" and (not owned or row.get("status") != "CHECKED"
                                              or available.get(key) is not True):
            result.update(status="REVIEW_REQUIRED", remaining="原评分入口与本次复核未同时通过。")
        if owned and result["status"] != "CHECKED":
            available.pop(key, None)
            if row.get("status") == "CHECKED":
                row.update(status="VERSION_REVIEW", reason=result["remaining"])
        row["local_verification"] = result
