"""T18 三端交接的内存演练。只接收上游隔离样本，不读取服务、写业务库或签发正式验收。"""

from copy import deepcopy
from datetime import date, timedelta
from decimal import Decimal
from uuid import UUID

from app.services import fund_f03_impact as research
from app.services import fund_f04_release as release
from app.services.direction_1d_protocol import digest
from app.services.fund_daily_analysis import PERIODS, VERSION
from app.services.fund_daily_commander import business_result, identity
from app.services.fund_daily_quality import CROSS_MARKET_FIELDS, _cross_market, rating_breakdown
from app.services.fund_daily_quality_readback import release_binding
from app.services.fund_evidence_index import Scope, hashed
from app.services.fund_f03_preparation import Preparation, scope_of
from app.services.fund_f03_us_sample import sample_input
from app.services.prediction_window_v2 import window as planning_window

_CONDITIONS = {
    "subscription": "申购按模拟渠道当日限额核对", "redemption": "赎回按两地开放安排核对",
    "confirmation": "确认日遇休市顺延", "settlement": "确认后按渠道到账",
    "fees": "费用按 C 类持有天数核对", "overlap": "已核本人持仓重叠",
}


def _require(ok, key):
    if not ok:
        raise ValueError("STAGE6_RELEASE_" + key)


def _source(scope, inputs, target):
    _require(isinstance(inputs, dict) and "packet_hash" in inputs, "INPUT")
    payload = deepcopy(inputs)
    fingerprint = payload.pop("packet_hash")
    _require(fingerprint == digest(payload) and payload["fixture_only"] is True
             and payload["production_accepted"] == 0 and payload["binding"] == digest(scope.keys())
             and (payload["owner_hash"], payload["batch_id"], payload["cutoff"], payload["fund_code"])
             == (scope.owner_hash, scope.batch_id, scope.cutoff, scope.fund_code), "BINDING")
    data = payload["data"]
    code = scope.fund_code
    _require(data["fund_code"] == code and data["information_cutoff"] == scope.cutoff
             and data["f03_research"]["binding"] == payload["binding"], "RESEARCH")
    window = payload["window"]
    _require((target is None or str(target) == window["target_nav_date"])
             and window == planning_window(release._at(scope.cutoff)), "WINDOW")
    reviews = payload["reviews"]
    _require(set(reviews) == set(PERIODS), "PERIODS")
    view = research.report(data)
    refs = set(view["specialty"]["evidence_refs"])
    cases, rows = [], []
    prior = None
    analyzed = (release._at(scope.cutoff) + timedelta(minutes=15)).isoformat()
    for period in PERIODS:
        row = reviews[period]
        _require(row["horizon"] == period and row["fund_code"] == code and row["output_kind"] == "DATED_ANALYSIS"
                 and row["start_date"] == window["target_nav_date"] and row["estimated_end_date"] is None
                 and row["decision"] in {"UP", "DOWN"}, "PERIOD")
        end = date.fromisoformat(row["end_date"])
        _require(end > prior if prior else str(end) == row["start_date"], "END_DATE")
        prior = end
        _require(all(factor["quotes"] and set(factor["quotes"]) <= refs for factor in row["factors"])
                 and row["strongest_counter"] and row["change_conditions"] and row["limitations"], "BASIS")
        cases.append(dict(analysis=dict(review=row)))
        rows.append(dict(horizonId=period, kind=row["output_kind"], baseNavDate=window["base_nav_date"],
                         startDate=row["start_date"], endDate=row["end_date"], estimatedEndDate=None,
                         sourceCutoff=scope.cutoff, analysisAt=analyzed, decision=row["decision"],
                         summary=row["summary"],
                         primaryReason=row["primary_reason"], counterReason=row["counter_reason"],
                         conditions=row["change_conditions"], limitations=row["limitations"]))
    assessment = research.readback(data, cases, job_id=scope.batch_id)
    _require(assessment["periods"] == payload["periods"] and assessment["packet_hash"] == payload["research_hash"]
             and assessment["formal_count"] == payload["formal_count"] == 4, "APPROVAL")
    prior_rating = payload["rating"]
    hashed(prior_rating["input_hash"])
    rating = dict(prior_rating["public"], ratingRef=prior_rating["batch_id"], validUntil=prior_rating["valid_until"])
    _require(prior_rating["read_back"] is True and prior_rating["state"] == "PUBLISHED_READBACK"
             and rating["fundCode"] == code and rating["asOfDate"] == prior_rating["as_of"]
             and rating["ratingRef"] and rating["ratingRef"] != scope.batch_id
             and release._at(rating["validUntil"]) > release._at(scope.cutoff), "RATING")
    coverage = rating_breakdown(code, rating, day=date.fromisoformat(scope.cutoff[:10]))
    _require(coverage == prior_rating["coverage"], "COVERAGE")
    research.verify_rating(coverage, assessment)
    return rating, coverage, rows, assessment, view["specialty"]["metrics"]


def _execution(scope, state, cutoff):
    # 单独生成本人执行条件；不把建议时点的事实带入前面的预测输入。
    code = scope.fund_code
    at = (cutoff + timedelta(minutes=10)).isoformat()
    owner = scope.owner_hash
    account = dict(owner_scope=owner, binding=digest(scope.keys()), business_version=digest([owner, code, at]),
                   advice_as_of=at, trade_conditions=dict(fund_code=code, verified=True, source_ref="example:terms"),
                   positions=[dict(owner_hash=owner, version="example", checked_at=at, fund_code=code,
                                   shares="1", weights={"fixture": "5"})])
    if code == "017437":
        account["periods"] = sample_input()["periods"]
        for group in account["periods"].values():
            for field, item in group["cross_market"].items():
                item.update(result=_CONDITIONS[field], checked_at=at, published_at=at)
                if field == "overlap":
                    item["owner_scope"] = owner
    service = Preparation(account_reader=lambda _: account, clock=lambda: cutoff + timedelta(minutes=11))
    service.bind(state)
    result = service.execution(state)
    return dict(result, receipt_hash=digest(result))


def _time(value):
    at = release._at(value)
    return f"{at.year}/{at.month}/{at.day} {at:%H:%M:%S}"


def _pages(report, cutoff):
    code = report["fundCode"]
    page = dict(url=f"http://127.0.0.1:5173/portfolio/{code}?tab=advice", report_id=report["reportId"],
                periods=[], companies=[], limits="")
    if code == "017437":
        brief = report.get("adviceBrief")
        missing = report["missingOptionalFactors"]
        limits = ["本次缺少什么", *missing] if missing else []
        limits.extend(["操作前需要留意", *report["executionConstraints"],
                       "什么变化后需要再看", *report["reassessmentConditions"]])
        if brief:
            panel = [brief["action"], *brief["reasons"], brief["reconsider"], "操作限制与复查条件"]
            page["limits"] = "\n".join(limits)
        else:
            panel = [release.SUPPORTED[report["decision"]], report["summary"], *limits]
        for row in report["periodAssessments"]:
            trend = "偏上" if row["decision"] == "UP" else "偏下"
            page["periods"].append(" ".join([release.LABELS[row["horizonId"]] + " · " + trend,
                                             row["startDate"] + " → " + row["endDate"], row["summary"],
                                             row["primaryReason"], "反对因素与取舍：" + row["counterReason"],
                                             *row["limitations"], "资料截至 " + _time(row["sourceCutoff"])]))
    else:
        brief = report["adviceBrief"]
        disclosure = report["diagnosisSnapshot"]["disclosedOverlap"]
        overlap = "当时的持仓重叠仍待核实。"
        if disclosure["checked"]:
            amount = disclosure["additionalAmount"]
            overlap = (f"按当时已披露的持仓估算，你持有的其他基金约有{amount}元也投向同一批股票。" if Decimal(amount)
                       else "按当时可比的已披露持仓，未查到其他基金持有同一批股票。")
        title = {"HOLD": "为什么先持有", "REDUCE": "为什么考虑减仓", "AVOID": "为什么暂缓操作"}[report["decision"]]
        panel = [brief["action"], title, *brief["reasons"]]
        if code == "008888":
            panel.append(overlap)
        panel.extend(["什么时候考虑减仓" if report["decision"] == "HOLD" else "什么情况下重新评估",
                      brief["reconsider"], "依据截至 " + _time(brief["sourceCutoff"])])
        if brief.get("estimatedEndDate"):
            panel.append(f"二十日预计到期{brief['estimatedEndDate']}，正式估值日待确认")
        if code == "002112":
            panel.extend(["持仓重叠", overlap, "近期公告与前十大公司影响",
                          f"按 {brief['holdingAsOf']} 季报披露的前十大股票"])
        else:
            panel.extend(["前十家公司对基金的影响", f"按 {brief['holdingAsOf']} 季报合并基金直接持股与底层ETF间接持股"])
        panel.append(f"约占基金净资产 {brief['coveragePct']}%。")
        for company in brief["companies"]:
            at = release._at(company["publishedAt"]) if company.get("publishedAt") else None
            when = f"{at.month}月{at.day}日 {at:%H:%M}" if at else ""
            page["companies"].append(" ".join([company["name"], company["weightPct"] + "%", when,
                                               company["impact"], company["reason"]]))
        panel.extend(page["companies"])
    page["panel"] = "\n".join(panel)
    return [dict(deepcopy(page), captured_at=(cutoff + timedelta(minutes=m)).isoformat()) for m in (35, 40)]


def _report(scope, release_id, rating, rows, cutoff, window):
    code = scope.fund_code
    forecast = dict(fundCode=code, window=dict(baseNavDate=window["base_nav_date"],
                                               targetNavDate=window["target_nav_date"]))
    forecast["window"].update(nextWindowOpenAt=window["next_window_open_at"],
                              calendarVersion=window["calendar_version"])
    view = dict(fundCode=code, releaseId=release_id, periods=rows,
                adoptedAt=(cutoff + timedelta(minutes=20)).isoformat())
    forecast["review"] = view
    snapshot = dict(view, currentForecastWindow=forecast["window"])
    # 演练的持仓净值已在 16 日披露，17 日只是比较基准，不能用当天尚未公布的净值。
    portfolio = dict(fundCode=code, marketValue="100.00", cost="100.00", holdingGain="0.00",
                     navDate="2026-12-16", issue=None)
    position = dict(portfolio, shares="1", frozenShares="0", availableShares="1")
    funding = dict(status="ACTIVE", confirmedAt=scope.cutoff,
                   input=dict(requiredAmount="0", affordableLossAmount="10", willingLossPct="10"))
    personal = dict(position=position, preference="BALANCED", funding=funding, plans=[], orders=[], rule=None,
                    portfolio=[portfolio], portfolioComplete=True, portfolioMarketValue="100.00",
                    knownWeightPct="100.00")
    identifier = str(UUID(digest(["isolated-advice", scope.keys(), release_id, rating, rows])[:32]))
    reconsider = rows[2]["conditions"][0]
    report = dict(reportId=identifier, ownerHash=scope.owner_hash, fundCode=code, generationStatus="SUCCEEDED",
                  decision="HOLD", strategyVersion=release.VERSION, applicability="CURRENT", applicabilityMessage="",
                  adviceState="READY", summary="隔离演练，暂时保留现有份额。", dataAsOf=rating["asOfDate"],
                  generatedAt=(cutoff + timedelta(minutes=30)).isoformat(),
                  validUntil=(cutoff + timedelta(minutes=90)).isoformat(), personalSnapshot=personal,
                  positionSnapshot=position, ratingSnapshot=rating, predictionSnapshot=snapshot, periodAssessments=rows,
                  qualityAssessment="基金质量：按本次隔离评分核对。", timingAssessment="综合两段样例预测，仍有反证。",
                  personalAssessment="样例账户仍有正份额。", facts=["仅作隔离验收。"], neutralEvidence=[],
                  supportingEvidence=[rows[0]["primaryReason"]], opposingEvidence=[rows[0]["counterReason"]],
                  executionConstraints=list(_CONDITIONS.values()) if code == "017437" else ["样例渠道已核对"],
                  missingOptionalFactors=[], reassessmentConditions=[reconsider], modelRefs=[], adviceBrief=None)
    if code != "017437":
        companies = [dict(stockCode=f"{n:06d}", name=f"隔离公司{n:02d}", weightPct="5.00",
                          impact=f"样例影响{n:02d}", reason=f"样例原因{n:02d}") for n in range(1, 11)]
        companies[2]["publishedAt"] = (cutoff - timedelta(hours=8)).isoformat()
        evidence = dict(fundCode=code, releaseId=release_id, sourceCutoff=scope.cutoff,
                        holdingAsOf="2026-09-30", coveragePct="50.00", companies=companies, recentEvents=[])
        evidence.update(market=dict(status="CONFIRMED", assessment="样例市场已核实"),
                        operations=dict(status="CONFIRMED", assessment="样例经营已核实"))
        forecast["adviceEvidence"] = snapshot["adviceEvidence"] = evidence
        report["adviceBrief"] = dict(evidence, action="继续持有，暂缓加仓", reasons=[rows[0]["primaryReason"]],
                                     reconsider=reconsider)
        report["diagnosisSnapshot"] = dict(disclosedOverlap=dict(checked=True, additionalAmount="0.00",
                                                                 reportDate="2026-09-30"))
    return deepcopy(report), deepcopy(forecast)


def handoff(code, *, owner_hash, batch_id, cutoff, inputs, owner_id="owner", release_id=None,
            target_nav_date=None, decide=None):
    """接收前段已核完整样本。调试载荷仅供内存内组件和结束验收联测。"""
    cutoff = release._at(cutoff if isinstance(cutoff, str) else cutoff.isoformat())
    scope = Scope(owner_hash, code, batch_id, cutoff.isoformat())
    _require(owner_id == "owner" and owner_hash == digest(owner_id) and code in release.CODES and inputs, "OWNER")
    try:
        rating, coverage, rows, assessment, metrics = _source(scope, inputs, target_nav_date)
    except (KeyError, TypeError, AttributeError, IndexError) as error:
        raise ValueError("STAGE6_RELEASE_INPUT") from error
    release_id = release_id or str(UUID(digest(["isolated-release", inputs["packet_hash"]])[:32]))
    window = deepcopy(inputs["window"])
    checked = cutoff + timedelta(minutes=41)
    state = dict(scope=[code], scope_hash=digest([code]), owner_user_id=owner_id, window=window,
                 scope_selection=dict(policy="SINGLE_HOLDING", fund_code=code, ranked=[dict(fund_code=code)]),
                 supplement_run_id=batch_id, checked_at=checked.isoformat())
    _require(scope.keys() == scope_of(state).keys(), "SCOPE")
    execution = _execution(scope, state, cutoff)
    research.verify_execution(execution, digest(scope.keys()), code, cutoff, assessment)
    report, forecast = _report(scope, release_id, rating, rows, cutoff, window)
    if decide is not None:
        report = decide(report, deepcopy(forecast))
    item = dict(fund_code=code, read_back=True, inputs_current=True, decision=report["decision"],
                status=report["adviceState"], advice_state=report["adviceState"], report_id=report["reportId"],
                daily_reference_advice=report.get("dailyReferenceAdvice") is True, generated_at=report["generatedAt"],
                execution_constraints=report["executionConstraints"], missing=report["missingOptionalFactors"],
                reassessment_conditions=report["reassessmentConditions"], checklist_current_predictions=True,
                pending_dependencies=[])
    periods = [dict(horizon=h, status="SAVED_AND_READ_BACK", review_complete=True, counts_as_dated_forecast=True,
                    direction_available=True, record_ids=[f"{release_id}:{code}:{h}"]) for h in PERIODS]
    business = dict(identity=identity(state), fund_code=code, periods=periods, advice=dict(items=[deepcopy(item)],
                    f03_execution=execution), ratings=dict(readback=[deepcopy(rating)], scope=[code],
                    newRule=dict(items=[dict(fundCode=code, status=rating["status"])]), checklist_month_covered=[code]))
    ledger = {}
    if code == "017437":
        _require(set(_CONDITIONS) == set(CROSS_MARKET_FIELDS), "CONDITIONS")
        observations = {k: dict(source="模拟已核条件", result=v, status="VERIFIED") for k, v in _CONDITIONS.items()}
        ledger["cross_market"] = _cross_market(dict(observations=dict(cross_market=observations)), item)
    else:
        ledger["company_symbols"] = [c["stockCode"] for c in report["adviceBrief"]["companies"]]
    analysis = dict(version=VERSION, fund_code=code, cutoff=scope.cutoff, metrics=metrics,
                    basis_hash=inputs["research_hash"], periods=deepcopy(inputs["periods"]), f03=assessment)
    bound = release_binding(state, business, release_id, forecast["review"],
                            release._at(forecast["review"]["adoptedAt"]), analysis)
    quality = dict(fund_code=code, information_cutoff=scope.cutoff, rating=coverage, ledger=ledger,
                   refresh=dict(fixture_only=True, source_hash=inputs["packet_hash"]), issues=[], passed=True,
                   release=dict(release_id=release_id, periods=sorted(PERIODS), analysis=analysis, binding=bound,
                                market=dict(fixture_only=True, metrics_hash=digest(metrics))))
    outcome = business_result(business, state, code)
    _require(all(outcome[k] for k in ("receipt_bound", "reviews_saved", "rating_delivered", "predictions_complete",
                                      "advice_delivered")), "BUSINESS")
    validation = release._compare(state, business, report, forecast, quality, checked_at=checked)
    pages = _pages(report, cutoff)
    observation = release.check_pages(report, pages, cutoff=cutoff, checked_at=checked)
    summary = dict(status="ISOLATED_MATCHED", passed=True, fixture_only=True, production_accepted=0,
                   evidence_eligible=False, binding=digest(scope.keys()), fund_code=code, batch_id=batch_id,
                   cutoff=scope.cutoff, release_id=release_id, release_id_hash=validation.pop("release_hash"),
                   release_hash=digest(dict(report=report, forecast=forecast, quality=quality)), periods=len(periods),
                   rating_complete=outcome["rating_complete"], rating_delivered=outcome["rating_delivered"],
                   advice_complete=outcome["advice_complete"], advice_delivered=outcome["advice_delivered"],
                   advice_state=item["advice_state"], daily_reference_advice=item["daily_reference_advice"],
                   cross_market_checks=sum(map(len, execution.get("cross_market", {}).values())),
                   **validation, **observation)
    return dict(summary=summary, state=state, business=business, quality=quality, report=report,
                forecast=forecast, pages=pages)


def run(code, *, owner_hash, batch_id, cutoff, inputs, owner_id="owner", release_id=None,
        target_nav_date=None, decide=None):
    """只返回这次模拟交接的计数和摘要，不是现场通过凭据。"""
    return handoff(code, owner_hash=owner_hash, batch_id=batch_id, cutoff=cutoff, inputs=inputs, owner_id=owner_id,
                   release_id=release_id, target_nav_date=target_nav_date, decide=decide)["summary"]
