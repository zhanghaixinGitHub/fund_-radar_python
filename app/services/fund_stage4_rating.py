"""评分补件按本月需求查漏。收取晚于截点的原件只给下一轮复核。"""

from datetime import datetime
from pathlib import Path

from app.services.direction_1d_protocol import ZONE, digest
from app.services.fund_evidence_index import stamp
from app.services.fund_exposure_common import PROJECT

CUTOVER = "2026-11-30"
PEERS = ("012630", "012970")
LEVEL_LIMIT = 4
CHIP_ACTIONS = {
    "contract": "CHECK_C_SHARE_CONTRACT_AND_AMENDMENTS",
    "share_terms": "CHECK_SHARE_TERMS_AND_EFFECTIVE_DATE",
    "annual_operation_fee": "CHECK_EFFECTIVE_C_SHARE_FEE_DOCUMENT",
    "purchase_fee": "CHECK_EFFECTIVE_C_SHARE_FEE_DOCUMENT",
    "redemption_365": "CHECK_ONE_YEAR_REDEMPTION_TERMS",
    "holdings": "CHECK_DISCLOSED_PORTFOLIO_AND_GRANT",
    "report": "CHECK_QUARTERLY_REPORT_AND_REVISIONS",
    "target_159995": "CHECK_TARGET_DISCLOSURE_AND_WEIGHT",
    "peer_benchmarks": "CHECK_UNIQUE_COMPOSITE_SERIES",
    "peer_holdings": "CHECK_SAME_QUARTER_PEER_PORTFOLIOS",
    "peer_eligibility": "CHECK_SAME_INDEX_C_SHARES",
    "theme_group": "CHECK_FROZEN_THEME_AND_HISTORY",
    "cash_rate": "CHECK_DEPOSIT_TERMS_AND_GRANT",
    "official_benchmark": "CHECK_ISSUER_VERSION_AND_GRANT",
    "dividend": "REVIEW_DIVIDEND_PERIOD_AND_NOTICE",
    **{"dividend:" + p: "REVIEW_DIVIDEND_PERIOD_AND_NOTICE" for p in PEERS},
}


def window(days):
    return dict(count=len(days), first=days[0] if days else None, last=days[-1] if days else None,
                dates_hash=digest(days))


def basis(code, days):
    """旧段只需一年期税后定存，新段的首日收益需要前收。研究观察另列。"""
    if code == "002112":
        old = [d for d in days if d < CUTOVER]
        new = [d for d in days if d >= CUTOVER]
        levels = (old[-1:] if new else []) + new
        return (dict(term_deposit_after_tax=old, equity_index=levels, bond_index=levels),
                dict(cutover=CUTOVER, term_1y_after_tax=window(old), new_returns=window(new),
                     levels=window(levels), previous_close=old[-1] if old and new else None,
                     weights_pct={"000171.SH": 85, "CBA00203": 15},
                     research_only=["000300.SH", "000905.SH", "000171.SH", "CBA00203"],
                     research_dates=window(days)))
    weight = 5 if code == "008888" else 10
    return {}, dict(cash_basis="CNY_DEMAND_AFTER_TAX", cash_pct=weight, valuation_dates=window(days),
                    index="980017.SZ" if code == "008888" else "CNY_ADJUSTED_NDX")


DEBON_ACTIONS = {
    "annual_operation_fee": "CHECK_C_SHARE_DISCOUNT_AND_EFFECTIVE_DATES",
    "benchmark_terms_history": "CHECK_BENCHMARK_CUTOVER_AND_LINKAGE",
    "cash": "CHECK_DISCLOSED_CASH_AND_LIQUIDITY",
    "contract": "CHECK_C_SHARE_CONTRACT_AND_AMENDMENTS",
    "conversion": "CHECK_CONVERSION_TERMS_AND_CHANNEL",
    "dividend": "REVIEW_DIVIDEND_PERIOD_AND_NOTICE",
    "flows": "CHECK_REPORTED_SHARE_CHANGES",
    "governance": "CHECK_ISSUER_AND_GOVERNANCE_NOTICES",
    "holdings": "CHECK_DISCLOSED_PORTFOLIO_AND_GRANT",
    "issuer_exposure": "CHECK_SHARED_ISSUERS_AND_WEIGHT_BASE",
    "last_trade": "CHECK_LATEST_DEALING_NOTICE",
    "manager_duties": "CHECK_CONCURRENT_MANAGER_ASSIGNMENTS",
    "peer_group": "CHECK_FROZEN_PEERS_AND_DISCLOSURE_FREQUENCY",
    "purchase_fee": "CHECK_EFFECTIVE_C_SHARE_FEE_DOCUMENT",
    "redemption_365": "CHECK_ONE_YEAR_REDEMPTION_TERMS",
    "report": "CHECK_QUARTERLY_REPORT_AND_REVISIONS",
    "restricted_assets": "CHECK_RESTRICTED_ASSETS_AND_MATURITIES",
    "share_terms": "CHECK_SHARE_TERMS_AND_EFFECTIVE_DATE",
    "strategy": "CHECK_STRATEGY_AND_ACTUAL_ALLOCATION",
    "turnover": "CHECK_REPORTED_TURNOVER_AND_INTERVAL",
}


def maintenance_plan(code, contract, gaps, observations, missing, *, chip_review=False, debon_review=False):
    """精确日期保存在上级 missing_dates。相同原件不等于相同用途，单独核准每只基金。"""
    actions = {
        "nav": "CURRENT_NAV_SYNC", "dividend": "CURRENT_DIVIDEND_SYNC",
        "term_deposit_after_tax": "CHECK_DEPOSIT_TERMS_AND_GRANT",
        "bond_index": "BOND_MAPPING_AND_GRANT_REQUIRED", "equity_index": "VERIFY_LEVEL_AND_PRECISION",
        "official_benchmark": "CHECK_ISSUER_VERSION_AND_GRANT", "cash_rate": "CHECK_DEPOSIT_TERMS_AND_GRANT",
        "index_980017": "CHECK_INDEX_VERSION_AND_GRANT", "ndx": "OVERSEAS_MAPPING_REQUIRED",
        "cny_fixing": "OVERSEAS_MAPPING_REQUIRED",
    }
    if code == "008888":
        actions.update({"dividend:" + p: "REVIEW_DIVIDEND_PERIOD_AND_NOTICE" for p in PEERS})
        if chip_review:
            actions.update(CHIP_ACTIONS)
    tasks = {k: actions.get(k, "REVIEW_FROZEN_COHORT") for k in gaps}
    if code == "002112" and debon_review:
        actions.update(DEBON_ACTIONS)
        tasks.update({k: actions.get(k, "REVIEW_FROZEN_COHORT") for k in missing})
    if code == "008888" and chip_review:
        # 已查但未证明的区间与非逐日资料也要有人复核。信息清单和再次联网的清单分开。
        tasks.update({k: CHIP_ACTIONS[k] for k in missing if k in CHIP_ACTIONS})
    if "manager_history" in missing:
        tasks["manager_history"] = "CHECK_TENURE_AND_NOTICE"
    held = {k: dict(reason=v["reason"], **window(v["dates"]), version=digest(v["originals"]))
            for k, v in observations.items() if k in missing}
    return dict(contract=contract, actions=tasks, held=held)


def _level_review(scope, dates, budget, clock):
    from app.db.session import get_engine
    from app.services.fund_f03_sources import Unavailable
    from app.services.fund_ready_sources import ReadySources

    results = []
    # 只补合同新段的首个前收和缺失日，绝不因此重拉独立观察的三年全史。
    with get_engine().connect() as conn:
        sources = ReadySources(conn, budget=budget, clock=clock)
        for day in dates[:LEVEL_LIMIT]:
            budget()
            try:
                item = sources.rating_level(scope.fund_code, "000171.SH", day, cutoff=scope.cutoff, acquire=True)
                check = sources.precision(item, scope.cutoff, owner_hash=scope.owner_hash)
                results.append(dict(day=day, status=check["status"], receipt=digest(item)))
            except Unavailable as exc:
                results.append(dict(day=day, status=str(exc)))
                if str(exc) in {"DENIED", "NO_PERMISSION", "RATE_LIMITED", "NETWORK_ERROR"}:
                    break
    return results


def maintain(scope, *, options, directory, budget, clock):
    """由原批次入口调用。只交回资料核查记录，不改冻结输入、不替代发布读回。"""
    from app.services.fund_f03_rating import plan_rating
    from app.services.fund_stage4_rating_pages import collect

    budget()
    cutoff = datetime.fromisoformat(scope.keys()["cutoff"]).astimezone(ZONE)
    if stamp(clock()) < stamp(cutoff):
        raise ValueError("RATING_MAINTENANCE_FUTURE")
    code = scope.fund_code
    plan = plan_rating(code, cutoff.date(), **{k: v for k, v in options.items() if k != "dossier_ref"})
    gaps = plan["missing_dates"]
    jobs = plan["maintenance"]["actions"]
    checks = dict(plan["maintenance"]["checks"])
    work = plan["maintenance"].get("worklist", {})
    tasks = []
    # 经理资料按份额查，本期未发布评分或境外估值月末仍待核时，也可先核公告与任职日期。
    if "manager_history" in jobs and options.get("sessions"):
        tasks.append(("manager_history", "fund_manager", code))
    if options.get("month_end") and "valuation_calendar" not in plan["missing"]:
        if code == "002112" and gaps.get("equity_index"):
            checks["equity_index"] = _level_review(scope, gaps["equity_index"], budget, clock)
        if (code == "002112" and jobs.get("dividend") == DEBON_ACTIONS["dividend"]
                and gaps.get("dividend")):
            tasks.append(("dividend", "fund_div", code))
        if code == "008888":
            from app.services.fund_008888_history import reuse_empty

            for peer in PEERS:
                key = "dividend:" + peer
                status = checks.get(key, {}).get("status")
                if key in work and (work[key]["trigger"] == "AUTHORIZATION_OR_SOURCE_CHANGE"
                                    or status == "EX_DATE_CHECKED_NOTICE_AND_RIGHTS_REQUIRED"):
                    continue
                if gaps.get(key) and peer in options.get("peers", ()):
                    budget()
                    reused = reuse_empty(scope, cutoff, plan, key, clock=clock)
                    if reused:
                        checks[key] = reused
                    else:
                        tasks.append((key, "fund_div", peer))
    tasks = [t for t in tasks if work.get(t[0], {}).get("trigger") != "AUTHORIZATION_OR_SOURCE_CHANGE"]
    if tasks:
        local = PROJECT / ".local-runs"
        directory = Path(directory).resolve()
        root = (local if directory.is_relative_to(local) else directory) / "stage4-rating-receipts"
        if code == "008888" and directory.name == "batch" and directory.parent.parent.name == "008888-fresh":
            from app.services.fund_008888_sandbox_identity import bound

            bound(directory)
            root = directory / "stage4-rating-receipts"
        if code == "002112" and options.get("available", {}).get("_debon_review") == "RECEIPTS_V1":
            # 已按本月原始分页核过的不再查。损坏、无权或时间不符时保持原错误。
            tasks = [t for t in tasks if checks.get(t[0], {}).get("status") in (None, "NOT_COLLECTED")]
        if tasks:
            checks.update(collect(root, cutoff, plan, tasks, budget, clock))
    budget()
    return dict(fund_code=code, rating_month=plan["rating_month"], as_of=plan["as_of"],
                plan_hash=digest(plan), missing_dates={k: len(v) for k, v in gaps.items()},
                actions=jobs, held={k: v["reason"] for k, v in plan["maintenance"]["held"].items()},
                checks=checks, missing_count=len(plan["missing"]), frozen_changed=False,
                **({"worklist": work} if work else {}),
                rating_published=False, status="REVIEW_REQUIRED" if plan["missing"] else "INPUTS_PRESENT")
