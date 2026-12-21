"""008888 共用短输入。仅从本次按截点核过的分项提取，不能用来签收。"""

from datetime import date, timedelta

from app.services.direction_1d_protocol import calendar
from app.services.fund_008888_budget_trial import require
from app.services.fund_daily_analysis import PERIODS
from app.services.prediction_window_v2 import public_dates


def signals(brief):
    """一趟返回市场、估值和经营的主要正反证。待核、零值、未披露彼此区分。"""
    window, facts = brief.get("rolling", {}), brief.get("fundamentals", {})
    nav = brief.get("nav", {})
    output = {"drawdown_3y_pct": nav.get("max_drawdown_pct"),
              "limits": "仅披露前十。159995场内价非基金净值，三只固定样本份额非行业资金。"
                        "假设季后股本不变。送样非订单，签订未证实收入或回款。"}
    if window.get("status") == "CAPTURED" and window.get("checked") == 22:
        rows, prices = window.get("daily", []), window.get("etf_daily_pct", [])
        if len(rows) == len(prices) == 5 and rows[-1][0] == window["through"]:
            output.update(columns="日期、159995涨跌%、前十涨跌家数、贡献百分点、三只增减万份",
                          market=[[r[0], change, *r[1:5]] for r, change in zip(rows, prices, strict=True)],
                          change_5d_pct=window.get("return_pct"), drawdown_5d_pct=window.get("drawdown_pct"),
                          industry=window.get("industry_status"), dated_sample=window.get("verified_each_day"))
    if facts.get("status") == "CALCULATED":
        require(not output.get("market") or facts["close"] == window["through"], "SIGNALS_DATES")
        output.update(coverage_pct=facts.get("coverage_pct"), pe_ttm=facts.get("pe_ttm"), pb=facts.get("pb"),
                      premium_pct=facts.get("premium_pct"), negative_quarter=facts.get("negative_q"),
                      sales_cash_down=facts.get("sales_cash_down_q"), notices_through=facts.get("events_through"),
                      events=facts.get("events", []), leads=facts.get("leads"), conflicts=facts.get("conflicts"),
                      incomplete=facts.get("incomplete"))
    output["pending"] = [k for k, key in (("rolling", "market"), ("fundamentals", "pe_ttm"))
                         if output.get(key) is None]
    return output


def _project(start, n, sessions):
    """只从已核的日历末端向后按平日估算。不得写入正式日历或准确率。"""
    index = sessions.index(start)
    known = sessions[index:index + n]
    target = known[-1]
    left = n - len(known)
    while left:
        target += timedelta(days=1)
        if target.weekday() < 5:
            left -= 1
    return target.isoformat(), f"从已核{len(known)}个境内交易日续估{n - len(known)}个平日，假期及估值日待核"


def targets(cutoff, window):
    dates = public_dates("008888", cutoff, window, mark_estimates=True)
    require(dates and dates["baseNavDate"] == window["base_nav_date"]
            and dates["targetNavDate"] == window["target_nav_date"], "NAV_WINDOW")
    start = date.fromisoformat(dates["targetNavDate"])
    sessions, version = calendar()
    require(version == window["calendar_version"] and start in sessions, "CALENDAR_VERSION")
    rows = {}
    for item in dates["periods"]:
        h = item["horizonId"]
        target = item["endDate"]
        basis = "本份额计划估值日"
        if item.get("tradingCalendarOnly"):
            basis = "预计，仅核到境内交易日，本份额估值日待核"
        if not target:
            if h == "M6_V1":
                target = item["nominalEndDate"]
                basis = "预计，基准净值日加六个自然月"
            else:
                target, note = _project(start, {"T5_V1": 5, "T20_V1": 20}[h], sessions)
                basis = "预计，" + note
        rows[h] = {"target": target, "basis": basis}
    require(tuple(rows) == PERIODS and all(date.fromisoformat(v["target"]) >= start for v in rows.values()),
            "HORIZONS")
    return rows
