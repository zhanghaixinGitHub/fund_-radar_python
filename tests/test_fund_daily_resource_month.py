"""用隔离日报检查单只试跑时的月内用量，不创建真实派发或采样。"""

from datetime import datetime, timedelta

import pytest
from app.services import fund_daily_resource_periods as periods
from app.services.direction_1d_protocol import digest
from app.services.fund_exposure_common import save

AT = datetime.fromisoformat("2026-12-21T00:32:00+08:00")
DAY = str(AT.date())
NEXT = str(AT.date() + timedelta(days=1))
CODE = "008888"


@pytest.fixture
def reports(tmp_path, monkeypatch):
    gate = tmp_path / "daily-recovery"
    base = gate / "funds" / CODE
    ticket = dict(fund_code=CODE, thread_id="isolated-thread", day=DAY, run_dir="isolated",
                  armed_at=AT.isoformat(), enabled=False, pause_status="PAUSED_TOKEN_LIMIT")
    key = digest([CODE, DAY, ticket["thread_id"], ticket["run_dir"], ticket["armed_at"]])
    save(base / "armed.json", ticket, share_materials=False)
    save(periods.report_path(base, ticket), dict(fund_code=CODE, day=DAY, phase="STOP", key=key,
         stop_status=ticket["pause_status"]), share_materials=False)
    schedule = [dict(fund_code=code, status="DISPATCHED" if code == CODE else "PAUSED",
                     dispatch_count=int(code == CODE)) for code in sorted(periods.CODES)]
    monkeypatch.setattr(periods, "audit_runs", lambda *a, **kw: dict(schedule=schedule, config_now={}))
    measured = dict(events=10, total_tokens=321_797)
    run = dict(code=CODE, role="scheduled", main=measured)
    usage = dict(day=DAY, scheduled=measured, issues=[], status="OBSERVED", runs={"scheduled/isolated-thread": run})
    runs = periods.execution(gate, tmp_path, AT + timedelta(hours=1), usage)
    first = dict(scope_day=DAY, at=AT.isoformat(), drive="D:", free=1024)
    prior = dict(usage=usage, first=first, latest=first, checked_at=first["at"], execution=runs, issues=[])
    closed = dict(day=DAY, sample_at=first["at"], scheduled=measured, funds={CODE: dict(main=measured)}, issues=[])
    latest = dict(first, scope_day=NEXT, at=(AT + timedelta(days=1)).isoformat())
    today = dict(usage=dict(day=NEXT, scheduled={"events": 0}), first=latest, latest=latest,
                 checked_at=latest["at"], previous_day=closed, issues=[])

    def month():
        save(gate / "reports" / DAY / "resource-usage.json", prior, share_materials=False)
        return periods.month_to_date(gate, today)

    return prior, today, month


def test_only_dispatched_run_requires_a_confirmed_stop(reports):
    prior, today, month = reports
    assert prior["execution"][CODE]["stop"] == "PAUSED_TOKEN_LIMIT"
    assert prior["execution"]["002112"]["stop"] == "UNCONFIRMED"
    prior["issues"] = ["sessions/FILE_LIMIT", "DATABASE/MISSING"]
    result = month()
    assert result["unconfirmed_days"] == [NEXT] and result["paused_days"] == []
    assert result["scheduled_observed"] == 321_797 and result["days_with_usage"] == 1
    assert "2026-12-20" in result["days_without_report"]
    assert prior["issues"] and prior["execution"][CODE]["stop"] == "PAUSED_TOKEN_LIMIT"


@pytest.mark.parametrize("fault", [
    "missing_schedule", "no_dispatch", "duplicate", "uncertain_pause", "missing_stop", "missing_binding",
    "other_fund", "no_main", "no_rollover", "wrong_sample", "incomplete_tail", "missing_usage", "partial",
])
def test_missing_or_unconfirmed_evidence_is_not_a_complete_day(reports, fault):
    prior, today, month = reports
    runs, usage, closed = prior["execution"], prior["usage"], today["previous_day"]
    run = usage["runs"]["scheduled/isolated-thread"]
    if fault == "missing_schedule":
        del runs["017437"]
    elif fault == "no_dispatch":
        runs[CODE].update(dispatch="POSSIBLE_MISSED", count=0)
    elif fault == "duplicate":
        runs[CODE].update(count=2)
    elif fault == "uncertain_pause":
        runs["002112"].update(dispatch="UNKNOWN", configured="PAUSED")
    elif fault == "missing_stop":
        runs[CODE].update(stop="UNCONFIRMED")
    elif fault == "missing_binding":
        del run["batch"]
    elif fault == "other_fund":
        run.update(code="002112")
    elif fault == "no_main":
        run.update(main={"events": 0})
    elif fault == "no_rollover":
        del today["previous_day"]
    elif fault == "wrong_sample":
        closed.update(sample_at=today["checked_at"])
    elif fault == "incomplete_tail":
        closed.update(issues=["008888/INCOMPLETE_READ"])
    elif fault == "missing_usage":
        closed["funds"].clear()
    elif fault == "partial":
        usage.update(status="PARTIAL", issues=["008888/TRACE_UNVERIFIED"])
    result = month()
    assert result["unconfirmed_days"] == [DAY, NEXT] and not result["paused_days"]


def test_whole_day_pause_does_not_count_as_confirmed_savings(reports):
    prior, today, month = reports
    prior["execution"][CODE].update(dispatch="PAUSED", count=0, stop="UNCONFIRMED")
    prior["usage"].update(status="PAUSED", scheduled={"events": 0}, runs={})
    today["previous_day"].update(scheduled=None, funds={})
    result = month()
    assert result["paused_days"] == [DAY] and result["unconfirmed_days"] == [DAY, NEXT]
    assert result["days_with_usage"] == 0
