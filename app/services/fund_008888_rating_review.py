"""008888 收盘后只读复查评分资料。按原评分入口计算覆盖范围，不生成评分或新发布。"""

from datetime import datetime

from app.services.direction_1d_protocol import ZONE, digest
from app.services.fund_evidence_index import Scope
from app.services.fund_exposure_common import now, read, save
from app.services.fund_f03_rating import plan_rating
from app.services.fund_ready_account import AccountReaders
from app.services.fund_stage4_rating import CHIP_ACTIONS
from app.services.simulation_recovery import check_storage

CODE = "008888"
# 已冻结的历史包继续使用原有派工内容，不能因本次升级更改原批次摘要。
SINCE = datetime(2026, 12, 18, 18, 21, tzinfo=ZONE)
LABELS = {
    "contract": "基金合同及修订", "share_terms": "C 类份额条款",
    "annual_operation_fee": "年综合运作费率", "purchase_fee": "申购费",
    "redemption_365": "持有一年赎回费", "holdings": "披露持仓", "report": "当期报告",
    "target_159995": "目标基金及权重", "peer_benchmarks": "同类合同基准逐日序列",
    "peer_holdings": "同季同类持仓及底层股票", "peer_eligibility": "同指数 C 类资格",
    "theme_group": "主题组资格", "cash_rate": "税后活期利率", "official_benchmark": "官网组合基准",
    "dividend": "008888 分红", "dividend:012630": "012630 分红", "dividend:012970": "012970 分红",
}


def summarize(options, at):
    plan = plan_rating(CODE, at.date(), **{k: v for k, v in options.items() if k != "dossier_ref"})
    details = plan["maintenance"]
    waiting = set(plan["missing"])
    required = set().union(*plan["dependencies"].values(), details.get("independent_checks", []))
    rows = {}
    for key in sorted(set(CHIP_ACTIONS) | waiting):
        meta = details["checks"].get(key, {})
        if key not in required:
            status = "REVIEW" if key in waiting else "OUT_OF_SCOPE"
        else:
            status = "REVIEW" if key in waiting else "ACCEPTED"
        seen = details["held"].get(key, {})
        gaps = plan["missing_dates"].get(key, [])
        item = dict(label=LABELS.get(key, key), status=status, check=meta.get("status"),
                    reason=meta.get("detail") or meta.get("reason"),
                    needs=meta.get("needs") or meta.get("series", {}).get("needs", []),
                    action=details["actions"].get(key),
                    affects=[k for k, v in plan["dependencies"].items() if key in v],
                    evidence=digest(meta) if meta else None)
        if key == "peer_benchmarks" and meta.get("index_components"):
            components = meta["index_components"]
            item["prices"] = {s: v["status"] for s, v in components["rows"].items()}
            item["prices"]["980017.SZ"] = ("PRICE_VERIFIED" if "index_980017" not in waiting else "REVIEW")
            item["composite_verified"] = components["composite_verified"]
        if seen or gaps or key.partition(":")[0] in {"official_benchmark", "cash_rate", "dividend", "nav"}:
            eligible = set(options["available"].get(key, []))
            if plan["month_ends"]:
                eligible = {d for d in eligible if plan["month_ends"][0] <= d <= plan["as_of"]}
            item.update(unseen_days=len(gaps), observed_unapproved_days=seen.get("count", 0),
                        approved_days=len(eligible), first_gap=gaps[0] if gaps else None,
                        last_gap=gaps[-1] if gaps else None, observation=seen.get("reason"))
        rows[key] = item
        if meta.get("local_verification"):
            item["local_verification"] = meta["local_verification"]
        if key in details.get("worklist", {}):
            item["maintenance"] = details["worklist"][key]
    extra = {}
    if "formula_review" in details:
        extra["formula_review"] = details["formula_review"]
        for field in ("tracking_review", "risk_review", "terms_review"):
            if field in details:
                extra[field] = details[field]
    if details.get("return_basis"):
        result = details["checks"]["adjusted_return"]["result"]
        extra["adjusted_return"] = dict(method=details["return_basis"], ranks=result["ranks"],
                                        score=result["score"], published=False, event_coverage=False)
    if "price_metrics" in details["checks"]:
        extra["price_metrics"] = details["checks"]["price_metrics"]
    return dict(fund_code=CODE, as_of=plan["as_of"], month=plan["rating_month"], inputs_hash=digest(options),
                accepted=sorted(k for k, v in rows.items() if v["status"] == "ACCEPTED"),
                pending=sorted(waiting), ready=plan["ready"], published=False, rows=rows, **extra)


def review(root, owner_hash, trade_day, at, *, force=False):
    """同一交易日只保存一次当前清单。后续正式轮次另外核对，不信任巡检小结。"""
    path = root / "rating-review.json"
    prior = read(path) if path.is_file() else {}
    if prior and (prior["owner_hash"] != owner_hash or datetime.fromisoformat(prior["checked_at"]) > at):
        raise ValueError("RATING_REVIEW_BINDING")
    if not force and prior.get("trade_date") == trade_day:
        return prior
    scope = Scope(owner_hash, CODE, "close-review-" + trade_day, at.isoformat())
    reader = AccountReaders(root)
    start = reader.positions(scope)
    if not start["positive"]:
        raise ValueError("RATING_NO_POSITION")
    options = reader.rating_options(scope)
    report = summarize(options, at)
    from app.services import fund_008888_free_sources as routes

    if (routes.documents.REVIEW_FROM <= at < routes.documents.history.NEXT_MONTH
            and report.get("as_of") == routes.documents.history.AS_OF):
        # 复用同次账户和整套评分核查，不访问候选网址。
        report["free_sources"] = routes.brief(routes.review(at, options=options))
    if start["business_version"] != reader.positions(scope)["business_version"]:
        raise ValueError("RATING_POSITION_CHANGED")
    report.update(owner_hash=owner_hash, trade_date=trade_day, checked_at=at.isoformat())
    if at > now():
        raise ValueError("RATING_CLOCK_CHANGED")
    check_storage()
    save(path, report, replace=True, share_materials=False)
    if read(path) != report:
        raise ValueError("RATING_REVIEW_READBACK")
    return report
