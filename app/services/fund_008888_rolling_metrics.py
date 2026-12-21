"""只复算已核原件中的数据。交易日历、资料版本、同指数身份和公开时点由调用方核验。"""

from datetime import date
from decimal import Decimal
from itertools import pairwise, takewhile
from re import fullmatch

from app.services.fund_008888_sequences import TARGET, _breadth, _number, _prices


def _value(raw):
    try:
        value = _number(raw)
        return value if abs(value) < Decimal("1e30") else None
    except (ArithmeticError, ValueError, TypeError):
        return None


def _quotes(code, days, prices, excluded, *, fund=True):
    """除权等断点只阻断跨该日的区间。断点后的有效收盘仍可作为新基数。"""
    rows, blocked = {}, set()
    tolerance = Decimal("0.011") if fund else Decimal("0.0002")
    for day in days:
        raw = prices.get(code, {}).get(day) or {}
        # 已核的目标 ETF 拆分见 fund_008888_exposure._split。其他已知事件由上游标注或剔除。
        if (code == TARGET and day == "2026-07-06") or raw.get("split") or raw.get("corporate_action"):
            blocked.add(day)
        if not raw:
            continue
        close, prev, pct, amount = (_value(raw.get(k)) for k in ("close", "pre_close", "pct_chg", "amount"))
        if (raw.get("ts_code", code) != code or str(raw.get("trade_date", day)).replace("-", "") != day.replace("-", "")
                or None in (close, prev, pct, amount) or min(close, prev) <= 0 or amount < 0
                or abs((close / prev - 1) * 100 - pct) > tolerance):
            excluded.append(dict(code=code, date=day, reason="行情日期、数值或涨幅不符"))
            continue
        rows[day] = dict(close=close, pre_close=prev, pct_chg=pct, amount_cny=amount * 1000)
    for a, b in pairwise(days):
        if a in rows and b in rows and rows[a]["close"] != rows[b]["pre_close"]:
            blocked.add(b)
        if b in blocked:
            excluded.append(dict(code=code, date=b, reason="前收不符或存在除权、拆分，跨日变化待核"))
    return rows, blocked


def _persistence(series):
    """缺项不补零，也不把不相邻的两天连成连续涨跌。"""
    values = [v for v in series if v is not None]
    return dict(matched_days=len(values), positive_days=sum(v > 0 for v in values),
                negative_days=sum(v < 0 for v in values), flat_days=sum(v == 0 for v in values),
                trailing_positive_days=len(list(takewhile(lambda v: v is not None and v > 0, reversed(series)))),
                trailing_negative_days=len(list(takewhile(lambda v: v is not None and v < 0, reversed(series)))))


def _basket(day, moves, amounts, weights):
    breadth = _breadth({(day, s): v for s, v in moves.items()}, weights, [day])[0]
    total = sum(amounts.values())
    pp = {s: move * weights[s] / 100 for s, move in moves.items()}
    # 合计只在完整名单上计算。缺日时仍可读回当日哪些股票有原件和各自贡献。
    complete = len(moves) == len(weights) == 10
    leader = max(pp, key=lambda s: abs(pp[s])) if complete else None
    combined = round(float(sum(pp.values())), 6) if complete else None
    largest = round(float(max(amounts.values()) * 100 / total), 5) if complete and total else None
    return dict(breadth=breadth, turnover_cny=float(total) if complete else None, largest_turnover_pct=largest,
                combined_pp=combined,
                breadth_divergence=(breadth["up"] - breadth["down"]) * combined < 0 if complete else None,
                largest_abs_contributor=leader if complete and pp[leader] else None,
                by_stock={s: dict(change_pct=round(float(moves[s]), 6), turnover_cny=float(amounts[s]),
                                  contribution_pp=round(float(pp[s]), 6)) for s in moves})


def _stocks(days, prices, weights, excluded, gaps):
    parsed = {s: _value(v) for s, v in weights.items()}
    if (len(parsed) > 10 or any(not fullmatch(r"\d{6}\.(?:SH|SZ)", s) or s == TARGET
                                or v is None or not 0 < v <= 100 for s, v in parsed.items())
            or sum(parsed.values()) > 100):
        parsed = {}
    if len(parsed) != 10:
        gaps.append("前十披露名单或权重不全，不能计算完整贡献")
    moves, amounts = {d: {} for d in days[1:]}, {d: {} for d in days[1:]}
    five_moves, five_amounts = {}, {}
    for s in parsed:
        quotes, blocked = _quotes(s, days, prices, excluded, fund=False)
        for d in days[1:]:
            if d in quotes and d not in blocked:
                moves[d][s] = quotes[d]["pct_chg"]
                amounts[d][s] = quotes[d]["amount_cny"]
        if all(s in moves[d] for d in days[1:]):
            # 股票首日可用原件昨收，五日按首尾价算，不相加五个日涨跌幅。
            five_moves[s] = (quotes[days[-1]]["close"] / quotes[days[1]]["pre_close"] - 1) * 100
            five_amounts[s] = sum(amounts[d][s] for d in days[1:])
    daily = [_basket(d, moves[d], amounts[d], parsed) for d in days[1:]]
    five = _basket(days[-1], five_moves, five_amounts, parsed)
    complete = [row for row in daily if row["combined_pp"] is not None]
    if len(complete) != 5:
        gaps.append(f"前十行情完整 {len(complete)}/5 日，缺日或不可比时不合算五日")
    persistence = _persistence([r["combined_pp"] for r in daily])
    persistence["more_up_days"] = sum(r["breadth"]["up"] > r["breadth"]["down"] for r in complete)
    persistence["more_down_days"] = sum(r["breadth"]["up"] < r["breadth"]["down"] for r in complete)
    by_stock = {s: _persistence([moves[d].get(s) for d in days[1:]]) for s in parsed}
    return dict(coverage_pct=float(sum(parsed.values())) if parsed else None, daily=daily, five_day=five,
                persistence=persistence, by_stock=by_stock)


def _etf(days, quotes, blocked, gaps):
    # 目标 ETF 要有真实基数日原件。缺件、断点之前的收盘不能代替该基数。
    periods = _prices(quotes, days, [n for n in (1, 2, 5) if blocked.isdisjoint(days[-n:])])
    if "5" not in periods:
        gaps.append("159995 五日需六个相邻可比收盘，缺原件或前收不符")
    daily = {}
    for a, b in pairwise(days):
        daily[b] = _prices(quotes, [a, b], (1,)).get("1") if b not in blocked else None
    return dict(periods=periods, daily=daily, missing=[d for d in days if d not in quotes],
                persistence=_persistence([r["return_pct"] if r else None for r in daily.values()]))


def _share_series(days, levels, blocked):
    daily, changes = {}, []
    for a, b in pairwise(days):
        delta = levels[b] - levels[a] if b not in blocked and a in levels and b in levels else None
        previous = changes[-1] if changes else None
        changes.append(delta)
        state = None
        if delta is not None:
            state = "净减" if delta < 0 else "持平" if delta == 0 else "净增"
            if previous is not None and 0 < delta < previous:
                state = "净增放缓"
        daily[b] = dict(delta_10k=float(delta) if delta is not None else None, state=state)
    return dict(levels_10k={d: float(v) for d, v in levels.items()}, daily=daily,
                five_day_delta_10k=float(sum(changes)) if None not in changes else None,
                persistence=_persistence(changes))


def _shares(days, prices, shares, eligible, target_blocked, excluded, gaps):
    valid = sorted(set(eligible))
    if len(valid) != len(eligible) or any(not fullmatch(r"\d{6}\.(?:SZ|SH)", s) for s in valid):
        valid = []
    by_code, levels, blocked = {}, {}, {}
    for s in sorted({TARGET, *shares, *valid}):
        rows = shares.get(s, {})
        levels[s] = {d: n for d in days if (n := _value(rows.get(d))) is not None and n >= 0}
        blocked[s] = target_blocked if s == TARGET else _quotes(s, days, prices, excluded)[1]
        by_code[s] = _share_series(days, levels[s], blocked[s])
    aggregate = None
    # 全期采用同一名单。某日少一家就留空，不能悄悄缩小样本或把缺值当成零。
    if len(valid) >= 2:
        total = {d: sum(levels[s][d] for s in valid) for d in days if all(d in levels[s] for s in valid)}
        aggregate = _share_series(days, total, set().union(*(blocked[s] for s in valid)))
        if aggregate["five_day_delta_10k"] is None:
            gaps.append("同指数基金份额未覆盖全期或有不可比日期，五日不合计")
    else:
        gaps.append("同期同指数身份已核的基金不足两只，份额只按单只列示")
    if by_code[TARGET]["five_day_delta_10k"] is None:
        gaps.append("159995 六个交易日份额缺件或不可比")
    return dict(by_code=by_code, eligible=valid, aggregate=aggregate)


def calculate(days, prices, shares, eligible, weights):
    """传入日历已核的六个相邻交易日。原行情成交额为千元，份额为万份，权重为百分数。"""
    try:
        if (len(days) != 6 or list(days) != sorted(set(days))
                or any(date.fromisoformat(d).isoformat() != d or date.fromisoformat(d).weekday() >= 5 for d in days)):
            raise ValueError
    except (TypeError, ValueError):
        return dict(brief={}, details={}, gaps=["需要按时间排序的六个相邻交易日，含基数日"])
    gaps, excluded = [], []
    top = _stocks(days, prices, weights, excluded, gaps)
    quotes, blocked = _quotes(TARGET, days, prices, excluded)
    etf = _etf(days, quotes, blocked, gaps)
    units = _shares(days, prices, shares, eligible, blocked, excluded, gaps)
    if excluded:
        gaps.append("已隔离异常行情或不可比日期，见明细")
    summary = {}
    for name, row in ((TARGET, units["by_code"][TARGET]), ("aggregate", units["aggregate"])):
        if row:
            summary[name] = dict(**row["daily"][days[-1]], five_day_delta_10k=row["five_day_delta_10k"])
    brief = dict(base=days[0], through=days[-1],
                 top10=dict(coverage_pct=top["coverage_pct"], persistence=top["persistence"],
                            **{k: v for k, v in top["five_day"].items() if k != "by_stock"}),
                 etf=etf["periods"].get("5"), shares=summary,
                 limits="前十按披露合并权重估算贡献，非全板块或实际净值。场内成交、份额变化均不能当作行业资金流。")
    details = dict(days=list(days), top10=top, etf=etf, shares=units, excluded=excluded)
    return dict(brief=brief, details=details, gaps=gaps)
