"""008888 当轮建议和结果核对。只查本人账本和已保存的回执，不生成建议或到期结果。"""

from datetime import datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path

from sqlalchemy import text

from app.services import fund_008888_account as account
from app.services.direction_1d_protocol import ZONE, digest
from app.services.fund_008888_daily_scope import CODE, TARGET
from app.services.fund_daily_supplements import funding_evidence, task_key
from app.services.fund_exposure_common import now, read
from app.services.fund_f03_nav import _snapshot, _usable
from app.services.fund_f03_preparation import scope_of
from app.services.fund_pilot_analysis import exposure
from app.services.fund_ready_account import AccountReaders, _owner, _session
from app.services.fund_ready_account_rating import _visible

BUSINESS = frozenset({"advice_rating", "advice_predictions", "advice_announcement_tradeoff"})
DEFERRED = BUSINESS | {"outcome_nav"}
FIELDS = DEFERRED | {"advice_ledger", "advice_funding", "advice_overlap", "advice_conditions"}
INVALID = (LookupError, ValueError, TypeError, ArithmeticError, AttributeError, FileNotFoundError)


def _check(ok, reason):
    if not ok:
        raise ValueError("CHIP_AUTO_ACCOUNT_" + reason)


def _entry(source, summary, follow, details, status="REVIEW_REQUIRED"):
    return dict(status=status, attempted_source=source, summary=summary, next_source=follow,
                observations=details)


def _load(owner, at, *, report):
    """同一只读事务固定组合分母和本份额个人输入。明细仅供内存计算。"""
    engine = account.core_engine()
    try:
        with engine.connect() as conn:
            conn.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
            params = dict(u=owner, c=CODE, day=at.date())
            raw = conn.execute(account._QUERY, params).mappings().one_or_none()
            _check(raw is not None, "NO_POSITION")
            rows = conn.execute(text("""
                SELECT fund_code,snapshot,updated_at,issue FROM sim_position
                WHERE user_id=:u AND (snapshot->>'shares')::numeric>0 ORDER BY fund_code
            """), params).mappings()
            portfolio = {r["fund_code"]: dict(r) for r in rows}
            _check(CODE in portfolio, "NO_POSITIVE_POSITION")
            latest = None
            if report:
                latest = conn.execute(text("""
                    SELECT payload FROM portfolio_decision_report WHERE user_id=:u AND fund_code=:c
                    ORDER BY generated_at DESC,report_id DESC LIMIT 1
                """), params).scalar_one_or_none()
            return dict(raw), portfolio, latest
    finally:
        engine.dispose()


def _nav(position, at):
    """按建议核对时刻读最近正式估值。只要净值版本、授权或可用日改变就重新核对。"""
    day = account._day(position["navDate"])
    if not at.date() - timedelta(days=14) <= day <= at.date():
        return None
    with _session() as session:
        snapshot = _snapshot(session, CODE, day, at.date())
        selected, conflicts = _usable(snapshot)
        source = selected.get(day)
        rows = [r for r, name in snapshot.navs if r.nav_date == day and name == source]
        if (not source or snapshot.last != day or snapshot.symbol != CODE + ".OF" or conflicts or len(rows) != 1
                or not _visible(rows[0], at) or not rows[0].content_hash or snapshot.grants[source].verified > at
                or Decimal(str(rows[0].unit_nav)) != account._number(position["unitNav"])):
            return None
        row = rows[0]
        return digest([source, snapshot.grants[source].fingerprint, day, row.content_hash, row.unit_nav,
                       row.updated_at, row.ann_date, row.source_published_at])


def _market_values(portfolio, at):
    values = {}
    for code, row in portfolio.items():
        snap = row["snapshot"]
        if (code != snap.get("fundCode") or row["issue"] or snap.get("issue") or row["updated_at"] > at
                or account._number(snap["shares"]) <= 0 or account._day(snap["navDate"]) > at.date()):
            return {}
        values[code] = account._number(snap["marketValue"])
    return values


def _ledger(raw, portfolio, review, values, at):
    position = raw["snapshot"]
    checks = dict(available_checked="AVAILABILITY_REVIEW" not in review["pending"],
                  position_checked="POSITION_REVIEW" not in review["pending"])
    try:
        value = account._number(position["marketValue"])
        expected = (account._number(position["shares"]) * account._number(position["unitNav"])).quantize(
            Decimal("0.00000001"), rounding=ROUND_HALF_UP)
        # 模拟账本市值按八位小数计，亏损允许为负。缺少任何持仓市值时不能给出组合占比。
        total = sum(values.values())
        checks.update(value_matches=value == expected and value > 0,
                      gain_matches=Decimal(str(position["holdingGain"])) == value - account._number(position["cost"]),
                      weight_checked=bool(values and len(portfolio) == len(values) and total > 0
                                          and values[CODE] == value and 0 < value / total <= 1),
                      pending_orders_checked=all(o["status"] == "PENDING" and account._number(
                          o["amount"] if o["side"] == "BUY" else o["shares"]) > 0 for o in raw["orders"] or []),
                      plans_checked=all(p["fund_code"] == CODE and p["status"] == "ACTIVE"
                                        and account._number(p["amount"]) > 0 for p in raw["plans"] or []))
        nav = _nav(position, at)
    except INVALID:
        nav = None
    checks["nav_checked"] = bool(nav)
    ok = all(checks.values())
    keys = ("positive", "available", "pending_buy", "pending_sell", "active_plans", "unavailable_lots",
            "availability_basis", "nav_date")
    details = dict(checks=checks, nav_version=nav, **{k: review[k] for k in keys})
    if not checks["position_checked"] and account.position_issue(raw) == "POSITION_DIVIDEND_PENDING":
        return _entry("本人正份额、结算账本和正式净值版本",
                      "净值与账本分开核验。分红凭据不足，持仓仍待结算，建议未通过账户核验。",
                      "待分红核验覆盖最新净值并由账本重新结算后，核对持仓版本和组合占比。",
                      dict(details, position_issue="POSITION_DIVIDEND_PENDING"))
    return _entry("本人正份额、结算账本和正式净值版本",
                  "已核份额、当期待卖冻结、估值、组合占比、成本盈亏、待确认订单及定投。" if ok else
                  "已读本人账本，仍有份额、估值、订单、成本盈亏或组合占比未核齐。",
                  "生成建议时重新核对账本及净值版本，按未通过的核对项补查。", details,
                  "NEW_VERIFIED" if ok else "REVIEW_REQUIRED")


def _funding(raw, proof):
    active = account._funding_matches(raw, proof)
    # 有用款需求还要核现金覆盖和实际到账。不能单凭偏好页已填写就签完此项。
    cash = account._number(raw["funding"]["payload"]["requiredAmount"]) > 0 if active else None
    due = (proof.get("observations") or {}).get("review_due")
    ok = active and not cash and bool(due)
    details = dict(active_confirmation=active, review_date_checked=bool(due), cash_coverage_required=cash,
                   confirmation_version=digest([raw["preference"], raw["funding"], proof.get("observations")]))
    status = "NEW_VERIFIED" if ok else "ACCESS_REQUIRED" if proof["status"] == "ACCESS_REQUIRED" else "REVIEW_REQUIRED"
    return _entry("本人最后确认或撤销的资金安排和持有偏好",
                  "已核当前确认版本、偏好、用款、可承受损失及复查期限。" if ok else
                  "需核现金覆盖、赎回条件与实际到账日。" if cash else "有效确认、偏好或复查期限仍待核。",
                  "安排到期、撤销或变更后按本人最新确认重核。有用款需求时另核现金和到账。", details, status)


def _conditions(directory, cutoff, at, review):
    from app.services.fund_008888_local_rating import fees

    facts = dict(registered_bands_match=review["fee_schedule_matches"], execution_approved=False,
                 unconfirmed=["channel", *account.CONDITIONS])
    try:
        monthly = fees(directory, cutoff, at)
        facts.update(monthly_terms_version=digest(monthly["sources"]), monthly_as_of=monthly["brief"]["as_of"])
    except INVALID:
        facts["monthly_terms_version"] = None
    # 同渠道五项原件仍由原 trade_review 承接，不能把月评条款或模拟费率当作交易凭证。
    return _entry("当前登记的费率分档和留存的月评费率原件",
                  "已查登记费率。实际申赎、限额、到账和按持有批次适用的费用仍缺同渠道凭据。",
                  "由原交易条件核对入口逐项核本轮实际渠道和适用版本。", facts)


def attach_terms(results, receipts, cutoff):
    """同一轮已验招募书能核费率和通常划款时限，不能证明账户的实时渠道状态。"""
    row = next((v for k, v in results.items() if k[1] == "advice_conditions"), None)
    base = receipts.get((CODE, "discovery_basics", str(cutoff.date())), {})
    terms = base.get("observations", {}).get("terms") or {}
    if (not row or base.get("information_cutoff") != cutoff.isoformat()
            or not base.get("auto_receipt") or not terms.get("article_id")
            or terms.get("transfer_is_arrival") is not False or not terms.get("other_channels_set_limits")):
        return
    details = row["observations"]
    details["prospectus"] = terms
    details["terms_version"] = digest(base)
    details["fee_terms_match"] = bool(details.get("registered_bands_match") and
                                     Decimal(terms["subscription_pct"]) == 0 and
                                     Decimal(terms["redemption_lt7_pct"]) == Decimal("1.50") and
                                     Decimal(terms["redemption_ge7_pct"]) == 0)
    row["summary"] = ("已核本份额招募书的申赎费率、直销下限和通常划款时限。"
                      "划款不等于到账。实际渠道、暂停、限额、适用批次和到账仍待核。")


def _weights(rows):
    result = {r["security"]: account._number(r["combined_pct"]) for r in rows}
    _check(len(result) == len(rows) and all(v >= 0 for v in result.values())
           and sum(result.values()) <= 100, "OVERLAP_WEIGHT")
    return result


def _overlap(directory, at, portfolio, values, guard):
    """仅比较同季公开权重，金额仅在内存按市值计算，缺披露的部分不按零计。"""
    try:
        profile = read(directory / "fund-profiles.json")[CODE]["market_portfolio"]
        own = exposure(CODE, at)
    except INVALID:
        return _entry("本人持仓估值及两层报告", "本轮两层披露或持仓版本不齐，尚不能计算同股金额。",
                      "先核本份额及目标基金同季完整权重，再查其他正份额。", dict(two_layers_match=False))
    reports = own["reports"]
    period = reports.get(CODE, {}).get("endDate")
    same = bool(period and reports.get(TARGET, {}).get("endDate") == period and own["watch"]
                and not own["weight_missing"] and profile.get("fund_code") == CODE and profile.get("share") == "C"
                and profile.get("target") == TARGET and all(own[k] == profile.get(k)
                    for k in ("reports", "watch", "target_fund_pct", "basis")))
    seen, missing, matched, amounts = {CODE: own}, 0, 0, {}
    aggregate = {}
    if same and values:
        own_weights = _weights(own["watch"])
        aggregate = dict.fromkeys(own_weights, Decimal(0))
        for code, value in values.items():
            if code == CODE:
                continue
            guard()
            try:
                other = seen[code] = exposure(code, at)
            except INVALID:
                missing += 1
                continue
            rows = other["watch"]
            if (other["reports"].get(code, {}).get("endDate") != period or not rows or other["weight_missing"]):
                missing += 1
                continue
            try:
                weights = _weights(rows)
            except INVALID:
                missing += 1
                continue
            shared = {s: value * weights[s] / 100 for s in weights.keys() & aggregate.keys()}
            amounts[code] = sum(shared.values(), Decimal(0))
            for symbol, amount in shared.items():
                aggregate[symbol] += amount
            matched += int(amounts[code] > 0)
    else:
        missing = len(portfolio) - 1
    details = dict(disclosure_version=digest([profile, seen, amounts]), report_date=period, two_layers_match=same,
                   comparable=len(amounts), missing=missing, known_matches=matched if amounts else None,
                   complete_industry_coverage=False, operation_effect_reviewed=False)
    if amounts and sum(values.values()) > 0 and min(values.values()) >= 0:
        paired = sum(min(aggregate[s], values[CODE] * own_weights[s] / 100) for s in own_weights)
        details.update(common_stocks=sum(v > 0 for v in aggregate.values()),
                       common_exposure_pct=str(round(sum(amounts.values()) * 100 / sum(values.values()), 6)),
                       paired_pct=str(round(paired * 100 / sum(values.values()), 6)),
                       method="按同季披露估算。其他基金同股市值、逐股两侧取小后的配对市值均除以组合总市值。")
    return _entry("本人持仓估值及同报告期披露的持股权重",
                  f"同季可核算其他持仓 {len(amounts)} 只，另有 {missing} 只待核。完整行业重叠和操作影响待核。",
                  "补同季披露、剩余权重及行业分类，再结合本次建议核对实际影响。", details)


def _outcome_pages(directory, one, day, guard):
    """按原分页面单重建一日回执，不能只凭目录里的成功计数签收。"""
    items, ids, versions = [], set(), []
    for index in range(100):
        guard()
        path = directory / "one-day-outcome-batches" / f"{day}-{index:03d}.json"
        if not path.is_file():
            return None
        page = read(path)
        rows = page["items"]
        if (page["dueBefore"] != day or not page["checked"] == page["completed"] == len(rows) <= 50
                or page["pending"] or page["failed"]):
            return None
        for row in rows:
            key = row.get("forecastId")
            if not key or key in ids or row["status"] != "SUCCEEDED" or row["fundCode"] != CODE:
                return None
            ids.add(key)
        items.extend(rows)
        versions.append(digest(page))
        cursor = page.get("nextCursor")
        if not cursor:
            return digest(versions) if items == one["items"] else None
        if not rows or rows[-1]["forecastId"] != cursor:
            return None
    return None


def _outcomes(directory, state, cutoff, at, guard):
    day = str(cutoff.date())
    history, daily = (directory / f"{name}-outcomes.json" for name in ("prediction", "one-day"))
    if not history.is_file() and not daily.is_file():
        return None
    previous = read(history) if history.is_file() else {}
    one = read(daily) if daily.is_file() else {}
    if ((previous and previous != state.get("prediction_outcomes"))
            or (one and one != {k: v for k, v in state.get("one_day_outcomes", {}).items()
                               if k != "natural_month_endpoints"})
            or one.get("owner_user_id", state["owner_user_id"]) != state["owner_user_id"]
            or any(doc.get("scope") != [CODE] for doc in (one, previous) if doc)):
        return None
    # 单基金任务不调用旧的全账户到期入口。延后核验不能当成该基金已全部完成。
    ok = False
    try:
        summary = one["summary"]
        live = one["readback"]
        counts = (summary, previous["summary"])
        ok = (one["owner_user_id"] == state["owner_user_id"] and one["scope"] == previous["scope"] == [CODE]
              and cutoff <= datetime.fromisoformat(one["checked_at"]) <= at
              and one["dueBefore"] == previous["summary"]["dueBefore"] == day
              and previous["status"] == one["status"] == "SUCCEEDED"
              and all(type(row["total"]) is int and row["total"] >= 0
                      and row["total"] == row["completed"] == row["checked"]
                      and all(row[k] == 0 for k in ("failed", "pending", "remaining")) for row in counts)
              and live["total"] == live["completed"] == summary["total"] == len(one["items"])
              and live["pending"] == live["failed"] == live["remaining"] == 0
              and all(r["fundCode"] == CODE for r in one["items"]))
    except INVALID:
        pass
    pages = _outcome_pages(directory, one, day, guard) if ok else None
    ok = bool(ok and pages)
    return _entry("本轮历史预测和一日到期结果的正式回执",
                  "本轮截至前一日的到期结果已全部读回。" if ok else "本轮到期清单、正式结果或一日读回未齐。",
                  "在既有结果核验流程按实际到期日、分红口径和正式净值复查。",
                  dict(due_before=day, receipt_version=digest([previous, one, pages]), read_back=ok),
                  "NEW_VERIFIED" if ok else "REVIEW_REQUIRED")


def _bound_report(scope, business, report, at, *, pending=False):
    from app.commands.verify_holding_advice import VERSION

    item, = business["advice"]["items"]
    execution = dict(business["advice"]["f03_execution"])
    version = execution.pop("receipt_hash")
    if (version != digest(execution)
            or execution["binding"] != digest(scope.keys()) or execution["code"] != CODE
            or item["fund_code"] != report["fundCode"] or item["read_back"] is not True
            or item["inputs_current"] is not True or report["fundCode"] != CODE
            or item["report_id"] != report["reportId"] or report["strategyVersion"] != VERSION
            or report["decision"] != item["decision"] or report["adviceState"] != item["advice_state"]
            or report["adviceState"] not in {"READY", "QUALIFIED"}
            or not datetime.fromisoformat(scope.cutoff) <= datetime.fromisoformat(report["generatedAt"])
            <= at < datetime.fromisoformat(report["validUntil"])):
        return False
    if pending:
        # 缺证回执没有执行核准时间。只允许重读同批建议，不能据此确认账户。
        return (execution["status"] == "PENDING" and isinstance(execution.get("missing"), list)
                and bool(execution["missing"]) and all(isinstance(k, str) and k.strip() for k in execution["missing"]))
    return (execution["status"] in {"VERIFIED", "ESTIMATED"}
            and datetime.fromisoformat(scope.cutoff) <= datetime.fromisoformat(execution["checked_at"]) <= at)


def _report_matches(directory, scope, business, report, at):
    if not _bound_report(scope, business, report, at):
        return False
    execution = business["advice"]["f03_execution"]
    item, = business["advice"]["items"]
    if execution["status"] == "ESTIMATED":
        from app.services.fund_008888_research_estimate import reference_report, verify_current

        if not reference_report(report) or item.get("missing") != report["missingOptionalFactors"]:
            return False
        verify_current(directory, read(directory / "run.json"), business["advice"]["f03_execution"], clock=lambda: at)
        return True
    # 重读原五项执行凭证。重查纸面条款不能替代原渠道或证明当前版本仍有效。
    latest = AccountReaders(directory, clock=lambda: at).account_reader(scope)
    return (not latest.get("pending") and digest(latest["business_version"]) == execution["version"]
            and digest(latest["trade_conditions"]) == execution["conditions"])


def execution_verified(directory, scope, business, report, at):
    """只能在正式凭证通过或确实读到同批待核凭证时核查后置关联。"""
    if _report_matches(directory, scope, business, report, at):
        return True
    _check(_bound_report(scope, business, report, at, pending=True), "REPORT_BINDING")
    return False


def dated_predictions(item, periods):
    return (item.get("checklist_current_predictions") is True and len(periods) == 4
            and all(r.get("kind") == "DATED_ANALYSIS" and r.get("endDate") and not r.get("estimatedEndDate")
                    for r in periods))


def _business(directory, state, scope, report, at, fields, guard):
    from app.services.fund_daily_advice import _complete_advice_body
    from app.services.fund_daily_commander import identity
    from app.services.fund_daily_quality import rating_breakdown
    from app.services.fund_daily_quality_readback import _check_release, _read_release, _release_id
    from app.services.fund_rating import read as read_rating

    path = directory / "fund-business" / CODE / "business-status.json"
    if not path.is_file() or not report:
        return {}
    business = read(path)
    cutoff = datetime.fromisoformat(scope.cutoff)
    if (business.get("identity") != identity(state) or business.get("fund_code") != CODE
            or business.get("inputs_changed") or not business.get("advice", {}).get("items")):
        return {}
    guard()
    try:
        execution_ok = execution_verified(directory, scope, business, report, at)
    except INVALID:
        return {}
    source = "本轮正式建议、当前账本及对应的数据库发布记录"
    versions = dict(report_version=digest(report), execution_version=digest(business["advice"]["f03_execution"]))
    if not execution_ok:
        versions["pending"] = ["ACCOUNT_EXECUTION"]
    rating_version = None
    item, = business["advice"]["items"]
    result = {}
    tradeoff = "advice_announcement_tradeoff" in fields and str(cutoff.date()) >= "2026-12-24"
    if tradeoff:
        # 只有同批本人的正式报告已读回才登记核查。缺公司依据不能写成已核，也不能漏记此次检查。
        result["advice_announcement_tradeoff"] = _entry(source,
            "已读回本次建议。公司依据、预测发布、评分或正文尚未全部对上，影响待核。",
            "核对本轮发布编号、前十名单、公告原文、影响说明与页面重开记录。",
            dict(versions, body_checked=False, page_reopened=False))
    if fields & {"advice_rating", "advice_announcement_tradeoff"}:
        guard()
        try:
            rating, = business["ratings"]["readback"]
            current = read_rating([CODE], detail=True, replay=True)
            diagnosis = report["diagnosisSnapshot"]
            coverage = rating_breakdown(CODE, rating, day=cutoff.date())
            if (rating == current == report["ratingSnapshot"] and rating["status"] == "SCORED"
                    and "advice_rating" in item["checklist_verified"] and rating["ratingRef"]
                    and business["ratings"]["scope"] == [CODE]
                    and CODE in business["ratings"]["checklist_month_covered"]
                    and diagnosis["fundCode"] == rating["fundCode"] == CODE and len(diagnosis["items"]) == 7):
                rating_version = digest(rating)
                result["advice_rating"] = _entry(source,
                    f"已核本次建议的五项月评和七项持有诊断，评分口径为{coverage['kind']}。"
                    + ("" if execution_ok else "账户执行凭证仍待核。"),
                    "评分、诊断或本人持仓变更后重新核对。",
                    dict(versions, rating_version=rating_version, coverage=coverage),
                    "NEW_VERIFIED" if execution_ok else "REVIEW_REQUIRED")
        except INVALID:
            pass
    if fields & {"advice_predictions", "advice_announcement_tradeoff"} and business.get("periods"):
        guard()
        try:
            release = _release_id(business["periods"], CODE)
            frozen, cases, adopted = _read_release(CODE, release)
            _check_release(state, CODE, cutoff, frozen, cases)
            snapshot = report["predictionSnapshot"]
            original = frozen["published_view"]
            if (not cutoff <= adopted <= datetime.fromisoformat(report["generatedAt"])
                    or datetime.fromisoformat(snapshot["adoptedAt"]) != adopted or snapshot["fundCode"] != CODE
                    or report["periodAssessments"] != snapshot["periods"] or snapshot["periods"] != original["periods"]
                    or snapshot.get("releaseId", release) != release):
                return result
            versions["release_version"] = digest([release, original, business["periods"]])
            dated = dated_predictions(item, original["periods"])
            result["advice_predictions"] = _entry(source,
                ("已核建议采用的四期方向、期限和发布版本。" if dated else "四期同批读回，正式日期或适用性仍待核。")
                + ("" if execution_ok else "账户执行凭证仍待核。"),
                "复核正式估值日期、发布版本及本人偏好所需周期。", dict(versions, dated=dated),
                "NEW_VERIFIED" if dated and execution_ok else "REVIEW_REQUIRED")
            evidence = snapshot.get("adviceEvidence") or {}
            if (tradeoff and rating_version):
                from app.services.fund_008888_announcement_check import _impact
                from app.services.fund_daily_advice import announcement_readback

                checked = announcement_readback(report, CODE, str(cutoff.date()), True, release_id=release)
                saved = dict(item, **checked)
                impact = _impact(directory, state, [saved], cutoff)
                result["advice_announcement_tradeoff"] = _entry(source,
                    "已对照本轮建议与十家公司影响。目录线索不当作已核正文，公告缺件和页面重开仍待核。",
                    "按本轮原件核对公告取舍、页面重开和改判条件，未确认的日期另列。",
                    dict(versions, rating_version=rating_version, body_checked=True, page_reopened=False,
                         dated=dated, impact_hash=impact))
            elif (not tradeoff and rating_version and evidence.get("fundCode") == CODE
                    and evidence.get("releaseId") == release
                    and datetime.fromisoformat(evidence["sourceCutoff"]) == cutoff
                    and _complete_advice_body(report, evidence)):
                result["advice_announcement_tradeoff"] = _entry(source,
                    "已核同批公告、十家公司资料和建议正文。仍需确认页面重开结果及对实际操作的影响。",
                    "按本轮报告核对页面两次显示及公告取舍，保留尚缺的正式日期。",
                    dict(versions, rating_version=rating_version, body_checked=True, page_reopened=False, dated=dated))
        except INVALID:
            pass
    return result


def collect(directory, state, tasks, *, guard):
    """各项只返回可复算的摘要。未生成的下游资料不登记为取证或失败。"""
    tasks = [t for t in tasks if t.get("fund_code") == CODE and t.get("field") in FIELDS]
    if not tasks:
        return {}
    guard()
    directory = Path(directory)
    scope = scope_of(state)
    at = now().astimezone(ZONE)
    cutoff = datetime.fromisoformat(scope.cutoff).astimezone(ZONE)
    _check(scope.fund_code == CODE and scope_of(read(directory / "run.json")).keys() == scope.keys()
           and state["scope_selection"]["ranked"] == [{"fund_code": CODE}]
           and _owner(scope) == state["owner_user_id"] and cutoff <= at, "BINDING")
    day = cutoff.date().isoformat()
    fields = {t["field"] for t in tasks}
    _check(len(fields) == len(tasks) and all(
        t.get("required_date") == (None if t["field"] == "outcome_nav" else day)
        and not t.get("information_cutoff") and not t.get("refresh_plan", {}).get("candidate")
        and t["refresh_plan"]["action"] == ("DUE" if t["field"] == "outcome_nav" else "LIVE")
        for t in tasks), "TASK")
    path = directory / "fund-business" / CODE / "business-status.json"
    guard()
    raw, portfolio, report = _load(state["owner_user_id"], at, report=bool(fields & BUSINESS and path.is_file()))
    position = portfolio[CODE]
    review = account._inspect(raw, digest([CODE, position["snapshot"], position["updated_at"]]), at, settled=True)
    version = digest([scope.keys(), review["version"], portfolio])
    try:
        values = _market_values(portfolio, at)
    except INVALID:
        values = {}
    found = {}
    if "advice_ledger" in fields:
        guard()
        found["advice_ledger"] = _ledger(raw, portfolio, review, values, at)
    if "advice_funding" in fields:
        guard()
        found["advice_funding"] = _funding(raw, funding_evidence(state["owner_user_id"], at))
    if "advice_conditions" in fields:
        guard()
        found["advice_conditions"] = _conditions(directory, cutoff, at, review)
    if "advice_overlap" in fields:
        guard()
        found["advice_overlap"] = _overlap(directory, at, portfolio, values, guard)
    if "outcome_nav" in fields:
        guard()
        if checked := _outcomes(directory, state, cutoff, at, guard):
            found["outcome_nav"] = checked
    if fields & BUSINESS and report:
        guard()
        found.update(_business(directory, state, scope, report, at, fields, guard))
    guard()
    for row in found.values():
        row["observations"].update(account_version=version, advice_only=True, execution_approved=False)
    return {task_key(t): found[t["field"]] for t in tasks if t["field"] in found}
