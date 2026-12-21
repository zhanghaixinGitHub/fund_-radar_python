"""T15 在到期统计入口验证，不连接数据库，不触发真实写入。"""

import json
from contextlib import nullcontext
from copy import deepcopy
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace

import pytest
from app.services import prediction_generation as generation
from app.services.fund_prediction_outcome_calendar import outcome_inputs
from app.services.prediction_contract import PredictionFailure, ValuationCalendar, fingerprint, legacy_policy
from tests.test_fund_daily_factor_history import _release, _run

NOW = datetime(2027, 1, 5, 16, 30, tzinfo=UTC)
BASE, MID, END = date(2026, 12, 31), date(2027, 1, 4), date(2027, 1, 5)
DUE = date(2027, 1, 6)


def _fixture():
    prediction = dict(fundCode="002112", horizonId="T5_V1", startDate=str(BASE), endDate=str(END),
                      direction="UP", targetDefinitionId=legacy_policy()["target_definition_id"])
    rows = [dict(nav_date=day, unit_nav=Decimal(value), updated_at=NOW)
            for day, value in zip((BASE, MID, END), ("1.00", "1.02", "1.05"), strict=True)]
    calendar = ValuationCalendar("FROZEN", (BASE, MID, END), BASE, END, "verified")
    return prediction, dict(calendar=calendar, navs=rows, dividendWatermark=NOW, dividends=[])


def _run_outcome(monkeypatch, prediction, data):
    """运行正式到期函数，只替换时钟、读源和事务。"""
    checks, writes = [], []
    original = deepcopy(prediction)

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return NOW.astimezone(tz)

    def execute(sql, params):
        assert "INSERT INTO prediction_outcome(" in str(sql)
        writes.append(json.loads(params["payload"]))
        return SimpleNamespace(rowcount=1)

    engine = SimpleNamespace(connect=lambda: nullcontext(None),
                             begin=lambda: nullcontext(SimpleNamespace(execute=execute)))
    records = [dict(prediction_id="test", payload=prediction, content_hash=fingerprint(prediction))]
    monkeypatch.setattr(generation, "datetime", Clock)
    monkeypatch.setattr(generation, "get_engine", lambda: engine)
    monkeypatch.setattr(generation, "rows", lambda *args, **kwargs: records)
    monkeypatch.setattr(generation, "read_fund_data", lambda *args, **kwargs: data)
    monkeypatch.setattr(generation, "record_check", lambda *args: checks.append(args))
    result = generation.verify_outcomes()
    assert prediction == original and result["failed"] == 0 and len(checks) == 1
    return result, checks[0], writes


def test_old_resolved_prediction_retains_original_dates_and_exact_return(monkeypatch):
    prediction, data = _fixture()
    result, check, writes = _run_outcome(monkeypatch, prediction, data)
    assert check[1] == "SUCCEEDED" and result["completed"] == result["created"] == 1
    assert writes[0]["endDate"] == str(END) and Decimal(writes[0]["totalReturn"]) == Decimal("0.05")


@pytest.mark.parametrize("gap", [
    "no_calendar", "no_calendar_hash", "missing_first", "missing_last", "nav_gap", "nav_end", "late",
    "late_announcement", "negative", "conflict", "estimate", "unresolved", "not_due", "missing_dividends",
])
def test_missing_or_estimated_endpoints_never_enter_outcome_table(monkeypatch, gap):
    prediction, data = _fixture()
    if gap == "no_calendar":
        data["calendar"] = None
    elif gap == "no_calendar_hash":
        data["calendar"] = ValuationCalendar("FROZEN", (BASE, MID, END), BASE, END, "")
    elif gap == "missing_first":
        data["calendar"] = ValuationCalendar("FROZEN", (MID, END), BASE, END, "verified")
    elif gap == "missing_last":
        data["calendar"] = ValuationCalendar("FROZEN", (BASE, MID), BASE, END, "verified")
    elif gap == "nav_gap":
        data["navs"].pop(1)
    elif gap == "nav_end":
        data["navs"].pop()
    elif gap == "late":
        data["navs"][-1]["source_published_at"] = NOW + timedelta(seconds=1)
    elif gap == "late_announcement":
        data["navs"][-1]["ann_date"] = DUE + timedelta(days=1)
    elif gap == "negative":
        data["navs"][-1]["unit_nav"] = Decimal("-1")
    elif gap == "conflict":
        data["navs"].append(dict(data["navs"][-1], unit_nav=Decimal("1.7")))
    elif gap == "estimate":
        prediction["estimatedEndDate"] = str(END)
    elif gap == "unresolved":
        prediction["endDateStatus"] = "PENDING_OFFICIAL_CALENDAR"
    elif gap == "not_due":
        prediction["endDate"] = str(DUE)
    elif gap == "missing_dividends":
        data["dividendWatermark"] = NOW - timedelta(days=2)
    result, check, writes = _run_outcome(monkeypatch, prediction, data)
    assert not writes and check[1] == "PENDING_DATA"
    assert result["pending"] == 1 and result["completed"] == result["created"] == 0


def test_exact_timestamp_and_nominal_date_do_not_become_proof():
    prediction, data = _fixture()
    data["navs"][-1]["source_published_at"] = NOW
    dates, _ = outcome_inputs(prediction, data, start_day=BASE, end_day=END, due_before=DUE, now=NOW)
    assert dates[-1] == END
    with pytest.raises(PredictionFailure, match="预计日期"):
        outcome_inputs(dict(prediction, endDateBasis="ESTIMATED"), data,
                       start_day=BASE, end_day=END, due_before=DUE, now=NOW)


def test_estimate_without_official_date_cannot_create_target_resolution(monkeypatch):
    prediction, data = _fixture()
    prediction.update(endDate=None, estimatedEndDate=str(END), nominalEndDate=str(END))
    result, check, writes = _run_outcome(monkeypatch, prediction, data)
    assert not writes and result["pending"] == 1 and check[2]["code"] == "OUTCOME_ESTIMATED_ONLY"


@pytest.mark.parametrize("location", ["period", "analysis", "original"])
def test_history_excludes_mixed_estimated_flags_without_changing_forecast(location):
    row = _release()
    item = row["original"]["period"] if location == "period" else row[location]
    item["estimated_end_date"] = "2027-01-01"
    saved = deepcopy(row)
    result = _run([row])
    assert result["sample_count"] == 0 and result["excluded_from_accuracy"] and row == saved
