"""单基金预测只看常规交易时段。收市时刻与行情公开时刻分别验证。"""

import json
from datetime import datetime, time, timedelta
from functools import lru_cache
from pathlib import Path
from zoneinfo import ZoneInfo

NEW_YORK = ZoneInfo("America/New_York")


@lru_cache
def _calendar(year):
    path = Path(__file__).resolve().parents[1] / "data/calendars" / f"nyse_cash_{year}_v1.json"
    if not path.is_file():
        raise ValueError("DAILY_US_CALENDAR_UNVERIFIED")
    cal = json.loads(path.read_text(encoding="utf-8"))
    if cal["timezone"] != NEW_YORK.key or cal["start"] != f"{year}-01-01" or cal["end"] != f"{year}-12-31":
        raise ValueError("DAILY_US_CALENDAR_MISMATCH")
    return cal


def us_close(day):
    cal = _calendar(day.year)
    if day.weekday() >= 5 or day.isoformat() in cal["holidays"]:
        return None
    key = "early_close" if day.isoformat() in cal["early_closes"] else "regular_close"
    return datetime.combine(day, time.fromisoformat(cal[key]), NEW_YORK)


def latest_us_close(cutoff: datetime) -> datetime:
    if cutoff.tzinfo is None:
        raise ValueError("DAILY_CUTOFF_TIMEZONE_REQUIRED")
    day = cutoff.astimezone(NEW_YORK).date()
    for _ in range(15):
        close = us_close(day)
        if close and close <= cutoff:
            return close
        day -= timedelta(days=1)
    raise ValueError("DAILY_US_SESSION_UNVERIFIED")
