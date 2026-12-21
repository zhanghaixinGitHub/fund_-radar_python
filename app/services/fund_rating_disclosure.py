"""区分指标的采样频率和原件的披露频率。缺少计提天数不等于缺少同样多份公告。"""

from datetime import datetime

from app.services.direction_1d_protocol import ZONE

SINCE = datetime(2026, 12, 19, 9, 40, tzinfo=ZONE)
VERSION = "DISCLOSURE_V1"
PERIODIC = frozenset({"report", "holdings", "target_159995", "peer_holdings", "restricted_assets", "cash",
                      "turnover", "flows", "issuer_exposure", "noncash_denominator"})
TERMS = frozenset({"contract", "share_terms", "purchase_fee", "redemption_365", "annual_operation_fee",
                   "benchmark_terms_history", "strategy", "conversion", "last_trade"})
EVENTS = frozenset({"dividend", "manager_history", "manager_duties", "governance"})
RATES = frozenset({"cash_rate", "term_deposit_after_tax"})
PRICES = frozenset({"ndx", "equity_index", "bond_index", "index_980017", "cny_fixing"})
BENCHMARKS = frozenset({"official_benchmark", "peer_benchmarks"})
GROUPS = frozenset({"peer_group", "theme_group", "peer_eligibility", "nasdaq_eligibility"})


def cadence(field):
    key = field.partition(":")[0]
    if key in PERIODIC:
        return "REPORT_OR_CORRECTION", "SAME_REPORT_PERIOD"
    if key in TERMS:
        return "EFFECTIVE_VERSION", "TERMS_AT_DATE"
    if key in EVENTS:
        return "EVENT_OR_PERIOD_CONFIRMATION", "EVENT_HISTORY"
    if key in RATES:
        return "RATE_OR_CALCULATION_RULE_CHANGE", "DAILY_ACCRUAL"
    if key in PRICES:
        return "MARKET_SESSION", "OBSERVED_CLOSE_OR_FIXING"
    if key in BENCHMARKS:
        return "PROVIDER_SERIES_OR_RULE_CHANGE", "DAILY_COMPOSITE"
    if key in GROUPS:
        return "COHORT_OR_ELIGIBILITY_CHANGE", "FROZEN_COHORT"
    if key == "nav":
        return "SHARE_DISCLOSURE_CALENDAR", "OBSERVED_NAV"
    return "CALENDAR_OR_VERSION_CHANGE", "REVIEW"


def worklist(maintenance, missing, gaps):
    result = {}
    for key in missing:
        trigger, target = cadence(key)
        check = maintenance["checks"].get(key, {})
        status = check.get("status")
        held = maintenance.get("held", {}).get(key, {}).get("reason")
        if status in {"NO_PERMISSION", "DENIED", "EXPIRED"} or (
                not gaps.get(key) and held in {"HISTORICAL_GRANT_PENDING", "ISSUER_REUSE_RIGHTS_PENDING"}):
            trigger = "AUTHORIZATION_OR_SOURCE_CHANGE"
        elif key.startswith("dividend") and (check.get("zero_inferred") is False or check.get("event_hits")):
            trigger = "EVENT_OR_PERIOD_CONFIRMATION"
        result[key] = dict(trigger=trigger, disclosure=cadence(key)[0], input=target,
                           missing_dates=len(gaps.get(key, ())), status=status,
                           retry_daily=trigger in {"MARKET_SESSION", "SHARE_DISCLOSURE_CALENDAR"})
    return result


def pending_details(plan, field, missing):
    maintenance = plan.get("maintenance", {})
    work = maintenance.get("worklist")
    if not work:
        return {}
    details = dict(triggers={k: work[k]["trigger"] for k in missing[:32] if k in work})
    denied = [k for k in missing if k in work and work[k]["trigger"] == "AUTHORIZATION_OR_SOURCE_CHANGE"]
    if denied:
        details.update(reason="NO_PERMISSION", restricted=denied[:32])
    checks = maintenance["checks"]
    peer = checks.get("peer_group", {})
    if "peer_group" in missing and peer.get("status") == "FREQUENCY_REVIEWED":
        details["frequency"] = dict(peer=peer["peer"], retry_daily=False, version=peer["review_hash"],
                                    actions=peer["actions"], observations=peer["observed_and_expected"])
    prices = checks.get("price_metrics", {})
    if field in {"rating_execution", "rating_risk"} and prices.get("price_series"):
        details["price_components"] = dict(verified=prices["price_series"], missing=prices["missing"],
                                           version=prices["version"], composite_verified=False)
    return details


def adapt(plan, available, dates, peers):
    """保留原始缺件和权利待办，只改确实有替代依据的指标依赖。"""
    maintenance = plan["maintenance"]
    checks = maintenance["checks"]
    maintenance["worklist"] = worklist(maintenance, plan["missing"], plan["missing_dates"])
    if plan["fund_code"] != "008888" or "adjusted_return" not in checks:
        return
    from app.services.fund_rating_adjusted_return import applicable

    if not applicable(checks["adjusted_return"], peers, dates, available):
        return
    if set(plan["missing"]).intersection({"official_month_end", "valuation_calendar", "history_window",
                                          "nav", "peer_group", "peer_eligibility", *("nav:" + p for p in peers)}):
        return
    # 只替换已复算的排名。跟踪与风险仍走各自的日频算法和完整基准核验。
    keys = plan["dependencies"]["rating_return"]
    plan["dependencies"]["rating_return"] = [
        k for k in keys if k.partition(":")[0] != "dividend"] + ["adjusted_return"]
    maintenance["independent_checks"] = [k for k in plan["missing"] if k.partition(":")[0] == "dividend"]
    maintenance["return_basis"] = "REPLAY_ADJUSTED_NAV"
