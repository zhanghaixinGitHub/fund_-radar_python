"""每日建议的正式生成与数据库读回；只生成报告，不调用交易入口。"""

from collections import Counter
from datetime import datetime
from decimal import Decimal, InvalidOperation

from sqlalchemy import text

from app.commands.fund_prediction_followthrough import owner_scope
from app.commands.holding_advice_inventory import core_engine
from app.commands.verify_holding_advice import VERSION
from app.services.direction_1d_protocol import ZONE, digest
from app.services.fund_exposure_common import now


def reference_advice_delivered(row):
    """带条件建议和暂缓加仓均需有实际操作、缺项及改判条件。"""
    return (row.get("daily_reference_advice") is True
            and row.get("status") == row.get("advice_state") == "QUALIFIED"
            and row.get("decision") in {"HOLD", "REDUCE", "AVOID"}
            and bool(row.get("missing")) and bool(row.get("reassessment_conditions")))


def _nonblank(value):
    return isinstance(value, str) and bool(value.strip())


def _nonnegative(value):
    try:
        number = Decimal(str(value))
        return number.is_finite() and number >= 0
    except InvalidOperation:
        return False


def _complete_advice_body(report, evidence):
    brief = report.get("adviceBrief") or {}
    action = {"HOLD": "继续持有", "REDUCE": "考虑减仓", "AVOID": "暂缓操作"}.get(report.get("decision"))
    reasons = brief.get("reasons")
    reconsider = brief.get("reconsider")
    companies = brief.get("companies")
    recent_events = brief.get("recentEvents")
    overlap = (report.get("diagnosisSnapshot") or {}).get("disclosedOverlap") or {}
    limits = report.get("executionConstraints")
    return bool(
        action and _nonblank(brief.get("action")) and brief["action"].startswith(action)
        and isinstance(reasons, list) and reasons and all(map(_nonblank, reasons))
        and _nonblank(reconsider) and reconsider in (report.get("reassessmentConditions") or [])
        and brief.get("sourceCutoff") == evidence.get("sourceCutoff")
        and _nonblank(brief.get("holdingAsOf")) and brief["holdingAsOf"] == evidence.get("holdingAsOf")
        and _nonnegative(brief.get("coveragePct")) and brief["coveragePct"] == evidence.get("coveragePct")
        and isinstance(companies, list) and len(companies) == 10 and companies == evidence.get("companies")
        and all(isinstance(row, dict) and _nonnegative(row.get("weightPct"))
                and all(_nonblank(row.get(field)) for field in ("stockCode", "name", "impact", "reason"))
                for row in companies)
        and len({row["stockCode"] for row in companies}) == 10
        and recent_events == evidence.get("recentEvents")
        and (recent_events is None or isinstance(recent_events, list) and all(
            isinstance(row, dict)
            and all(_nonblank(row.get(field)) for field in ("publishedAt", "title", "impact", "url"))
            for row in recent_events))
        and (overlap.get("checked") is False or (overlap.get("checked") is True
             and _nonblank(overlap.get("reportDate")) and _nonnegative(overlap.get("additionalAmount"))))
        and (report.get("fundCode") in {"008888", "002112"}
             or isinstance(limits, list) and limits and all(map(_nonblank, limits)))
    )


def company_evidence_hash(evidence):
    """绑定披露期、覆盖率和逐家影响，列表保留实际顺序。"""
    return digest({k: evidence.get(k) for k in ("holdingAsOf", "coveragePct", "companies", "recentEvents")})


def announcement_readback(report, code, day, applicable, *, release_id=None):
    """正式与演练从读回的报告提取同一组信息。精确时刻和当批来源另由独立核验复算。"""
    prediction = (report or {}).get("predictionSnapshot") or {}
    raw = prediction.get("adviceEvidence") if isinstance(prediction, dict) else None
    evidence = raw if isinstance(raw, dict) else {}
    companies = evidence.get("companies") if isinstance(evidence.get("companies"), list) else []
    cutoff = str(evidence.get("sourceCutoff", ""))
    same_day = cutoff[:10] == day
    if code == "008888" and day >= "2026-12-24":
        try:
            instant = datetime.fromisoformat(cutoff)
            same_day = instant.utcoffset() is not None and str(instant.astimezone(ZONE).date()) == day
        except (ValueError, OverflowError):
            same_day = False
    current = bool(applicable and evidence.get("fundCode") == code and evidence.get("releaseId")
                   and (release_id is None or evidence["releaseId"] == release_id)
                   and same_day and len(companies) == 10)
    result = dict(company_release_id=evidence.get("releaseId"), company_source_cutoff=evidence.get("sourceCutoff"),
                  company_symbols=[r.get("stockCode") for r in companies if isinstance(r, dict)],
                  announcement_evidence_current=current,
                  advice_body_current=current and _complete_advice_body(report, evidence))
    if code == "008888" and current:
        result["company_evidence_hash"] = company_evidence_hash(evidence)
    return result


def read_saved_advice(owner, receipt, *, backend=None, engine_factory=core_engine, announcement_date=None):
    """独立检查只读正式报告，绝不调用生成接口。"""
    engine, rows = engine_factory(), []
    try:
        with engine.connect() as connection:
            for item in receipt.get("items", []):
                code, report_id = item["fund_code"], item.get("report_id")
                if not report_id:
                    rows.append({"fund_code": code, "read_back": False, "status": item["status"]})
                    continue
                value = connection.execute(text(
                    "SELECT payload FROM portfolio_decision_report "
                    "WHERE user_id=:owner AND fund_code=:code AND report_id=:report"
                ), {"owner": owner, "code": code, "report": report_id}).scalar_one_or_none()
                matched = bool(value and value.get("strategyVersion") == VERSION
                               and value.get("fundCode") == code and value.get("reportId") == report_id
                               and value.get("decision") == item.get("decision")
                               and value.get("adviceState") == item.get("advice_state"))
                if reference_advice_delivered(item):
                    matched = (matched and value.get("dailyReferenceAdvice") is True
                               and value.get("missingOptionalFactors") == item["missing"]
                               and value.get("reassessmentConditions") == item["reassessment_conditions"])
                estimate = (receipt.get("f03_execution") or {}).get("status") == "ESTIMATED"
                if estimate or (value or {}).get("alipayEstimate"):
                    from app.services.fund_008888_research_estimate import reference_report

                    matched = matched and estimate and reference_advice_delivered(item) and reference_report(value)
                applicable, applicability = False, "UNVERIFIED"
                if matched and backend is not None:
                    try:
                        live = backend.get(backend.settings.core_service_base_url
                            + f"/internal/v1/holding-advice/users/{owner}/funds/{code}/current")
                        applicability = (live or {}).get("applicability", "UNVERIFIED")
                        applicable = bool(live and live.get("reportId") == report_id and applicability == "CURRENT")
                        if estimate:
                            applicable = applicable and reference_report(live)
                    except Exception:
                        applicable, applicability = False, "READ_FAILED"
                check = {"fund_code": code, "report_id": report_id, "read_back": matched,
                         "inputs_current": applicable, "applicability": applicability, "status": item["status"]}
                if code == "017437" and matched and applicable:
                    snapshot = value.get("predictionSnapshot") or {}
                    check["forecast_adopted_at"] = snapshot.get("adoptedAt")
                    check["forecast_cutoffs"] = {
                        p["horizonId"]: p.get("sourceCutoff") for p in snapshot.get("periods", [])
                    }
                    check["constraints_current"] = (
                        value.get("executionConstraints", []) == item.get("execution_constraints", []))
                if announcement_date is not None:
                    check.update(announcement_readback(value, code, announcement_date, applicable))
                    if applicable and code == "008888" and announcement_date >= "2026-12-24":
                        current = announcement_readback(live, code, announcement_date, True)
                        if (live.get("fundCode") != code or live.get("adviceBrief") != value.get("adviceBrief")
                                or any(check[k] != v for k, v in current.items())):
                            check.update(announcement_evidence_current=False, advice_body_current=False)
                rows.append(check)
    finally:
        engine.dispose()
    return rows


def generate_advice(backend, scope, dependencies, *, engine_factory=core_engine, alipay_estimate=False):
    """同轮评分和四周期处理之后执行；未齐的依赖不能借旧建议冒充完成。

    每只独立失败，正式接口保存的原文必须与数据库一致。相同输入由正式接口
    复用原报告；这里保留真实生成时间，不改旧报告日期制造新增。
    """
    if alipay_estimate and (alipay_estimate is not True or scope != ["008888"]):
        raise ValueError("DAILY_ADVICE_ESTIMATE_SCOPE")
    params = {"dailyReference": "true"}
    if alipay_estimate:
        params["alipayEstimate"] = "true"
    rows = []
    engine = engine_factory()
    try:
        for code in scope:
            row = {"fund_code": code, "checked_at": now().isoformat(), "read_back": False}
            try:
                if code not in owner_scope(backend.settings, backend.owner):
                    row.update(status="REMOVED_FROM_HOLDINGS")
                    rows.append(row)
                    continue
                pending = dependencies.get(code, [])
                row["pending_dependencies"] = pending
                # 资料缺项仍交正式规则核对个人风险条件；不能提前吞掉已触及限制的提示。
                if getattr(backend, "directory", None) is not None:
                    from app.services.fund_daily_budget import assert_daily_budget

                    assert_daily_budget(backend.directory, now())
                response = backend.client.post(
                    backend.settings.core_service_base_url
                    + f"/internal/v1/holding-advice/users/{backend.owner}/funds/{code}/generate",
                    params=params,
                    timeout=90,
                )
                response.raise_for_status()
                value = response.json()
                if value.get("fundCode") != code or value.get("strategyVersion") != VERSION:
                    raise ValueError("DAILY_ADVICE_IDENTITY_MISMATCH")
                with engine.connect() as connection:
                    saved = connection.execute(
                        text(
                            "SELECT payload FROM portfolio_decision_report "
                            "WHERE user_id=:owner AND fund_code=:code AND report_id=:report"
                        ),
                        {"owner": backend.owner, "code": code, "report": value["reportId"]},
                    ).scalar_one()
                if saved != value:
                    raise ValueError("DAILY_ADVICE_DATABASE_READBACK_MISMATCH")
                if alipay_estimate or value.get("alipayEstimate"):
                    from app.services.fund_008888_research_estimate import reference_report

                    if not alipay_estimate or not reference_report(value):
                        raise ValueError("DAILY_ADVICE_ESTIMATE_MISMATCH")
                personal = value.get("personalSnapshot") or {}
                rating = value.get("ratingSnapshot") or {}
                diagnosis = value.get("diagnosisSnapshot") or {}
                checklist_verified = []
                if (personal.get("portfolioComplete")
                        and (personal.get("position") or {}).get("fundCode") == code
                        and personal.get("knownWeightPct") is not None
                        and all(isinstance(personal.get(key), list) for key in ("orders", "plans"))):
                    checklist_verified.append("advice_ledger")
                if (rating.get("status") == "SCORED" and rating.get("fundCode") == code
                        and diagnosis.get("fundCode") == code
                        and len(diagnosis.get("items") or []) == 7
                        and not any(step.get("step") in {"MONTHLY_RATING", "COMPLETE_RATING"} for step in pending)):
                    checklist_verified.append("advice_rating")
                row.update(
                    read_back=True,
                    report_id=value["reportId"],
                    generated_at=value.get("generatedAt"),
                    advice_state=value.get("adviceState"),
                    decision=value.get("decision"),
                    missing=value.get("missingOptionalFactors", []),
                    daily_reference_advice=value.get("dailyReferenceAdvice") is True,
                    reassessment_conditions=value.get("reassessmentConditions", []),
                    execution_constraints=value.get("executionConstraints", []),
                    checklist_verified=checklist_verified,
                    status=value.get("adviceState") if value.get("adviceState") in {
                        "READY", "QUALIFIED", "INSUFFICIENT", "FAILED"
                    } else "FAILED",
                )
                reference_delivered = reference_advice_delivered(row)
                if pending or reference_delivered:
                    row["current_period_complete"] = False
                if pending and not reference_delivered:
                    # 兼容个人风险线触发的减仓回执。普通旧报告不能替代本期判断。
                    if not (not row["daily_reference_advice"] and row["status"] == "QUALIFIED"
                            and row["decision"] == "REDUCE" and row["missing"]):
                        row.update(status="WAITING_INPUTS", missing=pending)
            except Exception as error:
                # 不保存可能带请求头或连接凭据的异常正文。
                row.update(status="FAILED", failure=type(error).__name__)
            rows.append(row)
    finally:
        engine.dispose()
    counts = dict(Counter(row["status"] for row in rows))
    complete = all(row["read_back"] and row["status"] != "FAILED"
                   and row.get("current_period_complete") is not False for row in rows)
    return {
        "status": "SUCCEEDED" if complete else "ACTION_REQUIRED",
        "checked_at": now().isoformat(),
        "scope": list(scope),
        "counts": counts,
        "reports_read_back": sum(row["read_back"] for row in rows),
        "actionable_count": sum(row["status"] in {"READY", "QUALIFIED"} for row in rows),
        "items": rows,
    }
