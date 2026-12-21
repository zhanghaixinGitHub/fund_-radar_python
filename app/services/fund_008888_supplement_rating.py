"""008888 同批原件的增量核查。仅输出复核事实和缺口，不签发评分、排名或合同基准证明。"""

from datetime import datetime, timedelta
from decimal import Decimal, localcontext
from pathlib import Path

from app.services import fund_008888_applicable as applicable
from app.services import fund_008888_exposure as exposure
from app.services import fund_008888_history as history
from app.services import fund_008888_rating_series as events
from app.services import fund_rating_adjusted_return as returns
from app.services import fund_rating_price_metrics as metrics
from app.services.direction_1d_protocol import ZONE, calendar, digest
from app.services.fund_008888_daily_scope import CODE, trading_day
from app.services.fund_exposure_common import now, read
from app.services.fund_f03_nav import _snapshot
from app.services.fund_f03_preparation import scope_of
from app.services.fund_ready_account import _session
from app.services.fund_ready_account_rating import _visible

VERSION = "CHIP_RISK_PROGRESS_V1"
FAILURES = (*returns.FAILURES, metrics.Unavailable)


def _require(ok):
    if not ok:
        raise ValueError("CHIP_RISK_ORIGINALS")


def _curve(scope, grant, cutoff, code, days, proof=None):
    """只用已封存的原始响应。旧库不得因当前取得授权而自动变成可用资料。"""
    table, receipt = history._read_back(grant, code, "fund_nav", cutoff)
    received = datetime.fromisoformat(receipt["received_at"])
    _require(grant.verified <= received <= cutoff <= now() < received + timedelta(days=grant.retention))
    levels = returns._series(code, days, table, cutoff)
    if proof is not None:
        ref = proof["receipts"][code]
        _require(proof["scope"] == digest(scope.keys()) and proof["grant"] == grant.fingerprint
                 and proof["calendar"] == digest(days) and ref["nav"] == receipt["receipt"]
                 and ref["curve"] == digest([[d, str(levels[d])] for d in days]))
    return levels, receipt["receipt"]


def _extend(levels, snapshot, grant, cutoff, days):
    """交叉核验重合日。后续只接纳授权后入库且截点前已公布的同一份额复权净值。"""
    _require(snapshot.symbol == history.SYMBOLS[CODE] and snapshot.grants.get(history.TS) == grant)
    rows, sources, overlap = {}, [], 0
    current = now()
    for row, source in snapshot.navs:
        d = str(row.nav_date)
        if source != history.TS or d not in days or not _visible(row, cutoff):
            continue
        if (not grant.verified <= row.created_at <= cutoff
                or current >= row.created_at + timedelta(days=grant.retention)):
            continue
        value = row.adjusted_nav
        _require(d not in rows and isinstance(value, Decimal) and value.is_finite() and value > 0
                 and value == row.unit_nav == row.accumulated_nav and row.accumulated_dividend in (None, Decimal(0))
                 and row.content_hash)
        if d in levels:
            _require(value == levels[d])
            overlap += 1
        rows[d] = value
        sources.append([d, row.content_hash, str(value), str(row.created_at), str(row.updated_at)])
    # 没有可比重叠日时不能把两套曲线直接串起来。
    _require(not (rows.keys() - levels.keys()) or overlap)
    _require(not any(e.ex_date and days[0] <= str(e.ex_date) <= days[-1] and e.updated_at <= cutoff
                     for e in snapshot.dividends))
    return levels | rows, sorted(sources), overlap


def _drawdown(nav, days, years):
    """按交易日历逐日核对，缺任一日就只给出缺日，不跨缺口算收益。"""
    missing = [d for d in days if d not in nav]
    if missing:
        return dict(start=days[0], end=days[-1], sessions=len(days), missing=len(missing),
                    first_missing=missing[0], last_missing=missing[-1])
    window = metrics._window(nav, days, years)
    result = {k: window[k] for k in ("start", "end", "sessions", "peak_date", "trough_date", "max_drawdown_pct")}
    with localcontext() as ctx:
        ctx.prec = 42
        peak = max(days, key=nav.__getitem__)
        result.update(high_date=peak, current_drawdown_pct=metrics._percent(1 - nav[days[-1]] / nav[peak]))
    return result


def _current(session, scope, cutoff, end):
    grant, binding = events._scope(session, cutoff)
    _require(scope.owner_hash == binding["owner_hash"])
    # 月评回执的 11 月底和本次的最近收盘分别算。以周年日或之前最近交易日为比较起点。
    dates = [d for d in calendar()[0] if history.START <= str(d) <= end]
    _require(dates and str(dates[-1]) == end and dates == sorted(set(dates)))
    days = list(map(str, dates))
    _require([d for d in days if d <= history.AS_OF] == history._calendar())
    raw_days = [d for d in days if d <= str(history.OBSERVATION.date())]
    base, receipt = _curve(scope, grant, cutoff, CODE, raw_days)
    snapshot = _snapshot(session, CODE, history.OBSERVATION.date() - timedelta(days=7), dates[-1])
    levels, sources, overlap = _extend(base, snapshot, grant, cutoff, days)
    results = {}
    for name, years in (("one_year", 1), ("three_year", 3)):
        anniversary = dates[-1].replace(year=dates[-1].year - years)
        first = max(i for i, d in enumerate(dates) if d <= anniversary)
        results[name] = _drawdown(levels, days[first:], years)
    return dict(protocol=VERSION, through=end, basis="TUSHARE_ADJUSTED_NAV", overlap=overlap,
                source_version=digest([scope.keys(), grant.fingerprint, receipt, sources, days]),
                **results, benchmark_verified=False, score_eligible=False,
                missing=["contract_composite", "relative_drawdown", "down_day_deviation"])


def analysis_risk(directory, state, *, guard=None):
    """只读本轮和当前许可，不读旧结论。资料缺失或冲突时原有待核项继续有效。"""
    if guard:
        guard()
    try:
        scope = scope_of(state)
        cutoff = datetime.fromisoformat(scope.cutoff).astimezone(ZONE)
        bound = scope_of(read(Path(directory) / "run.json"))
        if not (scope.fund_code == CODE and bound.keys() == scope.keys()
                and applicable.REPLAY <= cutoff <= now() < history.NEXT_MONTH):
            return {}
        end = trading_day(state["window"], cutoff)
        with _session() as session:
            result = _current(session, scope, cutoff, end)
    except FAILURES:
        return {}
    if guard:
        guard()
    return result


def _coverage(days, available):
    """仅取原件是否覆盖及许可状态，不读取未经授权的组合基准数值。"""
    dates = set(days)
    approved = dates.intersection(available.get("official_benchmark", ()))
    seen = dates.intersection(available.get("_observations", {}).get("official_benchmark", {}).get("dates", ()))
    missing = [d for d in days if d not in approved and d not in seen]
    aligned = sum(a in approved and b in approved for a, b in zip(days[:-1], days[1:], strict=True))
    return dict(start=days[0], end=days[-1], sessions=len(days), permitted=len(approved),
                observed_unapproved=len(seen - approved), missing_original=len(missing),
                first_missing=missing[0] if missing else None, last_missing=missing[-1] if missing else None,
                required_pairs=len(days) - 1, permitted_pairs=aligned)


def _downside(nav, peer, days):
    """只比较同指数份额，不将其标为基准下跌日，不按这些差额计分。"""
    with localcontext() as ctx:
        ctx.prec = 42
        _require(len(days) >= 3 and days == sorted(set(days)) and all(
            t[d].is_finite() and t[d] > 0 for d in days for t in (nav, peer)))
        spread = [(nav[b] / nav[a] - peer[b] / peer[a]) for a, b in zip(days[:-1], days[1:], strict=True)
                  if peer[b] < peer[a]]
        return dict(peer_down_days=len(spread), fund_underperformed=sum(v < 0 for v in spread),
                    mean_spread_pp=metrics._percent(sum(spread) / len(spread)) if spread else None)


def _peer_windows(scope, proof, days):
    cutoff = datetime.fromisoformat(scope.cutoff)
    with _session() as session:
        grant, binding = events._scope(session, cutoff)
        _require(binding["owner_hash"] == scope.owner_hash)
        curves = {code: _curve(scope, grant, cutoff, code, days, proof)[0] for code in returns.GROUP}
    _require(returns._calculate(curves, days) == proof["result"])
    return {code: dict(**_drawdown(curves[code], days, 3), **_downside(curves[CODE], curves[code], days))
            for code in history.PEERS}


def _documents(checks, keys):
    """将原件存在、按项许可、仍缺的材料分开。没许可时不把费率或权重送入评分。"""
    docs = {}
    for key in keys:
        row = checks.get(key, {})
        local = row.get("local_verification", {})
        docs[key] = dict(status=row.get("status", "REVIEW_REQUIRED"), checked=local.get("status"),
                         original_version=local.get("version"), reason=local.get("remaining") or row.get("reason"))
    return docs


def enrich(scope, plan, options, proof, fields):
    """按当期公式逐项给出进展。不得改变缺口、签收状态及历史协议。"""
    available = options.get("available", {})
    maintenance = plan["maintenance"]
    if (scope.fund_code != CODE or plan["as_of"] != history.AS_OF or "formula_review" not in maintenance
            or available.get("_chip_formula") != applicable.VERSION):
        return
    checks = maintenance["checks"]
    days = history._calendar()
    year = days[days.index(metrics._month_ends(days)[-13]):]
    for key in ("rating_execution", "rating_risk", "rating_holdings", "rating_cost", "rating_product_detail"):
        if key not in fields or not fields[key].get("missing"):
            continue
        pending = fields[key]["missing"]
        part = dict(protocol=VERSION, score_eligible=False, documents=_documents(checks, pending))
        if key == "rating_execution":
            part["contract"] = _coverage(year, available)
            review = maintenance.get("tracking_review", {})
            part["alternative_pending"] = review.get("alternative_pending", [])
            part["price_only_pairs"] = review.get("comparison", {}).get("pairs")
        elif key == "rating_risk":
            part["contract"] = _coverage(days, available)
            part["benchmark_ids"] = checks.get("peer_benchmarks", {}).get("benchmark_ids", [])
            part["price_only_missing"] = checks.get("price_metrics", {}).get("missing", {})
            if proof:
                try:
                    peers = _peer_windows(scope, proof, days)
                except FAILURES:
                    part["peer_nav_status"] = "REVIEW_REQUIRED"
                else:
                    part.update(peer_nav_status="NAV_ONLY", same_index_c=peers, benchmark_verified=False)
        elif key == "rating_cost":
            terms = maintenance.get("terms_review", {}).get(key, {})
            part.update(same_version=terms.get("same_version") is True, trade_inputs=terms.get("score_inputs", []),
                        separate=terms.get("disclosure", []))
        else:
            part.update(period=exposure.Q3, original_reports=checks.get("holdings", {}).get("source_count"),
                        full_portfolio=False)
            if key == "rating_holdings":
                part["peer_books_required"] = sorted(set(checks.get("theme_group", {}).get("members", ())) - {CODE})
            else:
                part["target"] = exposure.ETF
        fields[key]["local_review"] = part
