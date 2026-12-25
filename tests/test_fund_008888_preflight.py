"""只在临时目录测试收盘后的只读预检和新四项的独立首收。"""

import json
from contextlib import nullcontext
from datetime import UTC, date, timedelta
from types import SimpleNamespace

import pytest
from app.commands import fund_close_recovery as command
from app.services import fund_008888_preflight as p
from app.services import fund_008888_rolling_recovery as rolling
from app.services import fund_close_recovery as close
from app.services.fund_exposure_common import read
from app.services.simulation_recovery import StorageStop

DAY = date(2026, 12, 24)
OPEN, LIMIT = close.bounds(DAY)
OWNER = close.digest("owner")


@pytest.fixture
def case(tmp_path, monkeypatch):
    test = SimpleNamespace(at=OPEN, root=tmp_path, versions=[], calls=[], held=True, grants=set(close.PUBLIC))
    test.public = {s: dict(status="VERIFIED", source_code=close.PUBLIC_SOURCES[s][0], receipt=close.digest(s),
                          received_at=OPEN.isoformat()) for s in close.PUBLIC}
    test.stocks = {s: dict(status="OBSERVED", receipt=close.digest(["TS", s]), received_at=OPEN.isoformat())
                   for s in close.EXPECTED[3:]}
    public = SimpleNamespace(audit=lambda day, *, at: test.public,
                             authorization=lambda s, *, at: s in test.grants,
                             prefetch=lambda *args, **kwargs: pytest.fail("预检不取件"))
    monkeypatch.setattr(close, "_public", lambda: public)
    monkeypatch.setattr(close, "now", lambda: test.at)
    monkeypatch.setattr(close, "_position", lambda: (OWNER, test.held))
    monkeypatch.setattr(p, "_ledger", lambda *a: dict(nav_date="2026-12-23", issue=None))
    monkeypatch.setattr(close.exchange, "run", lambda day: dict(
        period=day, cutoff=close.bounds(date.fromisoformat(day))[1].isoformat(),
        network_requests=0, rows=test.stocks))
    monkeypatch.setattr(close.exchange, "symbols_at", lambda _: close.EXPECTED[3:])
    monkeypatch.setattr(close.exchange, "_roster", lambda _: dict(symbols=close.EXPECTED[3:]))
    monkeypatch.setattr(close.sources, "prefetch_trial_close", lambda *a, **kw: pytest.fail("不查旧指数"))
    monkeypatch.setattr(close.sources, "prefetch_exchange", lambda *a, **kw: pytest.fail("预检不取件"))
    monkeypatch.setattr(p, "check_storage", lambda: None)
    monkeypatch.setattr(p, "now", lambda: test.at)
    monkeypatch.setattr(p, "verify_running_services", lambda: test.versions.append(test.at) or dict(
        python=close.digest("py"), java=close.digest("java")))
    monkeypatch.setattr(p, "_market", lambda *a: dict(
        nav=dict(status="MISSING"), dividends=dict(status="NOT_DUE"),
        tushare=dict(daily=True, fund_nav=False, fund_div=False)))
    test.inspect = lambda: p.inspect(test.at, root=tmp_path)
    test.report = lambda: dict(status="COMPLETE", notify=False, message="收盘正常", observed=14,
                               next_check_at=LIMIT.isoformat())
    return test


def test_dividend_hold_only_blocks_account_acceptance(case, monkeypatch):
    monkeypatch.setattr(p, "_ledger", lambda *a: dict(nav_date="2026-12-23", issue="POSITION_DIVIDEND_PENDING"))
    report = case.inspect()
    assert report["status"] == "PENDING_CUTOFF" and not report["blockers"]
    assert report["ledger"]["nav_date"] == "2026-12-23"
    assert report["advice_blockers"] == ["POSITION_DIVIDEND_PENDING"]
    result = case.report()
    p.after_close(result, case.at, root=case.root)
    assert result["notify"] and "分红待核" in result["message"]
    assert result["preflight"]["advice_blockers"] == report["advice_blockers"]
    repeat = case.report()
    p.after_close(repeat, case.at, root=case.root)
    assert not repeat["notify"]
    monkeypatch.setattr(p, "_ledger", lambda *a: dict(nav_date="2026-12-24", issue=None))
    case.at = LIMIT - timedelta(minutes=9)
    new = case.report()
    p.after_close(new, case.at, root=case.root)
    assert not new["preflight"]["advice_blockers"]


def test_preflight_does_not_export_account_errors(case, monkeypatch):
    def fail(*args):
        raise ValueError("private balance")
    monkeypatch.setattr(p, "_ledger", fail)
    report = case.inspect()
    assert report["advice_blockers"] == ["POSITION_UNVERIFIED"]
    assert "private balance" not in json.dumps(report)


def test_daytime_does_not_invent_closing_quotes_or_change_checks(case, monkeypatch):
    case.at -= timedelta(seconds=1)
    monkeypatch.setattr(close, "_audit", lambda *a: pytest.fail("尚未到取件时间"))
    report = case.inspect()
    assert report["cutoff"] == LIMIT.isoformat() and report["quotes"]["status"] == "NOT_DUE"
    assert report["status"] == "PENDING_CUTOFF" and not report["formal"]
    assert report["change_check"] == dict(status="NOT_DUE", due_at=LIMIT.isoformat())
    assert set(report["gaps"]) == {"NAV_ACCESS_REQUIRED", "DIVIDEND_ACCESS_REQUIRED", "NAV_MISSING"}
    assert not list(case.root.iterdir())


def test_publisher_delay_is_unavailable_but_not_a_conflict(case):
    case.public["980017.SZ"].update(status="MISSING", reason="NOT_PUBLISHED")
    result = case.inspect()
    assert result["status"] == "BLOCKED" and result["blockers"] == ["REFERENCE_PUBLICATION_PENDING"]
    assert result["quotes"]["missing"] == {"980017.SZ": "NOT_PUBLISHED"}
    assert len(result["quotes"]["receipts"]) == 13


def test_independent_authorizations_and_no_old_etf_fallback(case):
    case.grants.remove("980017.SZ")
    case.public[close.exchange.TARGET]["status"] = "MISSING"
    data = case.inspect()
    assert data["quotes"]["missing"] == {"980017.SZ": "ACCESS_REQUIRED", "159995.SZ": "MISSING"}
    assert data["blockers"] == ["REFERENCE_ACCESS_REQUIRED", "REFERENCE_RECEIPT_MISSING"]
    assert len(data["quotes"]["receipts"]) == 12 and data["status"] == "BLOCKED"
    assert data["quotes"]["receipts"]["000300.SH"] == close.digest("000300.SH")
    assert data["public_access"]["000905.SH"] and not data["public_access"]["980017.SZ"]


@pytest.mark.parametrize("status", ["ACCESS_REQUIRED", "MISSING", "LATE", "CONFLICT", "UNAVAILABLE", "NOT_DUE"])
def test_public_four_status_never_uses_the_ts_receipt(case, status):
    symbol = close.exchange.TARGET
    case.public[symbol]["status"] = status
    result = close._audit(DAY, OPEN)
    assert result["missing"] == {symbol: status} and symbol not in result["receipts"]


def test_first_receipt_timing_duplicate_anchor_and_current_roster(case, monkeypatch):
    case.public["980017.SZ"]["source_code"] = "CSINDEX"
    with pytest.raises(ValueError, match="CLOSE_SOURCE"):
        close._audit(DAY, LIMIT)
    case.public["980017.SZ"]["source_code"] = "CNINDEX"
    case.public["980017.SZ"]["received_at"] = LIMIT.isoformat()
    assert close._audit(DAY, LIMIT)["missing"] == {"980017.SZ": "OUTSIDE_RECEIPT_WINDOW"}
    case.public["980017.SZ"]["received_at"] = OPEN.isoformat()
    case.public["980017.SZ"]["receipt"] = close.digest("000905.SH")
    with pytest.raises(ValueError, match="CLOSE_DUPLICATE"):
        close._audit(DAY, LIMIT)
    case.public["980017.SZ"]["receipt"] = close.digest("980017.SZ")
    assert len(case.inspect()["quotes"]["receipts"]) == 14
    monkeypatch.setattr(close, "_prior", lambda *a: dict(owner_hash=OWNER, first_receipt_set="invalid"))
    assert case.inspect()["blockers"] == ["QUOTE_EVIDENCE_UNVERIFIED"]
    monkeypatch.setattr(close, "_prior", lambda *a: {})
    monkeypatch.setattr(close.exchange, "_roster", lambda _: dict(symbols=[*close.EXPECTED[3:-1], "600111.SH"]))
    assert case.inspect()["blockers"] == ["QUOTE_EVIDENCE_UNVERIFIED"]


def test_midnight_weekend_next_session_and_unknown_calendar(case, monkeypatch):
    case.at = (LIMIT - timedelta(seconds=1)).astimezone(UTC)
    assert case.inspect()["cutoff"] == LIMIT.isoformat()
    case.at = LIMIT
    assert case.inspect()["status"] == "NON_TRADING_DAY"
    case.at = LIMIT + timedelta(days=2)
    result = case.inspect()
    assert result["cutoff"].startswith("2026-12-28") and result["quotes"]["trade_date"] == "2026-12-25"
    assert result["quotes"]["first_cutoff"].startswith("2026-12-26")
    monkeypatch.setattr(p, "research_day", lambda _: ("CALENDAR_UNAVAILABLE", None))
    assert case.inspect()["blockers"] == ["CALENDAR_UNAVAILABLE"]
    assert len(case.versions) == 2


def test_invalid_position_and_version_do_not_expose_secrets(case, monkeypatch):
    case.held = False
    assert case.inspect()["status"] == "NO_POSITION" and not case.versions
    case.held = True
    for reason, expected in [("DAILY_START_PYTHON_VERSION_MISMATCH", "DAILY_START_PYTHON_VERSION_MISMATCH"),
                             ("credential detail", "SERVICE_UNVERIFIED")]:
        def fail(msg=reason):
            raise ValueError(msg)
        monkeypatch.setattr(p, "verify_running_services", fail)
        report = case.inspect()
        assert report["blockers"] == [expected] and "credential" not in json.dumps(report)
        assert len(report["quotes"]["receipts"]) == 14


def test_nav_coverage_and_dividend_watermark_are_not_round_verification(monkeypatch):
    days = [d for d in p.calendar()[0] if d <= DAY][-6:]
    grant = SimpleNamespace(apis=["daily", "fund_nav", "fund_div"], verified=OPEN - timedelta(days=20), retention=365)
    rows = [(SimpleNamespace(nav_date=d, created_at=OPEN - timedelta(hours=1), updated_at=OPEN,
                            ann_date=d, source_published_at=OPEN, unit_nav=1, accumulated_nav=1), p.nav.TS)
            for d in days]
    rows[-1][0].updated_at = OPEN + timedelta(hours=6)
    snapshot = p.nav.Snapshot("008888.OF", {p.nav.TS: grant}, {}, rows, (), DAY)
    mark = SimpleNamespace(status="SUCCEEDED", dividends_verified_at=OPEN)
    monkeypatch.setattr(p, "_session", lambda: nullcontext(SimpleNamespace(get=lambda *a: mark)))
    monkeypatch.setattr(p.nav, "_snapshot", lambda *a: snapshot)
    first = p._market(DAY, OPEN, LIMIT)
    assert first["nav"]["verified"] == 5 and first["nav"]["status"] == "NOT_DUE"
    assert first["dividends"]["status"] == "NOT_DUE" and first["dividends"]["last_sync"] == OPEN.isoformat()
    assert first["tushare"] == dict(daily=True, fund_nav=False, fund_div=False)
    assert p._market(DAY, OPEN.replace(hour=22, minute=15), LIMIT)["nav"]["status"] == "MISSING"
    assert p._market(DAY, OPEN.replace(hour=23), LIMIT)["nav"]["status"] == "LOCAL_EVIDENCE"


def test_report_keeps_original_status_deduplicates_and_retains_slots(case):
    case.public["980017.SZ"]["status"] = "MISSING"
    result = case.report()
    p.after_close(result, case.at, root=case.root)
    assert result["status"] == "COMPLETE" and result["notify"] and result["preflight"]["status"] == "BLOCKED"
    path = case.root / "preflight/2026-12-25.json"
    saved = path.read_bytes()
    case.at += timedelta(minutes=5)
    again = case.report()
    p.after_close(again, case.at, root=case.root)
    assert not again["notify"] and path.read_bytes() == saved and len(case.versions) == 1
    case.at = LIMIT - timedelta(minutes=10)
    final = case.report()
    p.after_close(final, case.at, root=case.root)
    assert not final["notify"] and len(case.versions) == 2 and len(read(path)["checks"]) == 2
    assert final["next_check_at"] == LIMIT.isoformat()


def test_preflight_rechecks_when_personal_access_changes_within_slot(case):
    case.at -= timedelta(minutes=5)
    case.grants.clear()
    result = case.report()
    p.after_close(result, case.at, root=case.root)
    assert "REFERENCE_ACCESS_REQUIRED" in result["preflight"]["blockers"]
    case.grants.update(close.PUBLIC)
    case.at += timedelta(seconds=20)
    p.after_close(result, case.at, root=case.root)
    assert result["preflight"]["status"] == "PENDING_CUTOFF"
    assert len(case.versions) == 2


def test_original_budget_and_storage_fail_closed(case, monkeypatch):
    result = case.report()
    p.after_close(result, case.at - timedelta(seconds=40), root=case.root)
    assert result["preflight"]["status"] == "DEFERRED" and not case.versions
    assert result["next_check_at"] == (case.at + timedelta(minutes=5)).isoformat()

    def stop():
        raise StorageStop

    monkeypatch.setattr(p, "check_storage", stop)
    with pytest.raises(StorageStop):
        p.after_close(result, case.at, root=case.root)
    assert not list(case.root.rglob("*.json"))


def test_original_cli_orders_checks_after_unlock(case, monkeypatch, capsys):
    monkeypatch.setattr(command, "now", lambda: case.at)
    monkeypatch.setattr(command, "cycle", lambda: case.calls.append("close") or case.report())
    monkeypatch.setattr(rolling, "after_close", lambda *a: case.calls.append("rolling"))
    monkeypatch.setattr(p, "after_close", lambda *a: case.calls.append("preflight"))
    assert command.main(["--run", "--fund-code", "008888"]) == 0
    assert case.calls == ["close", "rolling", "preflight"]
    assert json.loads(capsys.readouterr().out)["status"] == "COMPLETE"


def test_free_prefetch_in_window_once_credit_limit_does_not_stop_independent_sources(case, monkeypatch):
    due = OPEN + timedelta(minutes=10)
    case.stocks[close.EXPECTED[-1]]["status"] = "MISSING"
    case.public["980017.SZ"]["status"] = "MISSING"

    def fetch(code, *, period, budget):
        budget()
        assert code == close.CODE and period == str(DAY)
        case.calls.append("stocks")
        return dict(stopped="FREE_DAILY_LIMIT")

    def public(day, *, guard):
        guard()
        assert day == str(DAY)
        case.calls.append("public")
        return dict(retry_at=due.isoformat())

    monkeypatch.setattr(close.sources, "prefetch_exchange", fetch)
    monkeypatch.setattr(close._public(), "prefetch", public)
    row = close._check(DAY, {}, OPEN, OWNER, True)
    assert row["retry_at"] == due.isoformat() and case.calls == ["stocks", "public"]
    case.at = due
    case.public["980017.SZ"]["status"] = "VERIFIED"
    again = close._check(DAY, row, due, OWNER, True)
    assert case.calls == ["stocks", "public", "public"]
    assert again["retry_at"] == LIMIT.replace(minute=0).isoformat()
    case.at = LIMIT
    assert close._check(DAY, again, LIMIT, OWNER, True)["status"] == "MISSED"
    assert len(case.calls) == 3


def test_only_access_gaps_do_not_retry_and_legacy_disabled_does_not_hide_new_sources(case, monkeypatch):
    def public(day, *, guard):
        guard()
        case.calls.append(day)
        return dict(retry_at=None)

    monkeypatch.setattr(close._public(), "prefetch", public)
    case.public["980017.SZ"]["status"] = "ACCESS_REQUIRED"
    case.grants.remove("980017.SZ")
    prior = dict(status="REVIEW", observed=13, trade_date=str(DAY),
                 missing={"980017.SZ": "PAID_API_DISABLED"}, owner_hash=OWNER)
    row = close._check(DAY, prior, OPEN, OWNER, True)
    assert row["reason"] == "ACCESS_REQUIRED" and close._next(OPEN, DAY, row) == LIMIT - timedelta(minutes=45)
    assert close._check(DAY, row, OPEN, OWNER, True)["reason"] == "ACCESS_REQUIRED"
    assert case.calls == [str(DAY)]
    case.at = LIMIT - timedelta(minutes=10)
    case.grants.add("980017.SZ")
    case.public["980017.SZ"]["status"] = "VERIFIED"
    assert close._check(DAY, row, case.at, OWNER, True)["status"] == "COMPLETE"
    assert case.calls == [str(DAY), str(DAY)]
