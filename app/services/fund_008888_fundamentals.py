"""008888 的本机估值和经营核对。来源独立，缺一项不盖掉另一项。"""

from datetime import datetime
from decimal import Decimal

from sqlalchemy.exc import SQLAlchemyError

from app.services import fund_008888_rolling as rolling
from app.services import fund_008888_rolling_source as source
from app.services import fund_008888_valuation_watch as valuation
from app.services.direction_1d_protocol import digest
from app.services.fund_exposure_common import now, read, save
from app.services.fund_ready_sources_receipts import Proofs, check
from app.services.prediction_trial_v2 import save_once
from app.services.simulation_recovery import _lock, _write, check_storage

HOME = source.HOME / "fundamentals"
CODE = "008888"
INVALID = (*rolling.INVALID, AttributeError, SQLAlchemyError, RuntimeError)


def _unavailable(label):
    return dict(brief={}, details={}, sources={}, gaps=[label + "的原件、版本或时间待核。"])


def _reconcile(ctx, value, operations):
    """对相同公司进行双向检验，不用独立解析出的异口径财务数值计算估值。"""
    stocks = operations["details"].get("stocks", {})
    prices = value["details"].get("stocks", [])
    check(len({r["code"] for r in prices}) == len(prices) and set(stocks) <= ctx["weights"].keys())
    for code, stock in stocks.items():
        check(Decimal(stock["weight_pct"]) == Decimal(ctx["weights"][code]))
    for price in prices:
        code = price["code"]
        check(Decimal(price["weight_pct"]) == Decimal(ctx["weights"][code]))
        if code not in stocks:
            continue
        stock = stocks[code]
        flows = stock["ytd"]["flows"]
        check(stock["name"] == price["name"] and stock["ytd"]["end"] == value["brief"]["holdings_at"]
              and Decimal(flows["netProfit"]["current_cny"]) == Decimal(price["ytd_cny"])
              and Decimal(flows["netProfit"]["previous_cny"]) == Decimal(price["prior_ytd_cny"])
              and Decimal(flows["operatingCashflow"]["current_cny"]) == Decimal(price["cash_cny"]), "CONFLICT")


def calculate(ctx, window, at, *, extra=None, fresh_batch=None):
    from app.services import fund_008888_notice_watch as notices
    from app.services import fund_008888_operations_watch as operations

    check(ctx["fund_code"] == CODE and ctx["purpose"] == "ROLLING_RESEARCH_ONLY" and at.tzinfo is not None)
    check(window["scope"] == digest(ctx) and window["days"] == ctx["days"] and not window["formal"])
    if window.get("available_at"):
        check(datetime.fromisoformat(window["available_at"]) <= at, "LATE")
    try:
        signals = notices.scan(ctx, at, **({"fresh_batch": fresh_batch} if fresh_batch else {}))
        check(signals["evidence_eligible"] is False and all(
            c["code"] in ctx["weights"] for c in signals["candidates"]))
    except INVALID:
        signals = dict(status="UNAVAILABLE", candidates=[], latest_checked_at=None,
                       evidence_eligible=False, gaps=["本机公告目录版本待核。"])
    unreadable = False
    if not fresh_batch:
        from app.services.fund_008888_document_watch import alerts_for

        try:
            alerts = alerts_for(ctx, at)
        except INVALID:
            unreadable, alerts = True, []
            signals.update(status="UNAVAILABLE", gaps=[*signals.get("gaps", []), "后台公告摘要版本待核。"])
        if alerts:
            seen = {(c["code"], c["id"], c["category"]) for c in signals["candidates"]}
            signals["candidates"].extend(c for c in alerts if (c["code"], c["id"], c["category"]) not in seen)
            signals["status"] = "REVIEW_REQUIRED"
    reports = {c["code"] for c in signals["candidates"] if c["category"] == "REPORT_REVISION"}
    orders = {c["code"] for c in signals["candidates"] if c["category"] == "ORDER_REVISION"}
    if unreadable:
        reports.update(ctx["weights"])
        orders.update(ctx["weights"])
    try:
        opts = {} if extra is None else {"extra": extra}
        if fresh_batch:
            opts["fresh_batch"] = fresh_batch
        facts = operations.analyze(ctx, at, pending_reports=reports, pending_orders=orders, **opts)
    except INVALID:
        facts = _unavailable("经营")
    reports.update(facts["brief"].get("revised_reports", []))
    try:
        value = valuation.analyze(ctx, window, at, pending_reports=reports)
    except INVALID:
        value = _unavailable("估值")
    try:
        _reconcile(ctx, value, facts)
    except INVALID:
        # 两个来源的数字冲突时，不能根据哪一份更完整决定取舍。
        value, facts = _unavailable("估值与报表交叉核对"), _unavailable("经营与报表交叉核对")
    stocks = facts["details"].get("stocks", {})
    covered = len(value["details"].get("stocks", []))
    quarters = sum(1 for item in stocks.values() if item.get("quarter"))
    info = dict(fund_code=CODE, owner_hash=ctx["owner_hash"], roster=digest(ctx["roster"]), scope=digest(ctx),
                through=ctx["days"][-1], period=ctx["roster"]["as_of"], price_count=covered,
                statements=len(stocks), quarters=quarters, valuation=digest(value), operations=digest(facts),
                status="CALCULATED" if covered == len(stocks) == quarters == 10 else "REVIEW",
                formal=False, window=digest(window), notice_status=signals["status"],
                notice_count=len({(r["code"], r["id"]) for r in signals["candidates"]}),
                notices=digest(signals))
    # 线索另存索引，不混进已核财报版本或给模型的原文依据。
    info["notice_index"] = signals
    return info, value, facts


def _before(ctx, home, at):
    """只与上一个交易日的同账户、同持仓版本比。缺日不跳到更早的收盘。"""
    day = ctx["days"][-2]
    path = home / "days" / (day + ".json")
    if not path.is_file():
        return None
    record = read(path)
    if (record["through"] != day or record["owner_hash"] != ctx["owner_hash"] or record.get("formal") is not False
            or record["roster"] != digest(ctx["roster"]) or record["status"] != "CALCULATED"
            or datetime.fromisoformat(record["checked_at"]) > at):
        return None
    prior = {}
    for key in ("valuation", "operations"):
        part = read(Proofs(home).path(key, record[key]))
        check(digest(part) == record[key], "VERSION_CHANGED")
        prior[key] = part
    return prior


def changes(ctx, home, at, value, facts):
    try:
        old = _before(ctx, home, at)
    except INVALID:
        return dict(status="PRIOR_REVIEW")
    if not old:
        return dict(status="NO_COMPARABLE_PRIOR")
    closing, prior = value["brief"].get("scenario", {}), old["valuation"]["brief"].get("scenario", {})
    result = dict(status="COMPARED", date=ctx["days"][-2])
    if (closing.get("count") == prior.get("count") == 10 and prior["coverage_pct"] == closing["coverage_pct"]
            and closing.get("pe_ttm") and prior.get("pe_ttm")):
        result["previous_pe_ttm"] = prior["pe_ttm"]
    base = old["operations"]["details"].get("stocks", {})
    new = facts["details"].get("stocks", {})
    result["changed_statements"] = sorted(code for code in new.keys() & base.keys()
                                          if any(new[code].get(k) != base[code].get(k)
                                                 for k in ("ytd", "quarter", "balance")))
    result["incomparable"] = sorted(set(base) ^ set(new))
    def stages(data):
        return {row["id"]: digest(row) for row in data["brief"].get("events", [])}

    earlier, current = stages(old["operations"]), stages(facts)
    result.update(new_announcements=sorted(current.keys() - earlier.keys()),
                  no_longer_verified=sorted(earlier.keys() - current.keys()),
                  changed_announcements=sorted(k for k in current.keys() & earlier.keys() if current[k] != earlier[k]))
    return result


def _put(path, data):
    if path.is_file() and read(path) == data:
        return
    save(path, data, replace=True, share_materials=False)
    check(read(path) == data, "VERSION_CHANGED")


def maintain(ctx, window, *, home=HOME, clock=now):
    """沿用收盘巡检，按内容摘要存一次。行情与报表分开，次日不复制没有变化的财务明细。"""
    from app.services.fund_008888_fundamentals_view import markdown

    check_storage()
    with _lock(home):
        at = clock()
        info, value, facts = calculate(ctx, window, at)
        info["changes"] = changes(ctx, home, at, value, facts)
        notice_index = info.pop("notice_index")
        check_storage()
        check(source.context(clock()) == ctx, "VERSION_CHANGED")
        for kind, part in (("valuation", value), ("operations", facts), ("notices", notice_index)):
            save_once(Proofs(home).path(kind, info[kind]), part)
        path = home / "days" / (info["through"] + ".json")
        before = read(path) if path.is_file() else {}
        if before and {k: v for k, v in before.items() if k != "checked_at"} == info:
            info = before
        else:
            info["checked_at"] = clock().isoformat()
            save_once(Proofs(home).path("versions", digest(info)), info)
            _put(path, info)
        _put(home / "state.json", info)
        output = home / "summary.md"
        text = markdown(info, value, facts)
        if not output.is_file() or output.read_text(encoding="utf-8") != text:
            _write(output, text)
            check(output.read_text(encoding="utf-8") == text, "VERSION_CHANGED")
        return {k: info[k] for k in ("status", "through", "statements", "quarters", "price_count", "formal")}


def daily_view(directory, cutoff, end, *, home=HOME, expand=False):
    """本轮仅按截点复核原件。今天的巡检摘要不能倒灌到今天凌晨。"""
    from app.services.fund_008888_daily_scope import FIRST, trading_day
    from app.services.fund_008888_fundamentals_view import compact
    from app.services.fund_008888_sequences import _holdings
    from app.services.fund_f03_preparation import scope_of

    check(FIRST <= cutoff <= end, "LATE")
    state = read(directory / "run.json")
    scope = scope_of(state)
    ctx = source.context(cutoff)
    check(scope.fund_code == CODE and scope.owner_hash == ctx["owner_hash"]
          and datetime.fromisoformat(scope.cutoff) == cutoff
          and trading_day(state["window"], cutoff) == ctx["days"][-1])
    book = _holdings(directory, cutoff, end)
    check(book["reports"] == ctx["roster"]["reports"]
          and {r["code"]: r["combined_pct"] for r in book["top10"]} == ctx["weights"])
    window = rolling.review(ctx, cutoff, home=home.parent)
    if window["status"] == "CAPTURED":
        window = rolling._confirmed(Proofs(home.parent).path("windows", digest(ctx)), window)
    extra = {}
    options = {"extra": extra} if expand else {}
    if state.get("sandbox_008888") == "FRESH_V1":
        from app.services.fund_008888_sandbox_identity import bound

        bound(directory, state)
        options["fresh_batch"] = directory
    info, value, facts = calculate(ctx, window, cutoff, **options)
    result = dict(brief=compact(info, value, facts), formal=False, sources={"evidence": digest(info)})
    if expand:
        from app.services.fund_008888_supplement_operations import evaluate

        result["operating_checks"] = evaluate(facts, extra, result["brief"])
    return result
