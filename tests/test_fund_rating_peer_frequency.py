"""001728 的披露日历、可比端点与原 002112 评分工作清单。全部使用隔离样本。"""

from datetime import date, timedelta
from decimal import Decimal
from types import SimpleNamespace

import pytest
from app.services import fund_002112_trial_rating as rating
from app.services import fund_rating_peer_frequency as f
from app.services import fund_stage4_rating as stage
from app.services import fund_stage4_rating_pages as pages
from app.services.direction_1d_protocol import calendar, digest
from app.services.fund_evidence_index import Scope

AT = f.SINCE + timedelta(hours=1)
DAYS = [str(d) for d in calendar()[0] if f.peer.START <= str(d) <= f.peer.END]
ENDS = list({d[:7]: d for d in DAYS}.values())
SCOPE = Scope(digest("user"), "002112", "frequency", AT.isoformat())
SNAPSHOT = SimpleNamespace(symbol="002112.OF", grants={f.TS: SimpleNamespace(apis=set())})


def _point(d):
    day = date.fromisoformat(d)
    return SimpleNamespace(nav_date=day, ann_date=day, accumulated_nav=Decimal("1"))


def _example():
    return {d: _point(d) for d in DAYS if d not in f.peer.OLD_ENDS}


def test_exact_endpoints_and_full_calendar_before_filtering():
    rows = _example()
    freq, comp, gaps = f._compare(DAYS, rows, set(DAYS), AT)
    assert gaps["missing_month_ends"] == f.peer.OLD_ENDS and not gaps["missing_return_endpoints"]
    assert comp["return_dates"] == ["2023-11-30", "2025-11-28", "2026-11-30"]
    assert comp["return_endpoints"]["observed"] == 3
    assert (comp["monthly"]["observed"], comp["monthly"]["expected"]) == (28, 36)
    assert (comp["annual"]["observed"], comp["annual"]["expected"]) == (21, 25)
    assert comp["month_ends"]["observed"] == 33
    assert comp["daily"]["missing"] == 8 and comp["daily"]["expected"] == 725
    assert freq["scheduled_open_days"]["expected"] == 61 and freq["fee_evaluation_days"]["expected"] == 12
    assert not freq["compliance_confirmed"] and not freq["notice_exceptions_checked"]


def test_every_week_end_never_waives_exact_daily_or_monthly_requirements():
    week_ends = list({date.fromisoformat(d).isocalendar()[:2]: d for d in DAYS}.values())
    rows = {d: _point(d) for d in week_ends}
    freq, comp, gaps = f._compare(DAYS, rows, set(DAYS), AT)
    assert freq["week_segments"]["observed"] == freq["week_segments"]["expected"] == 156
    assert freq["interior_weeks"]["observed"] == 154
    assert freq["weeks_without_scheduled_open_days"]["observed"] == 139
    assert gaps["peer_missing_days"] == 570 and comp["monthly"]["missing"]
    assert {"EXACT_DAILY_RISK", "COMPLETE_STABILITY_WINDOWS"} <= set(gaps["outstanding"])


def test_non_trading_half_year_end_and_announcement_timestamp():
    rows = _example()
    closed = "2024-06-30"
    rows[closed] = _point(closed)
    rows[closed].ann_date += timedelta(days=18)
    rows.pop("2024-06-28")
    rows[DAYS[-1]].ann_date = AT.date()
    rows[DAYS[0]].accumulated_nav = None
    freq, comp, gaps = f._compare(DAYS, rows, set(DAYS) - {ENDS[-13]}, AT)
    assert freq["off_calendar"] == [closed] and freq["announcement_date_review"] == [closed]
    assert "2024-06-28" in gaps["missing_month_ends"]
    assert gaps["unverified_dates"] == [DAYS[0], DAYS[-1]] and gaps["subject_missing_days"] == 1
    assert comp["return_endpoints"]["observed"] == 0
    assert "EXACT_RETURN_ENDPOINTS" in gaps["outstanding"]


@pytest.fixture
def frozen(monkeypatch):
    rows = _example()
    grant = SNAPSHOT.grants[f.TS]
    binding = dict(owner_hash=SCOPE.owner_hash, calendar=digest(DAYS))
    proofs = [dict(api="fund_basic", sha256=f.PROFILE), dict(api="fund_nav", sha256=digest("page"))]
    verified = dict(dossier=f.peer.ORIGINAL, proof=digest("p"), anchor=digest("a"),
                    checked_at=AT.isoformat(), receipts=proofs)
    monkeypatch.setattr(f, "now", lambda: AT)
    monkeypatch.setattr(f.peer, "_context", lambda _: (grant, binding, DAYS))
    monkeypatch.setattr(f.peer, "_review", lambda *_, with_table: (verified, rows) if with_table else pytest.fail())
    monkeypatch.setattr(f, "_subject", lambda *args: (set(DAYS), [], digest("subject")))
    monkeypatch.setattr(rating, "now", lambda: AT)
    monkeypatch.setattr(rating, "owner_id", lambda: "user")
    return SimpleNamespace(rows=rows, binding=binding, proofs=proofs)


def test_review_is_replayable_and_not_a_grade(frozen):
    result = f.review(AT)
    assert result["review_hash"] == digest({k: v for k, v in result.items() if k != "review_hash"})
    assert f.review(AT) == result
    assert not any(result[k] for k in ("ready", "daily_waived", "cohort_changed", "interpolated",
                                       "published", "network_requests", "production_writes"))
    assert result["usage"]["return"] == "ENDPOINTS_ONLY"
    frozen.rows.pop(ENDS[0])
    assert f.review(AT)["review_hash"] != result["review_hash"]
    assert f.review(AT)["usage"]["return"] == "MISSING_ENDPOINTS"


@pytest.mark.parametrize("reason", ["RETENTION_EXPIRED", "PROOF_CHANGED", "NO_PERMISSION", "VERSION_OR_TIME"])
def test_invalid_receipt_or_grant_never_reuses_previous_counts(frozen, monkeypatch, reason):
    def reject(*args, **kwargs):
        raise f.SourceIssue(reason)
    monkeypatch.setattr(f.peer, "_review", reject)
    item = f.review(AT)
    assert item["status"] == reason and not item["comparison"] and not item["frequency"]
    job = f.worklist(SNAPSHOT, SCOPE, AT, DAYS)
    assert job["action"] == "CHECK_CURRENT_MONTH_BINDING_AND_ORIGINALS"
    assert not job["accepted"] and not job["retry_daily"]


def test_owner_time_and_profile_change_rejected(frozen, monkeypatch):
    assert f.review(AT.replace(tzinfo=None))["status"] == "INVALID_CUTOFF"
    assert f.review(AT + timedelta(seconds=1))["status"] == "INVALID_CUTOFF"
    assert f.review(AT - timedelta(days=31))["status"] == "NEW_MONTH_EVIDENCE_REQUIRED"
    assert f.worklist(SNAPSHOT, SCOPE, AT, DAYS[1:])["status"] == "CALENDAR_CHANGED"
    frozen.proofs[0]["sha256"] = digest("different")
    assert f.review(AT)["status"] == "PROOF_CHANGED"
    frozen.binding["owner_hash"] = digest("someone else")
    assert f.worklist(SNAPSHOT, SCOPE, AT, DAYS)["status"] == "BINDING_CHANGED"


def test_rating_worklist_only_rechecks_changed_evidence(frozen, monkeypatch, tmp_path):
    options = dict(sessions=DAYS, month_end=DAYS[-1], available={"nav": DAYS})
    rating.apply_existing(SNAPSHOT, SCOPE, AT, DAYS, options["available"])
    old = f.SINCE - timedelta(seconds=1)
    old_scope = Scope(SCOPE.owner_hash, "002112", "before", old.isoformat())
    previous = {}
    rating.apply_existing(SNAPSHOT, old_scope, old, DAYS, previous)
    assert "peer_group" not in previous["_rating_checks"]
    monkeypatch.setattr(pages, "collect", lambda *args: pytest.fail("unexpected collection"))
    monkeypatch.setattr(stage, "_level_review", lambda *args: [])
    for _ in range(2):
        outcome = stage.maintain(SCOPE, options=options, directory=tmp_path, budget=lambda: None, clock=lambda: AT)
        pending = outcome["checks"]["peer_group"]
        assert pending["review_hash"] == f.review(AT)["review_hash"]
        assert pending["actions"]["risk"] == "WAIT_FOR_VERIFIED_DAILY_SERIES"
        assert pending["actions"]["stability"] == "WAIT_FOR_EXACT_MONTH_ENDS"
        assert pending["actions"]["return_endpoints"] == "CHECK_GROUP_AND_DIVIDENDS"
        assert not pending["accepted"] and not pending["retry_daily"]
        assert "peer_group" in outcome["actions"] and not outcome["rating_published"]
        assert "peers" not in options and "nav:001728" not in options["available"]
