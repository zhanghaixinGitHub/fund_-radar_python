"""008888 的公开文档核验入口。候选网址和网站声明都不能替代本机评分用的来源凭证。"""

from datetime import datetime

from app.services import fund_008888_exposure as exposure
from app.services import fund_008888_history as history
from app.services.direction_1d_protocol import ZONE, digest
from app.services.fund_008888_rating_review import CODE, LABELS, summarize
from app.services.fund_evidence_index import Scope
from app.services.fund_exposure_common import PROJECT, now
from app.services.fund_ready_account import AccountReaders
from app.services.fund_ready_index_precision import owner_id

# 只记录本次人工查询的定位信息。不下载正文、不反写旧批次、不增加每轮网络消耗。
REVIEW_FROM = datetime(2026, 12, 18, 18, 49, 50, tzinfo=ZONE)
FIELDS = ("contract", *history.FEES, "report", "holdings", "target_159995", "peer_holdings",
          "dividend", *(f"dividend:{code}" for code in history.PEERS))
_HOME = "https://fund.chinaamc.com"
_EID = "https://eid.csrc.gov.cn/fund"
_ISSUER = {
    CODE: ("华夏基金 008888 公告目录", _HOME + "/product/publishGgList.do?fundcode=008888"),
    "007301": ("国联安基金 007301 通过证监会查询", _EID),
    "008282": ("国泰基金 008282 产品入口", "https://e.gtfund.com/Etrade/Jijin/view/id/008282"),
    "012553": ("天弘基金 012553 查询入口", "https://www.thfund.com.cn/"),
    "012630": ("广发基金 012630 产品入口", "https://gfwx.gffunds.com.cn/funds/?fundcode=012630"),
    "012970": ("鹏华基金 012970 查询入口", "https://www.phfund.com.cn/main"),
    "013446": ("东财基金 013446 查询入口", "https://www.dongcaijijin.com/"),
    "014777": ("富国基金 014777 产品入口", "https://www.fullgoal.com.cn/fundDetail/014777/index.html"),
    "017470": ("嘉实基金 017470 持仓入口", "https://www.jsfund.cn/main/fund/017470/fundHolding.shtml"),
    "017560": ("华安基金 017560 产品入口", "https://www.huaan.com.cn/funds/017560/index.shtml"),
    "018412": ("易方达基金 018412 产品入口", "https://www.efunds.com.cn/fund/018412.shtml"),
    "019633": ("国泰基金 019633 产品入口", "https://e.gtfund.com/Etrade/Jijin/view/id/019633"),
}
_PAGES = {
    "old": ("008887 主代码下的联接基金合同候选", "2025-04-19", "10000444258"),
    "new": ("本期月末之后公布的联接基金合同", "2026-12-15", "1021469"),
    "summary": ("008888 C 类产品资料概要", "2026-05-29", "940722"),
    "prospectus": ("联接基金招募说明书更新", "2026-05-29", "940725"),
    "link": ("联接基金三季报", "2026-10-27", "1013755"),
    "etf": ("目标基金 159995 三季报", "2026-10-27", "1013286"),
}
_RULES = {
    "EID": ("证监会电子披露平台说明", "https://www.csrc.gov.cn/csrc/c100028/c1000699/content.shtml",
            "投资者可免费查询公开披露信息。没有据此确认自动抓取、长期留存和评分复用。"),
    "CSRC": ("公募基金信息披露管理办法第 3、15、32 条",
             "https://www.csrc.gov.cn/csrc/c106256/c1653985/content.shtml",
             "按规定和合同约定可查阅或复制披露资料。销售机构还应提供申赎价格和费率的查阅或复制。"),
    "NCAC": ("著作权法第 24 条", "https://www.ncac.gov.cn/xxfb/flfg/flfg_532/202103/t20210309_50530.html",
             "个人研究已发表作品有署名、标明作品及不损害权益等条件。未据此认定平台接口和历史批量复用获准。"),
    "CHINAAMC": ("华夏基金法律声明第 2 项", "https://m.chinaamc.com/protocol/hxjjstatement.html",
                 "网站声明要求复制、存入检索系统等行为取得书面同意。"),
    "EASTMONEY_FUND": ("东方财富服务协议第六节", "https://about.eastmoney.com/home/protocol",
                       "服务内容涉及的知识产权有书面许可要求。官网同名公告不能补签历史第三方原件。"),
    "CNINFO": ("巨潮资讯网免责声明", "https://www.cninfo.com.cn/new/index",
               "可查披露信息。首页免责声明未确认批量采集、留存及历史评分权限。"),
    "SZSE": ("深圳证券交易所法律声明第三条", "https://www.szse.cn/application/laws/",
             "遵守声明可非商业浏览、下载。另核实际报告、第三方权利及自动处理和重放范围。"),
    "SSE": ("上海证券交易所法律声明第三条", "https://www.sse.com.cn/home/legal/",
            "遵守声明可非商业浏览、下载。限本所内容，不能替代其他平台的授权。"),
}
_NEEDS = {
    "contract": "核 008887 主合同覆盖 008888 C 的全文和截至月末全部生效修订。12 月新公告另核生效日。",
    "share_terms": "核 C 类份额、适用期间、销售服务费和变更公告，不能套用 A 类。",
    "purchase_fee": "按 C 类核申购条款、适用渠道和期间，排除销售折扣。",
    "redemption_365": "按 C 类逐档核持有 365 天适用的赎回费及边界。",
    "annual_operation_fee": "核 C 类综合运作费率、适用期和目标基金的费用扣除规则，不能简单相加。",
    "report": "核本基金三季报原文、披露日和更正公告。",
    "holdings": "同季核直接持仓及目标基金底层持仓。未披露部分保留未知。",
    "target_159995": "用联接基金报告核目标代码和净值占比，再核目标基金报告。拆分不能当作分红。",
    "peer_holdings": "按冻结的主题样本逐只核三季报及各自目标基金。同指数两只不能代替全组，中报不能替代三季报。",
    "dividend": "逐份额核区间利润分配、实施或未分配证明。空返回、目录无命中和净值曲线都不能证明零分红。",
}
_RIGHTS_NEEDED = "核实实际来源对自动采集、留存、本机评分和历史复用的许可，匹配份额、版本、期间与用途。"


def _page(key):
    name, day, ident = _PAGES[key]
    return dict(name=name, url=f"{_HOME}/c/{day}/{ident}.shtml", published_on=day,
                kind="NOTICE", after_month_end=day > history.AS_OF)


def _routes(field):
    kind, _, share = field.partition(":")
    share = share or CODE
    names = ["EID", "CSRC", "NCAC", "EASTMONEY_FUND"]
    sources = [dict(name="证监会基金电子披露查询", url=_EID, kind="LOOKUP")]
    if kind != "peer_holdings":
        issuer, url = _ISSUER[share]
        sources.insert(0, dict(name=issuer, url=url, kind="LOOKUP"))
        if share == CODE:
            names.append("CHINAAMC")
    if field in history.FEES:
        sources[:0] = [_page("summary"), _page("prospectus"), _page("link")]
        sources.insert(1, dict(name="008888 C 类概要原文", url=history.SUMMARY_URL,
                               published_on=history.PUBLISHED, kind="PDF"))
    elif field == "contract":
        sources.insert(0, _page("old"))
    elif field in {"report", "holdings", "target_159995"}:
        sources.insert(0, _page("link"))
        if field != "report":
            sources.insert(1, _page("etf"))
    if field in {"holdings", "target_159995", "peer_holdings"}:
        names.append("SZSE")
        sources.append(dict(name="深圳证券交易所基金公告查询", url="https://www.szse.cn/disclosure/notice/fund/index.html",
                            kind="LOOKUP"))
    if kind in {"dividend", "peer_holdings"}:
        names.append("CNINFO")
        sources.append(dict(name="巨潮资讯网基金公告查询", url=_RULES["CNINFO"][1], kind="LOOKUP"))
    if kind == "peer_holdings":
        names.append("SSE")
        sources.append(dict(name="上海证券交易所基金公告查询", url="https://www.sse.com.cn/disclosure/fund/announcement/",
                            kind="LOOKUP"))
        # 固定主题组 11 只分别定位。只有两只同指数联接的目标关系已由三季报复核。
        for code, (issuer, url) in _ISSUER.items():
            if code != CODE:
                sources.append(dict(name=issuer, url=url, kind="LOOKUP", share=code))
    rights = [dict(provider=p, name=_RULES[p][0], url=_RULES[p][1], scope=_RULES[p][2]) for p in names]
    return sources, rights


def _options(at):
    scope = Scope(digest(owner_id()), CODE, "free-documents-008888", at.isoformat())
    reader = AccountReaders(PROJECT / ".local-runs/fund-close-recovery/008888")
    start = reader.positions(scope)
    if not start["positive"]:
        raise ValueError("FREE_DOCUMENTS_NO_POSITION")
    options = reader.rating_options(scope)
    if start["business_version"] != reader.positions(scope)["business_version"]:
        raise ValueError("FREE_DOCUMENTS_POSITION_CHANGED")
    return options


def _known_peers(meta, at):
    # 旧包只证明两只联接三季报和六月底持仓，不能把六月底层权重复用为九月底。
    if meta.get("references") != exposure.MONTHLY or meta.get("quarter") != exposure.Q3:
        return {}
    try:
        peers = exposure._peers(history._inputs(at)["r5_inputs"], at)["quarter_funds"]
        return {code: {k: peers[code][k] for k in ("target", "published_on", "version")}
                for code in history.PEERS if code in meta.get("peers", ())}
    except exposure.INVALID:
        return {}


def _observation(field, meta, at):
    if field.startswith("dividend"):
        data = {k: meta[k] for k in ("required_days", "eligible_days", "report_days", "directory_days",
                                    "directory_proof", "directory_rows", "checked_at", "source_rows") if k in meta}
        return dict(data, share=field.partition(":")[2] or CODE, from_day=history.START,
                    hits=len(meta["event_hits"]) if "event_hits" in meta else None, zero_inferred=False)
    if field == "peer_holdings":
        return dict(quarter=meta.get("quarter"), peers=meta.get("peers", []), targets=meta.get("targets", []),
                    version=meta.get("references"), located_link_reports=_known_peers(meta, at))
    if field in {"report", "holdings", "target_159995"}:
        return dict(quarter=exposure.Q3, version=meta.get("references"), scope="DISCLOSED_ONLY")
    if field == "contract":
        return dict(full_contract_verified=meta.get("status") == "CHECKED")
    return dict(versions=meta.get("references", {}))


def review(at, *, options=None):
    """复用本次本人账户的评分校验。单独调用时重读正份额和来源，不生成评分或授权。"""
    if at.utcoffset() is None or not REVIEW_FROM <= at < history.NEXT_MONTH or at > now():
        raise ValueError("FREE_DOCUMENTS_CUTOFF")
    at = at.astimezone(ZONE)
    current = _options(at) if options is None else options
    summary = summarize(current, at)
    if summary["fund_code"] != CODE or summary["as_of"] != history.AS_OF:
        raise ValueError("FREE_DOCUMENTS_MONTH")
    checks = current["available"].get("_rating_checks", {})
    results = {}
    for key in FIELDS:
        meta = checks.get(key, {})
        row = summary["rows"].get(key, {})
        sources, rights = _routes(key)
        # 仅转述评分入口的既有验收结果。目录、声明和候选新网址不改变任何 available 字段。
        accepted = (row.get("status") == "ACCEPTED" and
                    (meta.get("accepted") is True if key.startswith("dividend") else meta.get("status") == "CHECKED"))
        results[key] = dict(label=LABELS[key], as_of=history.AS_OF, sources=sources, rights=rights,
                            free_access=True, candidate_authorized=False, admitted=accepted,
                            status=meta.get("status", "REVIEW_REQUIRED"), reason=row.get("reason"),
                            needs=[] if accepted else [_NEEDS[key.partition(":")[0]], _RIGHTS_NEEDED],
                            existing_evidence=digest(meta) if meta else None,
                            observed=_observation(key, meta, at))
        if key == "contract":
            results[key]["later_notices"] = [_page("new")]
    return results
