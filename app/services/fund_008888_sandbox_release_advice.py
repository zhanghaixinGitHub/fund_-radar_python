"""用本轮预测、同版披露和即时个人账本生成隔离持仓建议。参考条款没有执行授权。"""

from datetime import datetime
from decimal import ROUND_HALF_UP, Decimal
from uuid import uuid4

from app.services import fund_008888_sandbox_release_runtime as runtime
from app.services.direction_1d_protocol import digest
from app.services.fund_008888_daily_scope import _verified
from app.services.fund_008888_rehearsal_account import reference_terms
from app.services.fund_008888_sandbox_identity import CODE, require
from app.services.fund_daily_advice import _complete_advice_body
from app.services.fund_daily_profiles import VERIFIED_SOURCE_RESULTS
from app.services.fund_exposure_common import read
from app.services.fund_f03_preparation import Preparation, scope_of
from app.services.fund_ready_account import AccountReaders


def execution(batch, state, clock):
    observed = {}

    def reader(scope):
        row = AccountReaders(batch).account_reader(scope)
        observed.update(version=row["business_version"], channel=(row.get("trade_conditions") or {}).get("channel"))
        return row

    service = Preparation(account_reader=reader, clock=clock)
    copy = dict(state)
    service.bind(copy)
    record = service.execution(copy)
    if record["status"] == "VERIFIED":
        require(observed.get("channel") == "支付宝", "EXECUTION_PLATFORM")
    return dict(record, receipt_hash=digest(record)), observed["version"]


def _companies(batch, cutoff, *, layout=2):
    require(layout in (1, 2), "COMPANY_LAYOUT")
    profile = read(batch / "fund-profiles.json")[CODE]
    portfolio = profile["market_portfolio"]
    require(portfolio == _verified(profile, cutoff) and len(portfolio["watch"]) == 10, "COMPANY_DISCLOSURE")
    ledger = {r["field"]: r for r in read(batch / "supplement-funds" / f"{CODE}.json")["items"]}
    directory = ledger["discovery_companies"]["observations"]["directory_review"]
    statements = ledger["analysis_operations"]["observations"].get("local_checks", {}).get("statements") or {}
    if statements:
        require(statements["version"] == digest([statements["companies"], statements["summary"]])
                and statements["summary"]["period"] == portfolio["as_of"], "COMPANY_STATEMENTS")
    companies, total = [], Decimal(0)
    for stock in sorted(portfolio["watch"], key=lambda s: Decimal(str(s["combined_pct"])), reverse=True):
        security, symbol = stock["security"], stock["symbol"]
        close = ledger["CLOSE:" + security]
        quote = close["observations"]["quote"]
        require(close["status"] in VERIFIED_SOURCE_RESULTS and quote["symbol"] == security
                and datetime.fromisoformat(quote["closed_at"]) <= cutoff, "COMPANY_QUOTE")
        weight = Decimal(str(stock["combined_pct"]))
        pct = Decimal(str(quote["change_pct"]))
        require(0 < weight <= 100 and pct.is_finite(), "COMPANY_PRICE")
        total += weight
        effect = pct * weight / 100
        leads = len(directory["by_symbol"].get(symbol, []))
        reason = f"{quote['date']}收盘涨跌幅为{pct:+.2f}%，按披露权重估算。"
        statement = statements.get("companies", {}).get(security)
        if statement and statement.get("quarter"):
            require(statement["name"] == stock["name"] and Decimal(str(statement["weight_pct"])) == weight,
                    "COMPANY_STATEMENT_BINDING")
            cash = Decimal(statement["quarter_sales_cash_change_cny"]) / 100000000
            # 新版只在表头列一次持仓报告日。旧版仅供只读还原已留档的失败页面。
            period = f"截至{portfolio['as_of']}的单季" if layout == 1 else "该季度"
            reason += f"{period}销售收现同比变动{cash:+.2f}亿元。"
        reviewed = directory["companies"].get(symbol, {}).get("originals") or {}
        dates = [r["listed"] for r in reviewed.values() if "financial_report" in r.get("topics", [])
                 and r["listed"] < cutoff.date().isoformat()]
        if dates:
            reason += f"已核财报公告日期为{max(dates)}。"
        if leads:
            reason += f"目录中的{leads}条线索需逐条对照原文，未据此认定新增订单或回款。"
        else:
            reason += "目录未匹配到公司线索，仍需核实最新进展。"
        companies.append(dict(stockCode=symbol, name=stock["name"], weightPct=f"{weight:.2f}",
                              impact=f"估算贡献{effect:+.3f}个百分点", reason=reason))
    require(len({r["stockCode"] for r in companies}) == 10 and total <= 100, "COMPANY_WEIGHTS")
    result = dict(holdingAsOf=portfolio["as_of"], coveragePct=f"{total:.2f}", companies=companies, recentEvents=[])
    if layout == 2:
        result["companyLayout"] = layout
    return result


def _assessment(topic, supplied):
    # “已核”专项说明不等同于确认利空。模型未确认时不得推导确认结论。
    if supplied is None:
        return dict(status="NOT_CONFIRMED", assessment=topic["effect"])
    if isinstance(supplied, str):
        supplied = dict(status="NOT_CONFIRMED", assessment=supplied)
    require(supplied["status"] in {"CONFIRMED", "NOT_CONFIRMED"} and supplied["assessment"].strip(),
            "ADVICE_ASSESSMENT")
    require(supplied["status"] != "CONFIRMED" or topic["status"] == "VERIFIED", "ADVICE_UNVERIFIED_TOPIC")
    return dict(status=supplied["status"], assessment=supplied["assessment"])


def forecast(batch, state, release_id, view, cases, advice, *, layout=2):
    window = state["window"]
    cutoff = datetime.fromisoformat(scope_of(state).cutoff)
    source = view["periods"][0]["sourceCutoff"]
    require(datetime.fromisoformat(source) == cutoff, "ADVICE_CUTOFF")
    by_horizon = {row["case"]["horizon"]: row["analysis"]["review"]["fund_analysis"]["topics"] for row in cases}
    reviewed = advice or {}
    evidence = dict(fundCode=CODE, releaseId=release_id, sourceCutoff=source,
                    market=_assessment(by_horizon["T5_V1"]["breadth"], reviewed.get("market")),
                    operations=_assessment(by_horizon["T20_V1"]["operations"], reviewed.get("operations")),
                    **_companies(batch, cutoff, layout=layout))
    first = view["periods"][0]
    return dict(fundCode=CODE, review=view, adviceEvidence=evidence,
                window=dict(baseNavDate=first["baseNavDate"], targetNavDate=first["startDate"],
                            calendarVersion=window["calendar_version"], nextWindowOpenAt=window["next_window_open_at"],
                            periods=[]))


def _terms(batch, state, account):
    fallback = reference_terms(batch, scope_of(state).cutoff)
    terms = (account or {}).get("terms")
    if terms is None:
        return fallback
    from app.services.fund_008888_sandbox_terms import verify

    require(terms == verify(batch, state) and terms["platform"] == "支付宝"
            and not terms["formal"] and terms["execution_approved"] is False, "REFERENCE_TERMS")
    return terms if terms.get("reference_available") else fallback


def check_estimate(receipt, terms, report):
    """同一批公开原件和实时账本只能支持参考建议，不能把未知条件升级成已核。"""
    from app.services.fund_008888_research_estimate import reference_report

    estimate = receipt["estimate"]
    originals = [r for r in (terms or {}).get("evidence", []) if r["id"] == "prospectus"]
    require(len(originals) == 1 and terms["reference_available"] is True and terms["verified"] is False
            and terms["platform"] == receipt["platform"] == "支付宝"
            and terms["fund_code"] == receipt["code"] == CODE and terms["share_class"] == "C"
            and terms["batch_binding"] == receipt["binding"] == estimate["binding"]
            and terms["missing"] == receipt["missing"] and receipt["missing"]
            and receipt["conditions"] == digest(estimate)
            and originals[0]["article_id"] == estimate["source"]
            and originals[0]["sha256"] == estimate["original"]
            and originals[0]["published_date"] == estimate["published_date"]
            and terms["execution_approved"] is receipt["execution_approved"] is False
            and terms["advice_only"] is receipt["advice_only"] is True
            and reference_report(report), "ESTIMATE_CHANGED")


def _overlap(batch, personal, row):
    """复算本批已签收的同季公开持股，不依赖其他基金的预测工作流或日批目录。"""
    from app.services.fund_008888_auto_account import INVALID, _weights
    from app.services.fund_pilot_analysis import exposure

    proof = row.get("observations") or {}
    unknown = dict(checked=False)
    if (not personal["portfolioComplete"] or not proof.get("two_layers_match")
            or not proof.get("disclosure_version") or not proof.get("report_date")):
        return unknown
    at = datetime.fromisoformat(row["attempted_at"])
    positions = {r["fundCode"]: Decimal(str(r["marketValue"])) for r in personal["portfolio"]}
    if (CODE not in positions or len(positions) != len(personal["portfolio"])
            or any(not v.is_finite() or v < 0 for v in positions.values())):
        return unknown
    profile = read(batch / "fund-profiles.json")[CODE]["market_portfolio"]
    period = proof["report_date"]
    try:
        own = exposure(CODE, at)
        if (profile["as_of"] != period or not own["watch"] or own["weight_missing"]
                or any(own[k] != profile[k] for k in ("reports", "watch", "target_fund_pct", "basis"))):
            return unknown
        target = _weights(own["watch"])
    except INVALID:
        return unknown
    matches, seen, amounts = [], {CODE: own}, {}
    for code, value in positions.items():
        if code == CODE:
            continue
        try:
            other = seen[code] = exposure(code, at)
            if (other["reports"].get(code, {}).get("endDate") != period
                    or not other["watch"] or other["weight_missing"]):
                continue
            weights = _weights(other["watch"])
        except INVALID:
            continue
        shared = weights.keys() & target.keys()
        amount = sum((value * weights[key] / 100 for key in shared), Decimal(0))
        amounts[code] = amount
        if amount:
            names = [r["name"] for r in other["watch"] if r["security"] in shared]
            matches.append(dict(fundCode=code, stocks="、".join(dict.fromkeys(names))))
    missing = len(positions) - len(amounts) - 1
    if (not amounts or digest([profile, seen, amounts]) != proof["disclosure_version"]
            or proof.get("comparable") != len(amounts) or proof.get("missing") != missing
            or proof.get("known_matches") != len(matches)):
        return unknown
    amount = str(sum(amounts.values()).quantize(Decimal(".01"), rounding=ROUND_HALF_UP))
    # 只核到部分基金时保留已核小计，不把它放入 Java 用来作完整判断的金额字段。
    result = dict(checked=not missing, reportDate=period, funds=matches, compared=len(amounts), missing=missing)
    result["knownSubtotal" if missing else "additionalAmount"] = amount
    return result


def _diagnosis(batch, personal, day):
    from app.services.portfolio_advice import get_diagnosis_facts

    facts = get_diagnosis_facts(CODE, day).model_dump(mode="json", by_alias=True)
    names = {"MANAGER", "SCALE", "SAME_TYPE_RANK", "BENCHMARK", "DRAWDOWN", "FEE", "DIVIDEND"}
    require(facts["basis"] == "HOLDING_DIAGNOSIS_FACTS_V1" and facts["asOfDate"] == day.isoformat()
            and facts["fundCode"] == CODE and len(facts["items"]) == 7
            and {row["item"] for row in facts["items"]} == names
            and all(row["verdict"] in {"VALID", "CHANGED", "INSUFFICIENT"} and len(row["evidence"]) <= 2000
                    and len(row["source"]) <= 100 for row in facts["items"]), "DIAGNOSIS_FACTS")
    ledger = read(batch / "supplement-funds" / f"{CODE}.json")
    row, = [r for r in ledger["items"] if r["field"] == "advice_overlap"]
    evidence = row.get("observations", {})
    # 未披露的部分没有可比权重。保留本轮已核范围，不能把部分重叠百分比当作全部重叠金额。
    fields = ("report_date", "comparable", "missing", "known_matches", "common_stocks",
              "common_exposure_pct", "paired_pct", "method", "complete_industry_coverage")
    coverage = {key: evidence[key] for key in fields if key in evidence}
    overlap = _overlap(batch, personal, row)
    coverage["all_positions_compared"] = overlap["checked"]
    coverage["disclosure_matched"] = "compared" in overlap
    return dict(facts, disclosedOverlap=overlap, observedOverlap=coverage)


def advise(store, forecast, rating, account, clock):
    batch, state = store.batch, store.state
    receipt, version = execution(batch, state, clock)
    if (account or {}).get("execution"):
        provided = dict(account["execution"])
        provided.pop("receipt_hash", None)
        actual = dict(receipt)
        actual.pop("receipt_hash")
        # 再读的查验时间不同，但账户、渠道、执行条件和材料版本必须一致。
        for item in (provided, actual):
            item.pop("checked_at", None)
        require(provided == actual, "ACCOUNT_VERSION")
    require("NO_POSITIVE_POSITION" not in receipt.get("missing", []), "NO_POSITIVE_POSITION")
    terms = _terms(batch, state, account) if receipt["status"] != "VERIFIED" else None
    before = runtime.personal(batch, state)
    snapshot = dict(forecast["review"], currentForecastWindow=forecast["window"],
                    adviceEvidence=forecast["adviceEvidence"])
    diagnosis = _diagnosis(batch, before, clock().date())
    at = clock()
    report = runtime.decide(batch, dict(personal=before, review=snapshot, rating=rating, diagnosis=diagnosis,
                                        alipayEstimate=receipt["status"] == "ESTIMATED", at=at.isoformat()))
    if receipt["status"] not in {"VERIFIED", "ESTIMATED"}:
        note = ("支付宝按公开条款近似估算，仅供参考。开放状态、限额、分笔费用和实际到账须在办理时确认。"
                if terms else "支付宝适用交易条款待核。此建议不能用于确认交易条件。")
        report["missingOptionalFactors"].append(note)
        if report.get("decision"):
            report["adviceState"] = "QUALIFIED"
    generated = clock()
    report.update(diagnosisSnapshot=diagnosis, predictionSnapshot=snapshot, ratingSnapshot=rating, fundCode=CODE,
                  generatedAt=generated.isoformat(), knowledgeCutoff=generated.isoformat(), reportId=str(uuid4()),
                  assessmentDate=at.date().isoformat())
    if receipt["status"] == "ESTIMATED":
        check_estimate(receipt, terms, report)
    require(before == runtime.personal(batch, state) and generated < datetime.fromisoformat(report["validUntil"]),
            "PERSONAL_CHANGED")
    readback = store.insert("advice", dict(report=report, account_hash=digest(before), version=version,
                                           execution=receipt, reference_terms=terms))
    require(readback["report"] == report and report["periodAssessments"] == forecast["review"]["periods"]
            and report["positionSnapshot"] == report["personalSnapshot"]["position"]
            and report["positionSnapshot"]["fundCode"] == CODE, "ADVICE_READBACK")
    return read_advice(store, clock)


def read_advice(store, clock):
    row = store.load("advice")
    report = row["report"]
    receipt, version = execution(store.batch, store.state, clock)
    require(version == row["version"] and row["account_hash"] == digest(runtime.personal(store.batch, store.state))
            and clock() < datetime.fromisoformat(report["validUntil"]), "ADVICE_EXPIRED")
    for key in ("status", "version", "conditions", "binding", "overlap", "missing", "estimate", "platform",
                "advice_only", "execution_approved"):
        require(receipt.get(key) == row["execution"].get(key), "EXECUTION_CHANGED")
    if receipt["status"] == "ESTIMATED":
        check_estimate(receipt, row["reference_terms"], report)
    return dict(report, applicability="CURRENT"), row["execution"]


def business(state, periods, rating, report, execution, release_id):
    from app.services.fund_daily_commander import identity

    evidence = report["predictionSnapshot"]["adviceEvidence"]
    complete = _complete_advice_body(report, evidence)
    dated = all(row["counts_as_dated_forecast"] for row in periods)
    diagnosis = report["diagnosisSnapshot"]
    verified = []
    if rating["status"] == "SCORED" and diagnosis["fundCode"] == CODE and len(diagnosis.get("items", [])) == 7:
        verified.append("advice_rating")
    item = dict(fund_code=CODE, read_back=True, inputs_current=report["applicability"] == "CURRENT",
                status=report["adviceState"], advice_state=report["adviceState"], decision=report["decision"],
                report_id=report["reportId"], generated_at=report["generatedAt"],
                daily_reference_advice=report.get("dailyReferenceAdvice") is True,
                reassessment_conditions=report["reassessmentConditions"],
                missing=report["missingOptionalFactors"], execution_constraints=report["executionConstraints"],
                checklist_verified=verified, checklist_current_predictions=dated,
                company_release_id=evidence["releaseId"],
                company_source_cutoff=evidence["sourceCutoff"],
                company_symbols=[row["stockCode"] for row in evidence["companies"]],
                announcement_evidence_current=evidence["releaseId"] == release_id and complete,
                advice_body_current=complete)
    return dict(identity=identity(state), fund_code=CODE, periods=periods,
                ratings=dict(scope=[CODE], checklist_month_covered=[CODE], readback=[rating],
                             newRule=dict(items=[dict(fundCode=CODE, status=rating["status"])])),
                advice=dict(items=[item], f03_execution=execution))
