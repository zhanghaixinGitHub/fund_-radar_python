"""008888 使用已登记的 2027 年官方日历。派发、资料目录及月评指针均隔离。"""

import json
from contextlib import nullcontext
from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace

import pytest
from app.db import session
from app.repositories import direction_1d as repo
from app.services import fund_008888_document_watch as documents
from app.services import fund_008888_rolling_source as rolling
from app.services import fund_ready_account_rating as rating
from app.services.direction_1d_protocol import calendar
from app.services.fund_008888_daily_scope import trading_day
from app.services.fund_008888_round_view import targets
from app.services.fund_exposure_common import read
from app.services.prediction_window_v2 import window
from app.services.trading_calendar import load_prediction_calendar

from test_fund_008888_document_watch import Fixture
from test_fund_008888_pre_model import check, registration

CODE = "008888"
FUND = dict(fund_code=CODE, fund_name="华夏国证半导体芯片ETF联接C", fund_type="STOCK", status="ACTIVE")


def cutoff(day):
    return datetime.fromisoformat(day + "T00:30:00+08:00")


def test_2027_official_sessions_do_not_replace_earlier_years():
    days = load_prediction_calendar(date(2027, 1, 1)).sessions
    assert len(days) == 243 and days[0] == date(2027, 1, 4) and days[-1] == date(2027, 12, 31)
    assert all(d.weekday() < 5 for d in days)
    assert all(d not in days for d in (date(2027, 6, 9), date(2027, 9, 15), date(2027, 10, 7)))
    sessions, _ = calendar()
    assert tuple(d for d in sessions if d.year == 2026) == load_prediction_calendar(date(2026, 12, 31)).sessions
    assert tuple(d for d in sessions if d.year == 2027) == days


@pytest.mark.parametrize(("day", "close", "expected"), [
    ("2026-12-25", "2026-12-24", ("2026-12-28", "2027-01-04", "2027-01-25", "2027-06-25")),
    ("2026-12-31", "2026-12-30", ("2027-01-04", "2027-01-08", "2027-01-29", "2027-06-30")),
    ("2027-01-04", "2026-12-31", ("2027-01-05", "2027-01-11", "2027-02-01", "2027-07-02")),
    ("2027-01-29", "2027-01-28", ("2027-02-01", "2027-02-15", "2027-03-08", "2027-07-29")),
])
def test_pre_model_check_and_four_targets_use_the_same_calendar(day, close, expected, tmp_path, monkeypatch):
    monkeypatch.setattr(session, "get_engine", lambda: SimpleNamespace(connect=nullcontext))
    monkeypatch.setattr(repo, "profiles", lambda _, codes: [FUND] if codes == [CODE] else [])
    at = cutoff(day)
    wake = at - timedelta(minutes=2)
    registration(tmp_path, wake)
    assert check(tmp_path, wake.astimezone(UTC)) is None
    assert read(tmp_path / "gate" / (day + ".json"))["decision"] == "ALLOW"
    planning = window(at)
    assert planning["base_nav_date"] == day and trading_day(planning, at) == close
    periods = targets(at, planning)
    assert tuple(r["target"] for r in periods.values()) == expected
    assert all("预计" not in r["basis"] for r in periods.values())


@pytest.mark.parametrize("day", ["2027-01-01", "2027-01-02", "2027-01-03", "2027-02-08", "2027-05-08"])
def test_holiday_keeps_background_catalog_independent(day, tmp_path, monkeypatch):
    at = cutoff(day)
    registration(tmp_path, at)
    assert check(tmp_path, at)["continue"] is False
    assert read(tmp_path / "gate" / (day + ".json"))["status"] == "NON_TRADING_DAY"
    background = Fixture(tmp_path / "catalog")
    background.rows.clear()
    background.at = at.replace(hour=7)
    monkeypatch.setattr(documents, "HOME", background.root)
    assert background.run()["status"] == "CHECKED"
    assert len(background.scans[0][1]) == 16 and background.daily()["as_of"].startswith(day)


def test_january_rolling_window_ends_at_last_december_close(monkeypatch):
    symbols = [f"60000{i}.SH" for i in range(10)]
    reports = {"008888": {"published_on": "2026-10-28"}, "159995": {"published_on": "2026-10-29"}}
    book = dict(reports=reports, top10=[dict(code=s, combined_pct="1") for s in symbols])
    monkeypatch.setattr(rolling.chip.documents, "active_book", lambda _: book)
    monkeypatch.setattr(rolling.chip, "_book_roster", lambda *_: dict(reports=reports, symbols=["159995.SZ", *symbols]))
    monkeypatch.setattr(rolling.chip, "_owner", lambda: "test")
    monkeypatch.setattr(rolling, "grant_at", lambda _: {})
    assert rolling.context(cutoff("2027-01-04"))["days"] == [
        "2026-12-24", "2026-12-25", "2026-12-28", "2026-12-29", "2026-12-30", "2026-12-31"
    ]


def test_january_rejects_previous_month_and_late_dossier(tmp_path, monkeypatch):
    monkeypatch.setattr(rating, "archive_root", lambda: tmp_path)
    pointer = tmp_path / "pipeline/updates/008888.json"
    pointer.parent.mkdir(parents=True)
    item = dict(fund_code=CODE, as_of_date="2026-11-30", dossier={"version": "old"})
    pointer.write_text(json.dumps(item), encoding="utf-8")
    at = cutoff("2027-01-04")
    monkeypatch.setattr(rating, "raw_input", lambda *_a, **_kw: pytest.fail("跨月不得读取旧月原件"))
    assert rating.dossier(CODE, at) == (None, None)
    item.update(as_of_date="2026-12-31", dossier={"version": "new"})
    pointer.write_text(json.dumps(item), encoding="utf-8")
    record = dict(as_of=item["as_of_date"], bundle=dict(verified_at=(at + timedelta(seconds=1)).isoformat()))
    monkeypatch.setattr(rating, "raw_input", lambda *_a, **_kw: record)
    with pytest.raises(ValueError, match="READY_DOSSIER_VERSION"):
        rating.dossier(CODE, at)
    record["bundle"]["verified_at"] = at.isoformat()
    assert rating.dossier(CODE, at) == (item["dossier"], record)
