"""业务产生后复核四个后置项目。独立读回，不替换首次签收或写回正式业务。"""

from datetime import datetime

from app.services import fund_008888_auto_account as account
from app.services.direction_1d_protocol import digest
from app.services.fund_008888_sandbox_identity import CODE, bound, require
from app.services.fund_daily_advice import _complete_advice_body
from app.services.fund_daily_commander import identity
from app.services.fund_daily_quality import rating_breakdown
from app.services.fund_daily_quality_readback import DirectionUnavailable, _release_id
from app.services.fund_exposure_common import now, read
from app.services.fund_f03_preparation import scope_of


def _rating(batch, business, report, item, cutoff, execution_ok):
    ratings = business["ratings"]
    rating, = ratings["readback"]
    original = read(batch / "rating-public.json")
    if cutoff.date().isoformat() >= "2026-12-24":
        from app.services.fund_008888_sandbox_http import check_monthly

        check_monthly(original, rating, cutoff)
    else:
        require({k: v for k, v in rating.items() if k not in {"validUntil", "ratingRef"}} == original, "LATE_RATING")
    require(rating == report["ratingSnapshot"] and rating["fundCode"] == CODE and rating.get("ratingRef")
            and ratings["scope"] == [CODE] and CODE in ratings["checklist_month_covered"]
            and datetime.fromisoformat(report["generatedAt"]) < datetime.fromisoformat(rating["validUntil"]),
            "LATE_RATING")
    coverage = rating_breakdown(CODE, rating, day=cutoff.date())
    diagnosis = report.get("diagnosisSnapshot") or {}
    complete = (diagnosis.get("fundCode") == CODE and len(diagnosis.get("items") or []) == 7
                and "advice_rating" in item.get("checklist_verified", ()))
    pending = []
    if rating.get("status") != "SCORED":
        pending.append("SCORE_MISSING")
    if not complete:
        pending.append("HOLDING_DIAGNOSIS")
    if not execution_ok:
        pending.append("ACCOUNT_EXECUTION")
    return _row("advice_rating", pending, rating_version=digest(rating), coverage=coverage,
                score_read_back=True, diagnosis_checked=complete)


def _prediction(business, forecast, report, item, cutoff, execution_ok):
    try:
        release, unavailable = _release_id(business["periods"], CODE), []
    except DirectionUnavailable as exc:
        release, unavailable = exc.release_id, exc.horizons
    evidence, review = forecast["adviceEvidence"], forecast["review"]
    snapshot = dict(review, adviceEvidence=evidence, currentForecastWindow=forecast["window"])
    require(forecast["fundCode"] == evidence["fundCode"] == CODE and evidence["releaseId"] == release
            and datetime.fromisoformat(evidence["sourceCutoff"]) == cutoff
            and report["predictionSnapshot"] == snapshot and report["periodAssessments"] == review["periods"]
            and len(review["periods"]) == 4
            and cutoff <= datetime.fromisoformat(review["adoptedAt"]) <= datetime.fromisoformat(report["generatedAt"]),
            "LATE_PREDICTIONS")
    dated = account.dated_predictions(item, review["periods"])
    pending = []
    if unavailable:
        pending.append("DIRECTION")
    if not dated:
        pending.append("OFFICIAL_DATES")
    if not execution_ok:
        pending.append("ACCOUNT_EXECUTION")
    return _row("advice_predictions", pending, release_id=release, forecast_hash=digest(forecast),
                periods_read_back=4, dated=dated, missing_directions=unavailable)


def _page(batch, report, item, forecast, page, rating, prediction):
    path = batch / "isolated-advice.html"
    require(path.resolve() == path and path.stat().st_nlink == 1
            and digest(path.read_bytes().decode("utf-8")) == page["html_hash"], "LATE_PAGE")
    evidence = forecast["adviceEvidence"]
    require(item["company_release_id"] == evidence["releaseId"]
            and item["company_source_cutoff"] == evidence["sourceCutoff"], "LATE_ANNOUNCEMENT")
    checked = _complete_advice_body(report, evidence)
    rendered = (page.get("renderer") == "VUE_SSR" and page.get("component") == "HoldingAdviceDetails.vue"
                and page.get("renders") == 2 and page.get("same_content") is True
                and page.get("companies") == 10 and page.get("live_browser") is False)
    pending = []
    if not (checked and item.get("announcement_evidence_current") and item.get("advice_body_current")):
        pending.append("ANNOUNCEMENT_BODY")
    # 双次离线渲染只检查页面一致性，不签发正式浏览器重开凭证。
    if not rendered:
        pending.append("ISOLATED_RENDER")
    pending.append("PAGE_READBACK")
    if rating["pending"] or prediction["pending"]:
        pending.append("ADVICE_DEPENDENCIES")
    return _row("advice_announcement_tradeoff", pending, body_checked=checked, page_reopened=False,
                isolated_render_checked=rendered, live_browser=False, page_version=page["html_hash"],
                evidence_version=digest(evidence))


def _row(field, pending, **proof):
    return dict(field=field, status="REVIEW_REQUIRED" if pending else "NEW_VERIFIED",
                pending=pending, proof=proof)


def _due_inventory(scope):
    """隔离任务只查截点前原预测的到期范围，无权代生产写成绩或触发全账户到期接口。"""
    from sqlalchemy import text

    from app.db.session import get_engine

    require(scope.fund_code == CODE, "LATE_SCOPE")
    cutoff = datetime.fromisoformat(scope.cutoff)
    with get_engine().connect() as connection:
        connection.execute(text("SET TRANSACTION READ ONLY"))
        count = connection.execute(text("""
            SELECT count(*) FROM fund_prediction_record p
            WHERE p.mode='LIVE' AND p.fund_code=:code AND p.generated_at<=:cutoff
              AND coalesce(p.payload->>'endDate',p.payload->>'nominalEndDate')<:day
        """), dict(code=CODE, cutoff=cutoff, day=str(cutoff.date()))).scalar_one()
    return dict(mode="DUE_INVENTORY_ONLY", due=count, cutoff=scope.cutoff)


def verify(batch, state, *, report, business, forecast, page):
    """缺正式诊断、已定估值日或当批到期凭据时保留缺口。串批和篡改直接退回。"""
    scope = scope_of(bound(batch, state))
    at, cutoff = now(), datetime.fromisoformat(scope.cutoff)
    ledger = read(batch / "supplement-funds" / f"{CODE}.json")
    tasks = [r for r in ledger["items"] if r["field"] in account.DEFERRED]
    require(ledger["job_id"] == scope.batch_id and ledger["window"] == state["window"]
            and {r["field"] for r in tasks} == account.DEFERRED and len(tasks) == 4
            and all(r["fund_code"] == CODE and r["status"] == "NOT_ATTEMPTED" for r in tasks), "LATE_LEDGER")
    path = batch / "fund-business" / CODE / "business-status.json"
    require(path.resolve() == path and read(path) == business and business["identity"] == identity(state)
            and business["fund_code"] == CODE and not business.get("inputs_changed"), "LATE_BUSINESS")
    item, = business["advice"]["items"]
    require(item["report_id"] == report["reportId"] and item["fund_code"] == report["fundCode"] == CODE
            and item["decision"] == report["decision"] and item["advice_state"] == report["adviceState"]
            and item["inputs_current"] and item["read_back"]
            and cutoff <= datetime.fromisoformat(report["generatedAt"]) <= at
            < datetime.fromisoformat(report["validUntil"]), "LATE_ADVICE")
    execution_ok = account.execution_verified(batch, scope, business, report, at)
    rating = _rating(batch, business, report, item, cutoff, execution_ok)
    prediction = _prediction(business, forecast, report, item, cutoff, execution_ok)
    announcement = _page(batch, report, item, forecast, page, rating, prediction)
    due = account._outcomes(batch, state, cutoff, at, lambda: None)
    complete = bool(due and due["status"] == "NEW_VERIFIED")
    inventory = _due_inventory(scope) if due is None else None
    outcomes = _row("outcome_nav", [] if complete else ["DUE_OUTCOME_RECEIPTS"],
                    due_before=str(cutoff.date()), read_back=complete, version=digest(due), inventory=inventory)
    rows = [rating, prediction, announcement, outcomes]
    pending = [r["field"] for r in rows if r["pending"]]
    return dict(checked=len(rows), verified=not pending, verified_count=len(rows) - len(pending), pending=pending,
                rows=rows, formal=False, ledger_changed=False,
                digest=digest([scope.keys(), tasks, report, business, forecast, page["html_hash"], rows]))
