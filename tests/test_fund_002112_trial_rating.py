"""002112 月评的真实时间、份额、用途和去重边界。"""

from dataclasses import make_dataclass
from datetime import date, timedelta
from types import SimpleNamespace as Obj

import pytest
from app.services import fund_002112_trial_rating as r
from app.services import fund_ready_account_rating as account
from app.services import fund_stage4_rating as stage
from app.services import fund_stage4_rating_pages as pages
from app.services.direction_1d_protocol import calendar, digest
from app.services.fund_evidence_index import Scope
from app.services.fund_exposure_common import save

AT = r.SINCE + timedelta(minutes=4)
START = AT - timedelta(minutes=1)
END = "2026-11-30"
DATES = [str(d) for d in calendar()[0] if "2023-11-01" <= str(d) <= END]
SYMBOL = "002112.OF"
GRANT = Obj(verified=START, apis={"fund_div", "fund_manager"}, fingerprint="a" * 64)


def test_sync_watermark_no_longer_proves_research_interval(monkeypatch):
    model = make_dataclass("Test", ["symbol", "navs", "grants"])
    snapshot = model(SYMBOL, [], {r.TS: GRANT})
    watermark = Obj(status="SUCCEEDED", dividends_verified_at=START)
    monkeypatch.setattr(account, "_usable", lambda *a: ({}, {}))
    through = date.fromisoformat(END)
    prior = r.SINCE - timedelta(days=1)
    early = Obj(verified=prior, apis={"fund_div"})
    snapshot.grants = {r.TS: early}
    watermark.dividends_verified_at = prior
    assert account._coverage(snapshot, watermark, prior, through, [through])[1]["dividend"] == [END]
    assert "dividend" not in account._coverage(snapshot, watermark, r.SINCE, through, [through])[1]


@pytest.mark.parametrize("field", ["old", "future", "wrong_share", "owner", "wrong_code", "clock"])
def test_ineligible_scope_cannot_add_monthly_evidence(monkeypatch, field):
    monkeypatch.setattr(r, "now", lambda: AT)
    monkeypatch.setattr(r, "owner_id", lambda: "user")
    at = {"old": START - timedelta(days=1), "future": AT + timedelta(seconds=1)}.get(field, AT)
    scope = Scope(digest("other" if field == "owner" else "user"), "008888" if field == "wrong_code" else r.CODE,
                  "trial", (START if field == "clock" else at).isoformat())
    available = {}
    r.apply_existing(Obj(symbol="002111.OF" if field == "wrong_share" else SYMBOL), scope, at, DATES, available)
    assert not available


def test_no_grant_calendar_and_received_notice(monkeypatch):
    monkeypatch.setattr(r, "owner_id", lambda: "user")
    monkeypatch.setattr(r, "now", lambda: AT)
    scope = Scope(digest("user"), r.CODE, "trial", AT.isoformat())
    for days, reason in ((DATES, "NO_PERMISSION"), ([END], "CALENDAR_MISSING"), (DATES[::-1], "CALENDAR_MISSING")):
        available = {}
        r.apply_existing(Obj(symbol=SYMBOL, grants={}), scope, AT, days, available)
        assert set(available) == {"_debon_review", "_rating_checks"}
        assert {row["status"] for row in available["_rating_checks"].values()} == {reason}
    d = Obj(ex_date=date(2024, 1, 4), process_status="实施", cash_dividend=1, updated_at=START)
    snap = Obj(dividends=[d])
    good = r._distribution([d], 2, snap, r._dates(DATES), AT)
    assert good["matched"] == good["in_period"] == 1 and good["interval_days"] == 726
    assert good["approved_days"] == 0 and not good["zero_inferred"]
    for events, original in (([], snap), ([d], Obj(dividends=[]))):
        assert r._distribution(events, 1, original, DATES, AT)["status"] == "DIVIDEND_CONFLICT"


@pytest.mark.parametrize("issue", ["time", "pointer", "grant", "none", "missing"])
def test_receipt_version_timing_and_blank_manager_end(tmp_path, monkeypatch, issue):
    monkeypatch.setattr(r, "ROOT", tmp_path)
    api = "fund_manager"
    key = digest([api, SYMBOL, r.FIELDS[api], GRANT.fingerprint, END])
    if issue != "missing":
        save(tmp_path / "monthly" / (key + ".json"),
             dict(identity=key, cutoff=START.isoformat(), pages=[["q", "bad" if issue == "pointer" else "r"]]))
    seen = AT + timedelta(seconds=1) if issue == "time" else AT
    monkeypatch.setattr(r, "Pages", lambda *a: Obj(receipts=[dict(request_sha256="q", receipt_sha256="r",
                                                                 received_at=seen.isoformat())]))
    monkeypatch.setattr(r, "_ts_rows", lambda *a: [dict(ts_code=SYMBOL, ann_date="20200101",
                                                       begin_date="20200101", end_date=" ", name="甲")])
    grant = Obj(apis=set()) if issue == "grant" else GRANT
    if issue == "none":
        actual = r._one(Obj(symbol=SYMBOL), grant, AT, DATES, api)
        assert actual["blank_end"] == 1 and actual["status"] == "TENURE_REVIEW" and not actual["accepted"]
    else:
        with pytest.raises(r.SourceIssue):
            r._one(Obj(symbol=SYMBOL), grant, AT, DATES, api)


def test_daily_actions_are_complete_and_only_missing_pages_collected(tmp_path, monkeypatch):
    scope = Scope(digest("user"), r.CODE, "trial", AT.isoformat())
    checks = dict(manager_history=dict(status="TENURE_REVIEW"), dividend=dict(status="NOT_COLLECTED"))
    seen = {"equity_index": dict(reason="NO_PERMISSION", dates=DATES[-2:], originals=["h"])}
    available = dict(nav=DATES, _debon_review="RECEIPTS_V1", _observations=seen, _rating_checks=checks)
    options = dict(sessions=DATES, available=available, month_end=END)
    jobs = []
    monkeypatch.setattr(pages, "collect", lambda root, at, plan, tasks, *a: jobs.extend(tasks) or {})
    monkeypatch.setattr(stage, "_level_review", lambda *a: pytest.fail("held prices must not be downloaded"))
    for _ in range(2):
        outcome = stage.maintain(scope, options=options, directory=tmp_path, budget=lambda: None, clock=lambda: AT)
        assert outcome["missing_count"] == len(outcome["actions"]) == 24
        assert outcome["actions"]["equity_index"] == "VERIFY_LEVEL_AND_PRECISION"
        assert "REVIEW_FROZEN_COHORT" not in outcome["actions"].values()
        assert jobs == [("dividend", "fund_div", r.CODE)]
        checks["dividend"]["status"] = "DISTRIBUTION_NOTICE_REVIEW"
    del available["_debon_review"]
    old = r.plan_rating(r.CODE, AT.date(), **options)
    assert "contract" not in old["maintenance"]["actions"]


def test_acquisition_refuses_earlier_scope(monkeypatch):
    monkeypatch.setattr(r, "check_storage", lambda: AT)
    monkeypatch.setattr(r, "_holdings", lambda *args: {r.CODE: {}})
    monkeypatch.setattr(r, "owner_id", lambda: "user")
    with pytest.raises(r.SourceIssue, match="WRONG_SCOPE"):
        r.acquire(None, Scope(digest("user"), r.CODE, "test", (AT - timedelta(days=1)).isoformat()))
