"""008888 逐项核对后只读摘要。给出下一份有用的证据，不触发重新取件或修改验收状态。"""

from app.services.direction_1d_protocol import digest
from app.services.fund_daily_profiles import VERIFIED_SOURCE_RESULTS

CHECK_GROUPS = ("financials", "fund_drawdown", "target", "sample", "company_documents", "overlap")

RECHECK = {
    "analysis_risk": "取得获准的同日合同基准，再比峰谷和基准下跌日偏离。",
    "analysis_breadth": "持仓报告或同日价格缺失、矛盾时复核原件，不能跨季补齐。",
    "analysis_operations": "核政策适用对象、量产及逐单交付、验收、回款。",
    "analysis_flows": "补同日行业分类资金与可对照的经营事件，不能按成交额认定资金流。",
    "discovery_companies": "按公司核未配对的公告正文、调研记录及事项进度。",
    "rating_execution": "补齐一年合同组合基准原值和逐日评分许可。",
    "rating_risk": "补同类合同基准和三年可比原值及许可。",
    "rating_holdings": "核完整穿透、可比组同季报告和评分复用权。",
    "rating_cost": "补同版 C 类交易费用的评分依据和复用权，运作费单列。",
    "rating_product_detail": "核基准身份、成分权重、连续偏离及评分复用权。",
    "prediction_t1": "补全板块广度及公告是否带来实际买盘的证据。",
    "prediction_t5_v1": "补逐日跟踪关系、完整板块广度与公告影响。",
    "prediction_t20_v1": "补本期可验证的交付时点、收入确认和回款进度。",
    "prediction_m6_v1": "验证量产、产能利用及订单兑现能否支撑估值假设。",
    "prediction_target_159995": "补目标基金独立日份额、复权净值、当日跟踪关系及正式索引。",
    "advice_conditions": "核实际渠道申赎状态、限额、批次适用费率和到账。",
    "prediction_company_news": "核剩余正文、适用范围及四个周期实际采用的理由。",
    "advice_overlap": "补其他持仓的同季报告及行业分类，结合当轮建议核操作影响。",
    "discovery_basics": "补当前持有人、分红拆分、净值原件和同类可比口径。",
    "discovery_policy": "补主管机关原文、生效时间、适用范围及执行证据。",
    "discovery_flows": "核行业分类资金与全市场口径，样本份额不抵现金流。",
    "discovery_articles": "取得可追溯原文，核发布时间及实际持仓关联。",
    "discovery_research": "核研报原文、同口径预测调整和反证。",
    "discovery_discussion": "有可访问且可核发布时间、身份的关联样本后再查。",
}


def _take(row, keys):
    return {k: row[k] for k in keys.split() if k in row}


def _checks(field, data):
    local = data.get("local_checks", {})
    if field.startswith("rating_"):
        details = data.get("details", {})
        return _take(details, "missing restricted local_review")
    if field == "analysis_breadth":
        return _take(data, "breadth largest_impacts full_industry")
    if field == "analysis_risk":
        return _take(local.get("nav", {}), "through one_year three_year benchmark_verified missing")
    if field in ("discovery_companies", "prediction_company_news"):
        info = data.get("directory_review", {})
        result = _take(info, "checked_companies checked_weight_pct originals matched pending survey_count conflicts")
        if info.get("companies"):
            result["priority"] = sum(len(r.get("priority_leads", {})) for r in info["companies"].values())
        if info.get("sample_change"):
            result["comparison"] = _take(info["sample_change"], "cutoff unchanged")
        return result
    if field == "prediction_target_159995":
        return _take(data, "day purpose premium_pct return_difference_pp independent benchmark_identity")
    if field == "discovery_basics":
        return _take(data, "as_of share_movements terms pending")
    if field == "advice_conditions":
        return _take(data, "fee_terms_match registered_bands_match prospectus execution_approved unconfirmed")
    if field == "advice_overlap":
        return _take(data, "report_date comparable missing known_matches common_stocks common_exposure_pct paired_pct")
    if field == "analysis_operations":
        return local.get("statements", {}).get("summary", {})
    if field in ("prediction_t20_v1", "prediction_m6_v1"):
        part = local.get("statements", {})
        return dict(link="analysis_operations", version=part["version"]) if part else {}
    if field in ("analysis_flows", "prediction_t1", "prediction_t5_v1", "discovery_flows"):
        info = local.get("rolling", {})
        if field == "prediction_t5_v1":
            return _take(info, "through base columns by_day by_fund_10k verified_each_day formal industry_flow")
        return dict(_take(local, "comparison close"),
                    **_take(info, "through sample_10k industry_status verified_each_day"))
    return data.get("screening", {})


def progress(rows):
    """清单按真实回执生成。没有核验结果时不计入已有部分数据的条目。"""
    result = {}
    for row in rows:
        field = row["field"]
        if field not in RECHECK:
            continue
        data = row.get("observations") or {}
        details = _checks(field, data)
        result[field] = dict(status=row["status"], checked=details,
                             next=None if row["status"] in VERIFIED_SOURCE_RESULTS else RECHECK[field])
    return result


def signals(items):
    """仅送出足以影响判断的数字。目录、费用推断、持仓金额和公司原文留在本机。"""
    def part(field):
        return items.get(field, {}).get("checked", {})

    operations, target = part("analysis_operations"), part("prediction_target_159995")
    risk, samples = part("analysis_risk"), part("prediction_t5_v1")
    out = {}
    if operations:
        out["financials"] = _take(operations, "period reports quarter inventory receivables contractLiabilities "
                                  "profit_up_sales_cash_down pe_if_profit_changes_pct")
        out["financials"]["limits"] = ("单季毛利率、研发费用率和长期资产购建现金支出同比。"
                                        "最后一项为经营净现金减购建支出正负。"
                                        "估值按股价不变、利润变动百分比测算，不是利润预测。")
    if risk.get("through"):
        out["fund_drawdown"] = risk
    if target.get("independent"):
        out["target"] = dict(_take(target, "day premium_pct"), gaps=target["independent"].get("gaps", {}),
                             limits="独立日回执缺行不以研究区间替代，价格指数不等于合同基准。")
    if samples.get("by_day"):
        out["sample"] = dict(_take(samples, "columns by_day verified_each_day"),
                             limits="同指数身份按日另核。样本估算不代表实际资金流。")
    if news := part("discovery_companies"):
        out["company_documents"] = _take(news, "checked_companies originals matched pending survey_count priority")
    if match := part("advice_overlap"):
        out["overlap"] = dict(match, limits="同季披露估算。两侧同股市值逐股取小后合计占组合的百分比，未核部分不补零。")
    return out


def bound_summary(state, rows):
    """原轮摘要只接纳仍与登记相符的本地结果。后续其他来源另走原验收入口。"""
    marker = state["chip_auto_receipts"]
    hashes = {field: sha for group in marker.get("groups", {}).values() for field, sha in group["hashes"].items()}
    checked = []
    for r in rows:
        if r.get("auto_receipt") and r["field"] in RECHECK:
            if hashes.get(r["field"]) != digest(r):
                raise ValueError("DAILY_AUTO_SUMMARY_CHANGED")
            checked.append(r)
    return signals(progress(checked))


def highlights(checks):
    """首屏保留关键缺口和可追查的组名，详细口径与数值可以一起读回。"""
    view = dict(groups=sorted(checks), query="--section local --field checks")
    if docs := checks.get("company_documents"):
        view["company_documents"] = _take(docs, "matched pending priority")
    if risk := checks.get("fund_drawdown"):
        view["benchmark_verified"] = risk.get("benchmark_verified")
    if samples := checks.get("sample"):
        view["sample_verified_each_day"] = samples.get("verified_each_day")
    if target := checks.get("target"):
        view["target_gaps"] = sorted(target.get("gaps", {}))
    return view


def checks_view(state, rows, field):
    """只重读本批自动签收的清单，不重复访问账户、算月评或取行情。"""
    checks = bound_summary(state, rows) if state.get("chip_auto_receipts") else {}
    if field != "checks":
        key = field.removeprefix("checks.")
        if key not in CHECK_GROUPS:
            raise ValueError("FOCUS_QUERY")
        checks = {key: checks[key]} if key in checks else {}
    return dict(part=field, summary=checks or {"pending": "本批暂无可核对的自动回执。"},
                version=digest([state.get("chip_auto_receipts"), field, checks]), formal=False)
