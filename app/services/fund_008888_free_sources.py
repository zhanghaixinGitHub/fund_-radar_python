"""008888 月评缺口的免费查阅路径。只提供定位与授权状态，不给评分赋值。"""

from sqlalchemy import select

from app.models.fund import SourceRegistry
from app.services import fund_008888_free_documents as documents
from app.services.direction_1d_protocol import digest
from app.services.fund_008888_rating_review import CODE, LABELS, summarize
from app.services.fund_ready_account import _session
from app.services.fund_stage3_terms import PBC

BASIS = ("cash_rate", "official_benchmark", "peer_benchmarks")
EXPECTED = {*documents.FIELDS, *BASIS}
INDEX_SHEET = ("https://oss-ch.csindex.com.cn/static/html/csindex/public/uploads/indices/"
               "detail/files/zh_CN/990001factsheet.pdf")
PRODUCT = "https://m.chinaamc.com/fund/008888/index.shtml"
DISCLOSURE = "https://eid.csrc.gov.cn/fund"
ROUTES = {
    "cash_rate": (
        [("央行公布的人民币存款利率表", PBC + "2968995/index.html"),
         ("央行历次利率调整", PBC + "index.html"), ("华夏公布的合同基准", PRODUCT)],
        [("PBC", "央行利率表", PBC + "index.html", "可核对挂牌基准。没有据此认定历史归档和自动复用许可。")],
        "按合同核对利率来源、历次变动、税后换算、年计息天数和节假日计提，再核逐日结果。"),
    "official_benchmark": (
        [("华夏 008888 产品页及基准定义", PRODUCT), ("证监会披露查询", DISCLOSURE)],
        [("CHINAAMC", *documents._RULES["CHINAAMC"])],
        "取得对应份额的官方组合基准逐日序列，核日期、版本和拼接。单一指数和公式均不能代替。"),
    "peer_benchmarks": (
        [("中证 990001 指数单张", INDEX_SHEET),
         ("港交所指数代码变更通告", "https://www.hkex.com.hk/eng/prod/dataprod/Documents/20-03-09%20Index%20Code%20change%20for%20CES%20China%20Semiconductor%20Index%20in%20OMD%20Index%20Feed.pdf"),
         ("国泰 008282 产品页", "https://e.gtfund.com/Etrade/Jijin/view/id/008282"),
         ("同类基金合同查询", DISCLOSURE)],
        [("TUSHARE_PRO_FUND", "指数目录接口说明", "https://tushare.pro/document/2?doc_id=94",
          "本机按已登记接口使用。目录查询没有返回 990001。接口说明不扩大许可。"),
         ("CSINDEX", "中证指数资料", INDEX_SHEET, "单张仅核名称和代码，未取得逐日行情和历史复用许可。")],
        "核 990001 的供应商映射、逐日行情和授权，并按六组合同分别核权重、利率、再平衡和合成结果。"),
}


def registrations(at):
    """只输出已登记项目及版本，不把资质、接口可访问性和本次实际通过混为一谈。"""
    with _session() as session:
        rows = session.scalars(select(SourceRegistry).where(SourceRegistry.enabled.is_(True)))
        result = {}
        for row in rows:
            verified = row.authorization_verified_at
            if (not verified or verified > at or not row.license_scope or row.retention_days <= 0
                    or row.rate_limit_per_minute <= 0 or not row.authorized_api_names):
                continue
            apis = sorted(row.authorized_api_names)
            result[row.source_code] = dict(apis=apis, verified_at=verified.isoformat(),
                                           version=digest([row.source_code, apis, row.license_scope,
                                                           verified.isoformat(), row.retention_days,
                                                           row.rate_limit_per_minute]))
    return result


def review(at, *, options=None):
    options = documents._options(at) if options is None else options
    rows = documents.review(at, options=options)
    rows["contract"]["later_notices"].extend([
        dict(name=name, url="https://fund.chinaamc.com/c/2026-12-18/" + ident + ".shtml",
             published_on="2026-12-18", kind="NOTICE", after_month_end=True)
        for name, ident in (("主代码 008887 的招募说明书更新", "1022053"), ("033193 T 类概要", "1022050"))
    ])
    summary = summarize(options, at)
    for key in BASIS:
        row = summary["rows"][key]
        approved = row["status"] == "ACCEPTED"
        sources, rights, need = ROUTES[key]
        rows[key] = dict(label=LABELS[key], as_of=summary["as_of"], free_access=True,
                         sources=[dict(name=name, url=url, kind="LOOKUP") for name, url in sources],
                         rights=[dict(provider=p, name=n, url=u, scope=s) for p, n, u, s in rights],
                         status=row.get("check"), reason=row.get("reason"), admitted=approved,
                         candidate_authorized=False, existing_evidence=row["evidence"],
                         observed={k: row[k] for k in ("unseen_days", "observed_unapproved_days", "approved_days",
                                                       "first_gap", "last_gap", "prices", "composite_verified")
                                   if k in row},
                         needs=[] if approved else [need, documents._RIGHTS_NEEDED])
    if set(rows) != EXPECTED or len(rows) != 15 or any(not r["sources"] or not r["rights"] for r in rows.values()):
        raise ValueError("FREE_SOURCES_INCOMPLETE")
    # 权限变化只触发复核。即使来源名称匹配，也不能修改原始抓取时间和历史授权。
    grants = registrations(at)
    for key, item in rows.items():
        row = summary["rows"][key]
        item.update(action=row["action"], affects=row["affects"])
        item["admitted"] = item["admitted"] and key in summary["accepted"] and key not in summary["pending"]
        if not item["admitted"] and not item["needs"]:
            item["needs"] = ["需复核评分入口与资料明细不一致的原因。"]
    return dict(fund_code=CODE, as_of=summary["as_of"], checked_at=at.isoformat(),
                inputs_hash=summary["inputs_hash"], registrations=grants, rows=rows,
                accepted=sorted(k for k, v in rows.items() if v["admitted"]),
                pending=sorted(k for k, v in rows.items() if not v["admitted"]),
                other_missing=sorted(set(summary["pending"]) - EXPECTED),
                candidate_grants_added=0, outbound_requests=0, published=False)


def brief(report):
    """巡检只带变更摘要。完整网址、声明和逐项缺口另存，不送入模型。"""
    return dict(as_of=report["as_of"], accepted=report["accepted"], pending=report["pending"],
                other_missing=report["other_missing"], registration_version=digest(report["registrations"]),
                route_version=digest(report["rows"]), candidate_grants_added=0)


def markdown(report):
    lines = ["# 008888 免费查询与使用许可", "",
             f"核查于 {report['checked_at']}，仅对应 {report['as_of']} 月评。"
             f"原 15 项中通过 {len(report['accepted'])} 项，待核 {len(report['pending'])} 项。",
             "免费入口可供个人查阅，不保证能取得完整历史。候选网址和许可说明不写入评分。", "",
             "本机已登记 " + "、".join(f"{k}（{len(v['apis'])} 个接口）"
                                    for k, v in sorted(report["registrations"].items())) + "。", ""]
    # JSON 封存会按键排序，渲染顺序固定，确保读回时仍是同一份清单。
    for i, key in enumerate((*documents.FIELDS, *BASIS), 1):
        row = report["rows"][key]
        lines.extend([f"## {i}. {row['label']}（{'已核' if row['admitted'] else '待核'}）", "",
                      " · ".join(f"[{p['name']}]({p['url']})" for p in row["sources"]), ""])
        for notice in row.get("later_notices", []):
            lines.append(f"- [{notice['published_on']} {notice['name']}]({notice['url']}) 另核生效日，不回填上月。")
        if key == "contract":
            lines.append("- 033193 T 类的费率、返还及开放条款不可替代 008888 C 类的条款。")
        obs = row["observed"]
        if "directory_days" in obs:
            lines.append(f"- 报告旁证 {obs.get('report_days', 0)} 日，除息目录另核 {obs['directory_days']} 日。"
                         f"评分可采用 {obs.get('eligible_days', 0)} 日。未命中记录不能推断全期无分红。")
        if obs.get("located_link_reports"):
            lines.append("- 已定位 " + "、".join(sorted(obs["located_link_reports"]))
                         + " 的联接基金三季报。仍缺同季底层持仓及其余主题样本。")
        if "unseen_days" in obs:
            lines.append(f"- 未见 {obs['unseen_days']} 日，已见待核 {obs['observed_unapproved_days']} 日，"
                         f"通过 {obs['approved_days']} 日。")
        if "prices" in obs:
            lines.append(f"- 价格组件已核 {list(obs['prices'].values()).count('PRICE_VERIFIED')} 组，"
                         "组合基准另核。")
        lines.extend("- " + note for note in row["needs"])
        lines.extend(f"- [{p['name']}]({p['url']}) {p['scope']}" for p in row["rights"])
        lines.append("")
    lines.extend(["## 询证文字（未发送）", "",
                  "我仅在本人电脑上研究基金，无商业发布。请确认上述资料是否有免费接口或文件，"
                  "是否允许按披露变化或交易日自动获取、在本地留存原件和校验摘要、按日生成内部评分，"
                  "以及复核 2023 年 11 月至 2026 年 11 月的历史结果。请注明适用代码、网址、日期、"
                  "请求频率、留存期限、衍生数据限制和授权起始日。如需付费，请勿开通。", ""])
    return "\n".join(lines)
