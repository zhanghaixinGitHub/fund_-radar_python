"""按用途分清预测信息截点、市场观察日和事后核验日期。"""

from bisect import bisect_left
from datetime import date, datetime, timedelta

from app.services.direction_1d_protocol import calendar
from app.services.prediction_daily_guidance import daily_information_cutoff
from app.services.prediction_window_v2 import is_midnight

MARKET_AT_CUTOFF = "market_at_cutoff"
SOURCE_MARKET_AT_CUTOFF = "source_market_at_cutoff"
KNOWN_AT_CUTOFF = "known_at_cutoff"
ANNOUNCED_PLAN = "announced_plan"
REVIEW_BASE = "review_base"
REVIEW_TARGET = "review_target"
REVIEW_WINDOW = "review_window"
REVIEW_TIMINGS = {REVIEW_BASE, REVIEW_TARGET, REVIEW_WINDOW}
MARKET_TIMINGS = {MARKET_AT_CUTOFF, SOURCE_MARKET_AT_CUTOFF}


def optional_review_fields(profile):
    return set(profile.get("archived_review_fields", ())) | {
        row.get("id", row["item"]) for row in profile.get("data_requirements", ())
        if row.get("timing") in REVIEW_TIMINGS
    }


def checklist_clock(window, instant, requirements, *, include_domestic=False):
    if not is_midnight(window) or not (include_domestic or any(row.get("timing") for row in requirements)):
        return None, None
    cutoff = daily_information_cutoff(window, instant)
    if not (include_domestic or any(row.get("timing") == MARKET_AT_CUTOFF for row in requirements)):
        return cutoff, None
    days, version = calendar()
    index = bisect_left(days, cutoff.date())
    # 沿用本轮的已核官方日历。缺覆盖时保留待查，不猜一个工作日。
    if version != window.get("calendar_version") or not 0 < index < len(days):
        return cutoff, None
    return cutoff, days[index - 1]


def requirement_timing(requirement, window, cutoff, market_day):
    timing = requirement.get("timing")
    if not timing or cutoff is None:
        return {}
    if timing in REVIEW_TIMINGS:
        dates = {REVIEW_BASE: "base_nav_date", REVIEW_TARGET: "target_nav_date"}
        return {"timing": timing, "required_date": window[dates[timing]] if timing in dates else None}
    details = {"timing": timing, "information_cutoff": cutoff.isoformat()}
    if timing == SOURCE_MARKET_AT_CUTOFF:
        details["required_date"] = None
    elif timing == MARKET_AT_CUTOFF:
        details["required_date"] = market_day.isoformat() if market_day else None
        if market_day and (days := requirement.get("lookback_days")):
            details["observation_start"] = (market_day - timedelta(days=days - 1)).isoformat()
    else:
        details["required_date"] = cutoff.date().isoformat()
    return details


def quote_requirement(symbol):
    domestic = symbol.endswith((".SH", ".SZ", ".BJ", ".CSI", ".SI")) or symbol.startswith("CBA")
    return {
        "timing": MARKET_AT_CUTOFF if domestic else SOURCE_MARKET_AT_CUTOFF,
        "data_window": "截点前该证券所在市场最近已收盘且已公开的行情",
        "verification": "核对代码、当地交易日、收盘时点和实际公开时间，休市或停牌按相应市场规则处理",
    }


def public_by_cutoff(document, cutoff):
    """同日仅有日期时要有时间证据。晚取的历史原件可凭公开时间入选。"""
    try:
        published = date.fromisoformat(document["published_date"]) if document.get("published_date") else None
        if published and published > cutoff.date():
            return False
        if published and not document.get("published_at") and published < cutoff.date():
            return True
        if stamp := document.get("published_at") or document.get("available_at"):
            value = datetime.fromisoformat(stamp)
            return value.tzinfo is not None and value <= cutoff
    except (TypeError, ValueError):
        return False
    return False
