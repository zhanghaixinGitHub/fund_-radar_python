"""008888 正式研究按北京时间计划日判定。后台巡检与旧批次不用此开关。"""

from datetime import date, datetime

from app.services.direction_1d_protocol import ZONE
from app.services.prediction_daily_guidance import scheduled_information_time
from app.services.prediction_window_v2 import window
from app.services.trading_calendar import load_prediction_calendar

EFFECTIVE = date(2026, 12, 23)
CODE = "008888"
PENDING = frozenset({"CALENDAR_UNAVAILABLE", "PREDICTION_WINDOW_UNAVAILABLE"})


def classify(day):
    """008888 的正式估值日沿用已核沪深日历。只检查当天，不要求次日也已公布。"""
    try:
        calendar = load_prediction_calendar(day)
        if calendar.definition.market != "CN_A_SHARE_SSE_SZSE":
            raise ValueError("WRONG_MARKET")
        index = calendar.at_or_before_index(day)
        trading = index >= 0 and calendar.sessions[index] == day
        return ("TRADING_DAY" if trading else "NON_TRADING_DAY"), calendar.content_hash
    except (ValueError, TypeError, LookupError, AttributeError, OSError, ArithmeticError):
        return "CALENDAR_UNAVAILABLE", None


def research_day(day):
    """先核当日，再预检正式初始化用的窗口。估算远期目标的规则不变。"""
    status, version = classify(day)
    if status == "TRADING_DAY":
        try:
            planned = window(datetime.combine(day, scheduled_information_time(day, CODE), ZONE))
            if planned["base_nav_date"] != str(day):
                raise ValueError("BASE_DAY_MISMATCH")
        except (ValueError, TypeError, LookupError, AttributeError, OSError, ArithmeticError):
            return "PREDICTION_WINDOW_UNAVAILABLE", version
    return status, version


def day_status(day):
    return research_day(day)[0]


def require_research_day(code, day):
    """即使本机启动钩子未加载，也不得为休市日开票、建立批次或补跑。"""
    if code == CODE and day >= EFFECTIVE:
        status = day_status(day)
        if status != "TRADING_DAY":
            raise ValueError("DAILY_START_" + status)
