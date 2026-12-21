"""F03 月评在分数产生前列原始依赖。只接受本次已核日历、冻结比较组和已核覆盖日。"""

import re
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal

from app.services.direction_1d_protocol import ZONE, digest
from app.services.fund_rating_chip_composite import CODE, NAMES, REVISION
from app.services.fund_rating_period import last_completed_month

CODES = frozenset({"002112", CODE, "017437"})
NAV = ("nav", "dividend")
TERMS = ("contract", "share_terms")
PORTFOLIO = ("report", "holdings")


def require(ok, reason):
    if not ok:
        raise ValueError("F03_RATING_" + reason)


def _date(value):
    if isinstance(value, datetime):
        raise ValueError("F03_RATING_DATE")
    return value if isinstance(value, date) else date.fromisoformat(value)


def _month(day):
    return day.year * 12 + day.month


def _dependencies(code, peers):
    benchmark = {
        "002112": ("term_deposit_after_tax", "equity_index", "bond_index", "benchmark_terms_history"),
        CODE: ("index_980017", "cash_rate", "official_benchmark"),
        "017437": ("ndx", "cny_fixing", "cash_rate", "cross_market_calendar"),
    }[code]
    comparison = ("peer_group", *(f"{key}:{peer}" for peer in peers for key in NAV))
    if code == CODE:
        return {
            "rating_execution": NAV + TERMS + benchmark,
            "rating_return": NAV + comparison + ("peer_eligibility",),
            "rating_risk": NAV + TERMS + benchmark + ("theme_group", "peer_benchmarks"),
            "rating_holdings": PORTFOLIO + ("target_159995", "theme_group", "peer_holdings"),
            "rating_cost": TERMS + ("purchase_fee", "redemption_365", "annual_operation_fee"),
            "rating_product_detail": PORTFOLIO + ("target_159995", "index_980017"),
        }
    base = NAV + TERMS + benchmark + comparison
    specific = ("conversion", "last_trade", "issuer_exposure") if code == "002112" else (
        "nasdaq_eligibility", "noncash_denominator", "cross_market_calendar")
    return {
        "rating_return": base, "rating_risk": base, "rating_stability": base,
        "rating_execution": TERMS + PORTFOLIO + specific,
        "rating_management": ("manager_history", "manager_duties", "strategy", "governance"),
        "rating_holdings": PORTFOLIO + ("restricted_assets", "peer_group"),
        "rating_liquidity": ("report", "cash", "turnover", "flows", "restricted_assets"),
        "rating_cost": TERMS + ("purchase_fee", "redemption_365", "annual_operation_fee"),
        "rating_product_detail": PORTFOLIO + specific + benchmark,
    }


def plan_rating(code, day, *, sessions=(), available=None, peers=(), month_end=None):
    """sessions 只传本基金核定的估值日。分红的日期表示原件已核覆盖，不能把未返回当作零分红。

    available 的日序列值为实际覆盖日集合，非序列项为已核实标记 True。跨市行情以核准映射后的
    本基金估值日为键，不擅自把中美交易日对齐。只给部分日历时仍列出已知日的缺口。
    """
    from app.services.fund_stage4_rating import basis, maintenance_plan

    require(code in CODES, "CODE")
    through = last_completed_month(_date(day))
    end = _date(month_end) if month_end else through
    require(_month(end) == _month(through), "MONTH")
    peers = tuple(peers)
    require(all(isinstance(peer, str) and re.fullmatch("[0-9]{6}", peer) for peer in peers)
            and len(set(peers)) == len(peers), "PEER_GROUP")
    peers = tuple(peer for peer in peers if peer != code)
    days = [_date(day) for day in sessions]
    require(days == sorted(set(days)), "CALENDAR")
    require(not month_end or not any(end < d <= through for d in days), "END_CONFLICT")
    days = [d for d in days if d <= end and _month(end) - _month(d) <= 36]
    month_ends = {_month(d): str(d) for d in days}
    # 三年序列只需最早月份的最后一个基准点。其他日按原估值历逐日补，不插值。
    dates = [str(d) for d in days if _month(end) - _month(d) < 36 or month_ends[_month(d)] == str(d)]
    dependencies = _dependencies(code, peers)
    periods, contract = basis(code, dates)
    indexed = set(NAV) | {"term_deposit_after_tax", "equity_index", "bond_index", "index_980017", "official_benchmark",
                          "ndx", "cny_fixing", "cash_rate"}
    required = sorted(set().union(*dependencies.values()))
    available = available or {}
    observations = available.get("_observations", {})
    require(isinstance(observations, dict) and set(observations) <= set(required), "OBSERVATION_SCOPE")
    missing, missing_dates = [], {}
    if not month_end:
        missing.append("official_month_end")
    if not days or days[-1] != end:
        missing.append("valuation_calendar")
    if len(month_ends) != 37:
        missing.append("history_window")
    for key in required:
        if key.partition(":")[0] in indexed:
            raw = available.get(key, ())
            require(not isinstance(raw, (str, bool, bytes)), "COVERAGE_DATES")
            covered = {str(_date(d)) for d in raw}
            # 历史可见原件仍可能缺当时的使用许可。只补从未见过的日期，验权前始终保留缺项。
            target = periods.get(key, dates)
            held = {str(_date(d)) for d in observations.get(key, {}).get("dates", ())} - covered
            gaps = [d for d in target if d not in covered and d not in held]
            if gaps or not dates or held.intersection(target):
                missing.append(key)
            if gaps:
                missing_dates[key] = gaps
        elif key == "peer_group":
            # 017437 可按本期已核方案走合同基准，无须强借其他国家或策略的比较组。
            if not peers and not (code == "017437" and available.get("comparison_basis") == "CONTRACT"):
                missing.append(key)
        elif available.get(key) is not True:
            missing.append(key)
    maintenance = maintenance_plan(code, contract, missing_dates, observations, missing,
                                   chip_review=available.get("_chip_review") == "RATING_REVIEW_V1",
                                   debon_review=available.get("_debon_review") == "RECEIPTS_V1")
    maintenance["checks"] = available.get("_rating_checks", {})
    plan = dict(fund_code=code, rating_month=through.strftime("%Y-%m"), as_of=str(end), maintenance=maintenance,
                dependencies={field: list(keys) for field, keys in dependencies.items()},
                month_ends=list(month_ends.values()), missing=missing, missing_dates=missing_dates,
                ready=not missing, readback_required=True)
    if available.get("_disclosure") == "DISCLOSURE_V1":
        from app.services.fund_rating_disclosure import SINCE, adapt

        if _date(day) >= SINCE.date():
            adapt(plan, available, dates, peers)
            if code == CODE and available.get("_chip_formula"):
                from app.services import fund_008888_applicable

                fund_008888_applicable.adapt(plan, available, dates, peers)
    return plan


def rating_input(state, code, *, root=None):
    """评分补件只按本轮冻结的引用打开原件。空引用仍输出原始依赖，不借用已发布评分。"""
    from app.services.fund_daily_rating_sources import raw_input
    from app.services.fund_rating_reviewed_snapshot import archive_root

    require(code in state["scope"] and state.get("owner_user_id"), "OWNER_SCOPE")
    frozen = datetime.fromisoformat(state["checked_at"])
    require(frozen.tzinfo is not None, "ZONE")
    day = frozen.astimezone(ZONE).date()
    options = (state.get("f03_rating") or {}).get(code) or {}
    require(isinstance(options, dict) and set(options) <= {
        "sessions", "peers", "available", "month_end", "dossier_ref"}, "RAW_OPTIONS")
    plan = plan_rating(code, day, **{k: v for k, v in options.items() if k != "dossier_ref"})
    result = dict(plan=plan, plan_hash=digest(plan), record=None, required_date=str(last_completed_month(day)))
    if ref := options.get("dossier_ref"):
        record = raw_input(code, day, dossier_ref=ref, root=root or archive_root(), frozen_at=frozen)
        require(not options.get("month_end") or record["as_of"] == plan["as_of"], "CALENDAR_MISMATCH")
        result["record"] = record
    return result


def rating_gaps(prepared, field, day):
    """只在本条补件上交回相关缺口，避免把全比较组的多年月线逐项抄进日报。"""
    from app.services.fund_rating_disclosure import pending_details

    plan = prepared["plan"]
    keys = plan["dependencies"].get(field, [])
    common = {"official_month_end"}
    if "nav" in keys:
        common.update(("valuation_calendar", "history_window"))
    missing = [key for key in plan["missing"] if key in keys or key in common]
    dates = {key: dict(count=len(values), first=values[0], last=values[-1])
             for key, values in plan["missing_dates"].items() if key in keys}
    return dict(rating_month=plan["rating_month"], required_date=day, dependencies=keys[:32],
                missing=missing[:32], missing_dates=dict(list(dates.items())[:32]),
                missing_count=len(missing), plan_hash=prepared.get("plan_hash") or digest(plan),
                **pending_details(plan, field, missing))


def chip_document(as_of, documents):
    """从同一口径的原始观测选最近实测；不把旧分数、沿用或默认值当作新实测续期。"""
    end, selected = _date(as_of), {}
    for doc in documents:
        require(doc["code"] == CODE and doc["revision"] == REVISION, "CHIP_REVISION")
        observed = _date(doc["as_of"])
        require(observed <= end and set(doc["observations"]) <= NAMES.keys(), "CHIP_SCOPE")
        for name, item in doc["observations"].items():
            if not item:
                continue
            period = _date(item["as_of"])
            age = _month(end) - _month(period)
            require(period <= observed and (age or period == end), "OBSERVATION_DATE")
            if age > 3:
                continue
            require(item.get("sources") and item.get("values"), "OBSERVATION_SOURCE")
            previous = selected.get(name)
            if previous and previous["as_of"] == item["as_of"]:
                require(digest(previous) == digest(item), "OBSERVATION_CONFLICT")
            if previous is None or _date(previous["as_of"]) < period:
                selected[name] = item
    return dict(code=CODE, revision=REVISION, as_of=str(end), observations=selected)


def history_eligibility(period, *, day, official_end=None, nav_date=None, published_on=None):
    """预计日和未公布净值只留待复核，不能进入到期命中率或冒充正式估值日。"""
    today = _date(day)
    if (period.get("estimated_target") or period.get("estimated_end_date")
            or period.get("record_kind") == "ESTIMATED_OUTLOOK" or period.get("status") == "ESTIMATED_SAVED"):
        return "ESTIMATED_ONLY"
    if period.get("status") != "RESOLVED" or not official_end or not period.get("end_date"):
        return "WAITING_CALENDAR"
    end = _date(period["end_date"])
    if end != _date(official_end):
        return "WAITING_CALENDAR"
    if end > today:
        return "NOT_DUE"
    if not nav_date or _date(nav_date) != end or not published_on or not end <= _date(published_on) <= today:
        return "WAITING_NAV"
    return "DUE_FOR_REVIEW"


def _compute(code, bundle, *, root=None):
    """只复用已核的原算法，不接受预先算好的总分。返回独立的参考计算和读回比对依据。"""
    from app.services.fund_daily_quality import rating_breakdown
    from app.services.fund_rating_reviewed_snapshot import calculate, public_evidence

    require(code in CODES and bundle["fund_code"] == code and bundle["share_class"] == "C", "SCOPE")
    doc = bundle["reviewed_document"]
    require((doc.get("revision") == REVISION) == (code == CODE), "METHOD")
    if code == CODE:
        chip_document(bundle["as_of_date"], [doc])
    else:
        weights = [Decimal(str(v)) for v in doc["outer_weights_percent"].values()]
        require(all(v.is_finite() and 0 < v <= 100 for v in weights) and sum(weights) == 100, "WEIGHTS")
    calculated = calculate(bundle, root=root)
    evidence = public_evidence(bundle, calculated)
    public = dict(evidence, fundCode=code, asOfDate=bundle["as_of_date"], status=calculated["status"])
    coverage = rating_breakdown(code, public)
    require(sum(Decimal(coverage[k]) for k in coverage if k.endswith("_pct")) == 100, "COVERAGE")
    return dict(fund_code=code, as_of=bundle["as_of_date"], input_hash=digest(bundle),
                coverage=coverage, public=public, calculation=calculated, state="CALCULATED", read_back=False)


def calculate_rating(code, day, bundle, *, frozen_at, root=None):
    """核对原件和时效后才计算，不能用更晚的月评替代旧轮。"""
    from app.services.fund_rating_pipeline import _period_covered
    from app.services.fund_rating_reviewed_snapshot import validate_sources

    requested = last_completed_month(_date(day))
    observed = _date(bundle["as_of_date"])
    require(frozen_at.tzinfo is not None and observed <= requested
            and _month(observed) == _month(requested) and _period_covered(bundle, observed, requested), "MONTH")
    require(frozen_at.astimezone(ZONE).date() >= _date(day), "FREEZE_TIME")
    expiry = min(datetime.fromisoformat(bundle["verified_at"]) + timedelta(days=31),
                 datetime.combine(_date(bundle["holding_date"]), time.min, UTC) + timedelta(days=210))
    require(frozen_at < expiry, "EXPIRED")
    validate_sources(bundle, frozen_at, root=root)
    return dict(_compute(code, bundle, root=root), checked_at=frozen_at.isoformat())


def check_readback(computation, record):
    """读回必须绑定同一个已发布批次的输入和结果；参考计算本身不能冒充已发布。"""
    from app.services.fund_rating_reviewed_snapshot import KEYS

    if not record:
        return {**computation, "state": "WAITING_READBACK"}
    require(record.get("batch_id") and record["status"] == "PUBLISHED"
            and digest(record["bundle"]) == computation["input_hash"], "BINDING")
    require(datetime.fromisoformat(record["valid_until"]) > datetime.fromisoformat(computation["checked_at"]),
            "EXPIRED")
    calculation = computation["calculation"]
    require(record["dimension_values"] == {KEYS[k]: row["candidate"] for k, row in calculation["dimensions"].items()}
            and record["raw_score"] == calculation["partial_score"], "READBACK_VALUES")
    expected, actual = computation["public"], record["rating"]
    for name in ("fundCode", "asOfDate", "status", "score", "partialScore", "scoreRange",
                 "scoreCoverage", "dimensions"):
        require(actual.get(name) == expected.get(name), "READBACK_" + name)
    return {**computation, "batch_id": str(record["batch_id"]), "state": "PUBLISHED_READBACK", "read_back": True}


def prepare_rating(code, day, *, collect, build_bundle, readback, frozen_at, root=None, **plan_options):
    """先按缺口一次收集，再交原件构造器。无当期评分时不阻断原始资料收集。"""
    plan = plan_rating(code, day, **plan_options)
    inputs = collect(plan) if plan["missing"] else {}
    bundle = build_bundle(plan, inputs)
    if bundle is None:
        return dict(plan=plan, state="WAITING_INPUT", read_back=False)
    result = calculate_rating(code, day, bundle, frozen_at=frozen_at, root=root)
    if plan_options.get("month_end"):
        require(result["as_of"] == plan["as_of"], "CALENDAR_MISMATCH")
    return dict(check_readback(result, readback(code, result["as_of"])), plan=plan)


def _example(code):
    """只作内存回放的观测，不具备正式原件、账号或发布资格。"""
    from app.services.fund_rating_reviewed_snapshot import KEYS

    end = "2026-11-30"
    if code == CODE:
        observations = {
            "fee": dict(as_of=end, sources=["test-fee"], values=dict(
                purchase=0, redemption=0, operation="0.9", disclosure_date="2026-09-01")),
            "execution": dict(as_of="2026-08-31", sources=["test-contract"], values=dict(
                daily_changes=[["2026-08-28", "0.001"], ["2026-08-31", "-0.001"]])),
            "risk": dict(as_of="2026-07-31", sources=["expired"], values={}),
        }
        doc = chip_document(end, [dict(code=CODE, revision=REVISION, as_of=end, observations=observations)])
    else:
        dimensions = dict.fromkeys(KEYS)
        dimensions.update(management="65", fee="54.5", holdings=dict(lower="35", upper="70"))
        doc = dict(code=code, as_of=end, dimensions=dimensions,
                   outer_weights_percent=dict(zip(KEYS, (15, 20, 10, 10, 15, 10, 10, 10), strict=True)))
    return dict(fund_code=code, share_class="C", as_of_date=end, reviewed_document=doc,
                public_name="测试份额", report_title="测试报告", report_url="fixture", report_published_on="2026-10-28",
                holding_date="2026-09-30", data_dates={"fees": end})


def self_check():
    """T15 无数据库、文件和网络的对照，所有数字均来自隔离样例。"""
    day = "2026-12-16"
    samples = {}
    for code in sorted(CODES):
        result = _compute(code, _example(code))
        coverage = result["coverage"]
        expected = (10, 25, 65, 0, 0) if code == CODE else (25, 0, 0, 10, 65)
        require(tuple(int(coverage[k + "_pct"]) for k in
                      ("measured", "carried", "default", "interval", "missing")) == expected, "SELF_CHECK")
        require(check_readback(result, None)["state"] == "WAITING_READBACK", "SELF_READBACK")
        samples[code] = dict(coverage=coverage, score=result["public"].get("score"),
                             partial_score=result["public"].get("partialScore"))
    dates = ["2026-11-27", "2026-11-30"]
    plan = plan_rating("002112", day, sessions=dates, month_end=dates[-1], peers=["001728"],
                       available={"nav": dates, "dividend": dates[1:], "nav:001728": dates[:1]})
    require(plan["missing_dates"]["dividend"] == dates[:1] and plan["missing_dates"]["nav:001728"] == dates[1:],
            "SELF_PLAN")
    outlook = history_eligibility(dict(estimated_end_date="2027-01-01"), day=day)
    require(outlook == "ESTIMATED_ONLY", "SELF_ESTIMATE")
    return dict(fixture_only=True, production_accepted=0, samples=samples, cross_year=outlook,
                missing_dividend=plan["missing_dates"]["dividend"],
                missing_peer_nav=plan["missing_dates"]["nav:001728"])
