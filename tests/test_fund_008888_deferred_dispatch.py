"""008888 新票的补件先后顺序。只在隔离清单中判断下一步，不开票、不取数、不签收。"""

from copy import deepcopy
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest
from app.services import fund_daily_continuation as continuation
from app.services import fund_daily_guard as guard
from app.services.direction_1d_protocol import digest
from app.services.fund_008888_auto_receipts import MARKER, VERSION
from app.services.fund_daily_scope import select_single_holding, single_run_name
from app.services.fund_daily_stop_gate import armed_ticket
from app.services.fund_exposure_common import read, save

AT = datetime.fromisoformat("2026-12-22T00:30:00+08:00")
CODE = "008888"
FIELDS = ("advice_rating", "advice_predictions", "outcome_nav", "advice_announcement_tradeoff")


def _save(path, value):
    save(path, value, replace=True, share_materials=False)


@pytest.fixture
def case(tmp_path, monkeypatch):
    monkeypatch.setattr("app.services.fund_materials_store.PROJECT", tmp_path)

    def make(code=CODE, at=AT, *, marker=True):
        folder = tmp_path / ".local-runs" / single_run_name(at, code)
        window = dict(window_open_at=at.replace(minute=0).isoformat(),
                      deadline_at=(at + timedelta(hours=3)).isoformat())
        state = dict(scope=[code], scope_selection=select_single_holding(code, [code]), owner_user_id="test",
                     checked_at=at.isoformat(), supplement_run_id="job", window=window)
        verified = dict(fund_code=code, field="MATERIALS", status="NEW_VERIFIED",
                        evidence_sha256="b" * 64, auto_receipt=VERSION)
        if marker:
            state[MARKER] = dict(version=VERSION, groups={"disclosures": {"hashes": {"MATERIALS": digest(verified)}}})
        _save(folder / "run.json", state)
        ticket = armed_ticket(folder, state, "main", at, fund_code=code)
        ticket.update(work_guard=guard.VERSION, supplement_minutes=guard.SUPPLEMENT_MINUTES)
        day = ticket["day"]
        remaining = [dict(field=k, required_date=None if k == "outcome_nav" else day, outcome="CONTINUE",
                          receipt_status="NOT_ATTEMPTED", next_source="原清单") for k in FIELDS]
        row = dict(fund_code=code, action="DISPATCH", remaining=remaining, counts={"NEW_VERIFIED": 1},
                   receipt_bound=False, advice_delivered=False)
        snapshot = dict(identity=ticket["identity"], next_action="CONTINUE", funds=[row])
        ledger = dict(day=day, fund_code=code, job_id="job", window=window, items=[verified, *(
            dict(fund_code=code, field=r["field"], required_date=r["required_date"], status=r["receipt_status"])
            for r in remaining)])
        path = folder / "supplement-funds" / f"{code}.json"
        _save(path, ledger)
        return SimpleNamespace(**locals())

    return make


def _plan(s, previous=None, minutes=1):
    return continuation.plan(s.ticket, s.snapshot, {"continuation": previous},
                             s.at + timedelta(minutes=minutes), locked=True)


def test_only_future_receipts_prepare_once_without_new_dispatch(case):
    s = case()
    original = deepcopy(s.snapshot)
    first = _plan(s)
    assert first["decision"] == "CONTINUE" and first["next_step"] == "RUN_FUND_BUSINESS"
    assert "field" not in first and "pending_attempt" not in first
    assert _plan(s, first)["decision"] == "NO_PROGRESS"
    data = dict(summary={"status": "OPEN", "stop_new_work": False}, dispatch={}, seen=[])
    guard._next(data, s.ticket, s.snapshot, AT, "dispatch")
    assert data["summary"]["dispatch_allowed"] is False and data["summary"]["stop_new_work"] is False
    assert data["summary"]["next_step"] == "RUN_FUND_BUSINESS" and data["dispatch"] == {}
    guard._next(data, s.ticket, s.snapshot, AT, "prepare")
    assert not data["summary"]["stop_new_work"]
    assert read(s.path) == s.ledger and original == s.snapshot
    s.row.update(receipt_bound=True, action="RETURN_TO_WORKER")
    assert _plan(s, first)["next_step"] == "RETURN_BUSINESS_GAPS"


@pytest.mark.parametrize("status,step", [("NOT_ATTEMPTED", "TRY_SOURCE"), ("REVIEW_REQUIRED", "DISPATCH")])
def test_real_gap_precedes_unavailable_results_and_is_not_repeated(case, status, step):
    s = case()
    s.remaining.append(dict(field="analysis_operations", required_date=s.day, receipt_status=status,
                            outcome="CONTINUE", next_source="当日原文"))
    s.ledger["items"].append(dict(fund_code=CODE, field="analysis_operations", required_date=s.day, status=status))
    _save(s.path, s.ledger)
    first = _plan(s)
    assert first["next_step"] == step and first["field"] == "analysis_operations"
    assert _plan(s, first)["decision"] == "NO_PROGRESS"
    assert read(s.path) == s.ledger


@pytest.mark.parametrize("field", FIELDS)
def test_mature_receipt_can_be_checked_and_unready_rows_stay_unattempted(case, field):
    s = case()
    if field == "outcome_nav":
        s.state["prediction_outcomes"] = dict(status="PARTIAL_SUCCESS", scope=[CODE])
        _save(s.folder / "run.json", s.state)
        assert _plan(s)["next_step"] == "RUN_FUND_BUSINESS"
        _save(s.folder / "prediction-outcomes.json", s.state["prediction_outcomes"])
    else:
        s.row.update(receipt_bound=True, advice_delivered=True)
        s.remaining.sort(key=lambda r: r["field"] != field)
    result = _plan(s)
    assert result["next_step"] == "TRY_SOURCE" and result["field"] == field
    assert read(s.path) == s.ledger


@pytest.mark.parametrize("params", [{"code": "002112"}, {"code": "017437"}, {"marker": False},
                                   {"at": AT - timedelta(days=1)}])
def test_previous_routes_unchanged(case, params):
    s = case(**params)
    assert _plan(s)["next_step"] == "TRY_SOURCE"


def test_already_attempted_rows_are_not_hidden_and_deadlines_still_win(case):
    s = case()
    s.remaining[0]["receipt_status"] = s.ledger["items"][1]["status"] = "REVIEW_REQUIRED"
    _save(s.path, s.ledger)
    assert _plan(s)["field"] == "advice_rating"
    at_limit = _plan(s, minutes=30)
    assert at_limit["supplement_closed"] and at_limit["trigger"] == "SUPPLEMENT_DEADLINE"
    assert _plan(s, minutes=120) is None
