"""008888 11 月评分按公式建立证据清单。保留原始披露缺口和原评分，不从参考指标签发分数。"""

from datetime import datetime
from decimal import Decimal, localcontext
from hashlib import sha256
from statistics import stdev

from app.services import fund_008888_history as history
from app.services import fund_008888_rating_series as events
from app.services import fund_rating_adjusted_return as returns
from app.services import fund_rating_price_metrics as prices
from app.services.direction_1d_protocol import ZONE, digest
from app.services.fund_exposure_common import now
from app.services.material_file_access import original_bytes

VERSION = "CHIP_FORMULA_INPUTS_V2"
REPLAY = datetime(2026, 12, 21, 0, 30, tzinfo=ZONE)
START = datetime(2026, 12, 21, 9, 35, tzinfo=ZONE)
TRACKING = "rating_execution"
SCORED = (TRACKING, "rating_return", "rating_risk", "rating_holdings", "rating_cost")


def require(ok):
    if not ok:
        raise ValueError("CHIP_FORMULA_EVIDENCE")


def _compare(nav, index, days):
    """比较同步的复权净值与价格指数。只给核对日差，不调用合同计分公式。"""
    require(len(days) >= 3 and days == sorted(set(days)))
    with localcontext() as ctx:
        ctx.prec = 42
        for table in (nav, index):
            require(all(d in table and isinstance(table[d], Decimal) and table[d].is_finite()
                        and table[d] > 0 for d in days))
        diffs = [(nav[b] / nav[a] - index[b] / index[a]) for a, b in zip(days[:-1], days[1:], strict=True)]
        return dict(start=days[0], end=days[-1], sessions=len(days), pairs=len(diffs),
                    daily_absolute_diff_pct=prices._percent(sum(map(abs, diffs)) / len(diffs)),
                    annualized_diff_volatility_pct=prices._percent(stdev(diffs) * Decimal(250).sqrt()),
                    differences=digest([[day, str(v)] for day, v in zip(days[1:], diffs, strict=True)]),
                    basis="ADJUSTED_NAV_VS_PRICE_ONLY", benchmark_verified=False, score=None)


def _match(session, scope, cutoff, checks, days):
    """只从当期获准的两份原始收件取值。任一身份、时间、授权、版本不符均放弃计算。"""
    main = checks["index_980017"]
    proof = checks["adjusted_return"]
    grant, binding = events._scope(session, cutoff)
    require(binding["owner_hash"] == scope.owner_hash and proof["scope"] == digest(scope.keys())
            and grant.fingerprint == proof["grant"] and cutoff == datetime.fromisoformat(scope.cutoff)
            and proof["calendar"] == digest(days) and proof["as_of"] == history.AS_OF
            and main["status"] == "CHECKED" and main["conflicts"] == 0)
    nav, receipt = history._read_back(grant, history.CODE, "fund_nav", cutoff)
    share = proof["receipts"][history.CODE]
    require(receipt["receipt"] == share["nav"])
    levels = returns._series(history.CODE, days, nav, cutoff)
    require(digest([[d, str(levels[d])] for d in days]) == share["curve"])
    index_grant = prices.peers._grant(session, cutoff)
    require(prices.peers._grant(session, now()) == index_grant)
    key = main["original"]
    require(len(key) == 64 and datetime.fromisoformat(main["checked_at"]) <= cutoff
            and now() < datetime.fromisoformat(main["expires_at"]))
    raw = original_bytes(prices.path_for(key), expected_hash=key)
    require(len(raw) == main["original_bytes"] and sha256(raw).hexdigest() == key)
    index = prices._levels(raw, prices.PRIMARY, days)
    recent = days[days.index(prices._month_ends(days)[-13]):]
    require(prices._window(levels, recent, 1) == proof["result"]["windows"]["one_year"])
    primary = checks["price_metrics"]["primary"]
    require(primary["status"] == "PRICE_VERIFIED" and primary["one_year"] == prices._window(index, recent, 1))
    comparison = _compare(levels, index, recent)
    return dict(**comparison, scope=proof["scope"], curve=share["curve"], index=key,
                original_version=digest([share, main, grant.fingerprint, index_grant["version"]]))


def attach(session, scope, cutoff, options, *, isolated=False):
    """保留旧轮输入。21 日凌晨的历史规则只在独立演练中显式对照。"""
    if not ((START <= cutoff or isolated and cutoff == REPLAY) and cutoff <= now() < history.NEXT_MONTH
            and scope.fund_code == history.CODE and options.get("month_end") == history.AS_OF):
        return
    days = [d for d in options["sessions"] if d >= history.START]
    if days != history._calendar() or tuple(options.get("peers", ())) != history.PEERS:
        return
    available = options["available"]
    checks = available.get("_rating_checks", {})
    if available.get("_disclosure") != "DISCLOSURE_V1" or not checks:
        return
    available["_chip_formula"] = VERSION
    if (any(k not in checks for k in ("adjusted_return", "index_980017", "price_metrics"))
            or not returns.applicable(checks["adjusted_return"], options["peers"], days, available)):
        return
    try:
        evidence = _match(session, scope, cutoff, checks, days)
    except (*returns.FAILURES, prices.Unavailable):
        # 比对失败不影响单独核过的排名，也不能据此减少跟踪项目的依赖。
        return
    available["_chip_price_comparison"] = evidence


def _tracking(plan, available, dates):
    m = plan["maintenance"]
    pair = available.get("_chip_price_comparison")
    if not pair or m.get("return_basis") != "REPLAY_ADJUSTED_NAV":
        return
    checks = m["checks"]
    proof = checks["adjusted_return"]
    index = checks["index_980017"]
    year = dates[dates.index(prices._month_ends(dates)[-13]):]
    # 近期原始缺日与授权缺日分别统计。未获许可的一天也不进入合同跟踪公式。
    approved = set(available.get("official_benchmark", ()))
    observed = set(available.get("_observations", {}).get("official_benchmark", {}).get("dates", ()))
    if (pair["basis"] != "ADJUSTED_NAV_VS_PRICE_ONLY" or pair["score"] is not None
            or pair["benchmark_verified"] is not False or pair["scope"] != proof["scope"]
            or pair["curve"] != proof["receipts"][history.CODE]["curve"] or pair["index"] != index.get("original")
            or pair["sessions"] != len(year) or pair["pairs"] != len(year) - 1 or pair["start"] != year[0]
            or pair["end"] != year[-1] or "index_980017" in plan["missing"]
            or not set(year) <= set(available.get("index_980017", ()))):
        return
    # 对存量缺口只留两条可核的路径，不接受用价格指数代替任一完整的组合日线。
    primary = ["official_benchmark"]
    alternative = ["contract", "cash_rate", "index_980017"]
    if ("official_benchmark" not in plan["missing"] or set(year) <= approved
            or not set(alternative).intersection(plan["missing"])):
        return
    plan["dependencies"][TRACKING] = ["nav", "adjusted_return", *primary]
    m["tracking_review"] = dict(
        comparison=pair, basis="CONTRACT_COMPOSITE_REQUIRED", preferred=primary, alternative=alternative,
        alternative_pending=[k for k in alternative if k in plan["missing"]],
        valuation_days=len(year), eligible=len(set(year) & approved), unseen=len(set(year) - approved - observed),
        observed_unapproved=len((set(year) & observed) - approved), published=False)


def adapt(plan, available, dates, peers):
    """把要计分的输入与单独披露的事项分列。原件清单只增核验，永不自动消项。"""
    if (plan["fund_code"] != history.CODE or plan["as_of"] != history.AS_OF
            or available.get("_chip_formula") != VERSION or tuple(peers) != history.PEERS
            or dates != history._calendar()):
        return
    from app.services import fund_008888_applicable_risk as risk
    from app.services import fund_008888_applicable_terms as terms

    m = plan["maintenance"]
    original = {k: list(v) for k, v in plan["dependencies"].items()}
    terms.adapt(plan, available, dates, peers)
    risk.adapt(plan, available, dates, peers)
    _tracking(plan, available, dates)
    pending = set(plan["missing"])
    fields = {k: sorted(set(v) & pending) for k, v in plan["dependencies"].items()}
    needed = set().union(*(fields[k] for k in SCORED))
    alternatives = set(m.get("tracking_review", {}).get("alternative_pending", ())) - needed
    disclosures = pending - needed - alternatives
    m["independent_checks"] = sorted(set(m.get("independent_checks", ())) | disclosures | alternatives)
    before = sum(len(set(original[k]) & pending) for k in SCORED)
    after = sum(len(fields[k]) for k in SCORED)
    m["formula_review"] = dict(version=VERSION, fields=fields, primary=sorted(needed),
                               alternative=sorted(alternatives), separate=sorted(disclosures),
                               before=before, after=after, raw_pending=len(pending),
                               published=False, disclosure_complete=not pending)


def brief(plan):
    m = plan["maintenance"]
    if "formula_review" not in m:
        return {}
    report = m["formula_review"]
    view = dict(raw=report["raw_pending"], primary=report["primary"], separate=report["separate"],
                alternative=report["alternative"], references=[report["before"], report["after"]])
    if tracking := m.get("tracking_review"):
        pair = tracking["comparison"]
        view.update(index_comparison=dict(pairs=pair["pairs"], daily_absolute_pct=pair["daily_absolute_diff_pct"],
                                         composite_verified=False, missing_original=tracking["unseen"],
                                         permitted=tracking["eligible"]))
    if risk := m.get("risk_review"):
        view["actual_drawdown_pct"] = risk["actual_drawdown_pct"]
    view["limits"] = "按公式拆分待核项，单列披露仍待核。与价格指数的差异不作合同跟踪分或风险排名。"
    return view
