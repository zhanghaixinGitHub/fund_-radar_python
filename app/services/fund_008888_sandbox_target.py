"""核对目标基金同一组交易日的场内收盘、单位净值及折溢价，不借旧日批结果。"""

from datetime import datetime
from decimal import Decimal

from app.services import fund_008888_rolling as rolling
from app.services.fund_008888_rolling import source
from app.services.fund_008888_sandbox_identity import CODE, require
from app.services.fund_f03_preparation import scope_of


def _pct(value):
    return f"{(value - 1) * 100:.6f}"


def _rows(days, prices, navs):
    symbol = rolling.chip.TARGET
    require(len(days) == 6 and sorted(set(days)) == days and prices.keys() == navs.keys() == set(days),
            "TARGET_DAYS")
    require(rolling._comparable(days, symbol, {symbol: prices}, {symbol: navs}), "TARGET_ADJUSTMENT")
    points = []
    for day in days:
        price = Decimal(str(prices[day]["close"]))
        nav = Decimal(str(navs[day]["unit_nav"]))
        adjusted = Decimal(str(navs[day]["adj_nav"]))
        require(all(v.is_finite() and v > 0 for v in (price, nav, adjusted)), "TARGET_VALUES")
        points.append([day, str(price), str(nav), _pct(price / nav)])
    changes = {str(n): dict(close_pct=_pct(Decimal(points[-1][1]) / Decimal(points[-1 - n][1])),
                            nav_pct=_pct(Decimal(points[-1][2]) / Decimal(points[-1 - n][2]))) for n in (1, 2, 5)}
    return dict(rows=points, changes=changes)


def verify(state, prepared):
    scope = scope_of(state)
    cutoff = datetime.fromisoformat(scope.cutoff)
    symbol = rolling.chip.TARGET
    require(scope.fund_code == CODE and prepared["cutoff"] == scope.cutoff, "TARGET_SCOPE")
    try:
        ctx = source.context(cutoff)
        days = ctx["days"]
        nav_ctx = dict(ctx, grant=source.grant_at(cutoff, source.NavProvider))
        require(ctx["owner_hash"] == scope.owner_hash and ctx["grant"]["version"] == nav_ctx["grant"]["version"]
                and days[-1] == prepared["market"]["through"] == prepared["sources"]["period"], "TARGET_SCOPE")
        inputs, refs = {}, {}
        for api, binding in (("fund_daily", ctx), ("fund_nav", nav_ctx)):
            req = rolling.query(api, symbol, days)
            found = rolling.load(binding, req, cutoff)
            require(found is not None, "TARGET_MISSING")
            inputs[api], ref = found
            require(datetime.fromisoformat(ref["received_at"]) <= cutoff, "TARGET_LATE")
            rolling._unchanged(binding, req, inputs[api], cutoff, rolling.HOME)
            refs[api] = dict(sha256=ref["sha256"], received_at=ref["received_at"])
        prices = inputs["fund_daily"]
        overlap = rolling._first_check(ctx, symbol, prices, cutoff)
        quote = prepared["local"]["market"]["etf"]
        require(days[-1] in overlap and quote["ts_code"] == symbol
                and Decimal(str(prices[days[-1]]["close"])) == Decimal(str(quote["close"])), "TARGET_QUOTE")
        return dict(verified=True, code=symbol, sources=refs, overlapping_days=overlap,
                    columns="日期、场内收盘元、单位净值元、折溢价%。changes 按一、二、五个交易日列各自变化%。",
                    limits="折溢价是同日收盘相对基金净值的偏离。不是联接基金净值或申赎资金，不推断未来涨跌。",
                    **_rows(days, prices, inputs["fund_nav"]))
    except rolling.INVALID:
        return dict(code=symbol, verified=False, missing="目标基金跨日净值或折溢价证据不足，不能从场内价倒推。")
