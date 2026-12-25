"""收盘巡检的时间、身份、并发、断点和历史截止边界。"""

import json
from datetime import date, datetime, timedelta
from types import SimpleNamespace

import pytest
from app.commands import fund_close_recovery as cli
from app.services import fund_close_recovery as c
from app.services.simulation_recovery import Busy, StorageStop

FRI = date(2026, 12, 18)
OPEN, END = c.bounds(FRI)
MON = FRI + timedelta(days=3)


@pytest.fixture
def env(monkeypatch, tmp_path):
    t = SimpleNamespace(at=OPEN, owner="a", held=True, calls=[], missed={}, result={}, seen=[])
    sessions = tuple(d for i in range(-5, 24) if (d := FRI + timedelta(days=i)).weekday() < 5)
    monkeypatch.setattr(c, "calendar", lambda: (sessions, "test"))
    monkeypatch.setattr(c, "now", lambda: t.at)
    monkeypatch.setattr(c, "_position", lambda: (t.owner, t.held))
    monkeypatch.setattr(c, "check_storage", lambda: None)
    monkeypatch.setattr(c, "review", lambda *args: dict(pending=["report"], inputs_hash="test"))

    def fetch(code, *, period):
        assert code == c.CODE and period in {x.isoformat() for x in sessions}
        start, end = c.bounds(date.fromisoformat(period))
        assert start <= t.at < end
        t.calls.append(period)
        return t.result

    def verify(day, at):
        t.seen.append(day)
        absent = t.missed.get(day, {})
        return dict(missing=absent, receipts={s: c.digest([s, day.isoformat()]) for s in c.EXPECTED if s not in absent})

    monkeypatch.setattr(c.sources, "prefetch_trial_close", fetch)
    monkeypatch.setattr(c.sources, "prefetch_exchange", lambda code, *, period, budget: fetch(code, period=period))
    monkeypatch.setattr(c, "_public", lambda: SimpleNamespace(prefetch=lambda period, *, guard: {}))
    monkeypatch.setattr(c, "_audit", verify)
    t.run = lambda: c.cycle(tmp_path)
    t.record = lambda day=FRI: c.read(c._day_path(tmp_path, day))
    t.root = tmp_path
    return t


def test_open_startup_reboot_no_duplicate_and_weekend(env):
    env.at -= timedelta(seconds=1)
    assert env.run()["next_check_at"] == OPEN.isoformat() and not env.calls
    env.at = OPEN
    assert env.run()["observed"] == 14
    first = env.record()
    env.at = END - timedelta(seconds=30)
    assert env.run()["status"] == "COMPLETE"
    assert env.record() == first and env.calls == [str(FRI)]
    env.at = END
    assert env.run()["audited"] == [str(FRI)]
    env.at = OPEN + timedelta(days=1)
    assert env.run()["status"] == "OUTSIDE_WINDOW" and len(env.calls) == 1
    env.at = c.bounds(MON)[0]
    assert env.run()["status"] == "COMPLETE" and env.calls[-1] == str(MON)


@pytest.mark.parametrize("when", [OPEN, END - timedelta(minutes=18), END - timedelta(seconds=1)])
def test_first_login_within_original_window(env, when):
    env.at = when
    assert env.run()["observed"] == 14 and env.calls == [str(FRI)]


@pytest.mark.parametrize("section", ["indices", "exchange", "outer"])
def test_partial_then_restart_waits_for_real_retry(env, section):
    due = OPEN + timedelta(minutes=60, seconds=15)
    row = dict(status="EMPTY", attempts=1, retry_at=due.isoformat())
    env.result = {"indices": dict(items=[row])} if section == "indices" else (
        {"exchange": dict(rows={"s": row})} if section == "exchange" else row)
    env.missed[FRI] = {c.EXPECTED[-1]: "EMPTY"}
    one = env.run()
    assert one["observed"] == 13 and one["next_check_at"] == due.isoformat() and not one["notify"]
    env.at = due - timedelta(microseconds=1)
    assert env.run()["status"] == "WAITING_RETRY" and len(env.calls) == 1
    env.at = due
    env.missed.clear()
    env.result = {}
    assert env.run()["status"] == "COMPLETE" and len(env.calls) == 2


def test_miss_only_alerts_once_and_never_collects_late(env):
    env.at = OPEN - timedelta(hours=2)
    env.run()
    env.at = END
    env.missed[FRI] = {k: "MISSING" for k in c.EXPECTED}
    late = env.run()
    assert late["notify"] and late["last_gap"]["day"] == str(FRI)
    assert env.record()["status"] == "MISSED" and env.record()["observed"] == 0
    assert not env.run()["notify"] and not env.calls


def test_first_window_late_only_future_no_old_appointment(env):
    env.at = END + timedelta(minutes=5)
    assert env.run()["audited"] == [] and not env.calls


def test_long_shutdown_checks_every_due_day_in_pages_live_first(env):
    env.at -= timedelta(hours=1)
    env.run()
    env.at = OPEN + timedelta(days=11)
    env.missed[MON] = {"980017.SZ": "MISSING"}
    out = env.run()
    assert env.seen[0] == env.at.date() and out["notify"] and len(out["audited"]) == 3
    more = out["audited"]
    for _ in range(3):
        env.at += timedelta(minutes=5)
        more += env.run()["audited"]
    assert more == [str(d) for d in c.calendar()[0] if FRI <= d < env.at.date()]
    assert len(env.calls) == 1
    assert env.record(MON)["status"] == "MISSED" and env.record(MON)["observed"] == 13


def test_inactive_position_skip_then_recheck_and_bound_owner(env):
    env.held = False
    assert env.run()["status"] == "NO_POSITION" and not env.calls
    env.held = True
    assert env.run()["observed"] == 14
    env.owner = "other"
    with pytest.raises(ValueError, match="ACCOUNT_CHANGED"):
        env.run()
    assert len(env.calls) == 1


def test_offline_position_cannot_exonerate_miss(env):
    env.at = OPEN - timedelta(hours=1)
    env.run()
    env.held = False
    env.at = END
    assert env.run()["notify"] and env.record()["status"] == "UNKNOWN_POSITION"


def test_review_and_late_alert_no_invented_observations(env):
    env.missed[FRI] = {"980017.SZ": "NETWORK_ERROR"}
    env.result = dict(reason="INDEX_RECEIPTS", retry_at=(END + timedelta(seconds=1)).isoformat())
    assert env.run()["notify"] and env.record()["status"] == "REVIEW"
    assert not env.run()["notify"]
    env.at = END
    assert env.run()["notify"] and env.record()["status"] == "MISSED"
    assert not env.run()["notify"]


def test_corruption_scope_or_clock_fail_closed(env):
    env.run()
    env.at -= timedelta(seconds=1)
    with pytest.raises(ValueError, match="CLOCK"):
        env.run()
    env.at = OPEN
    path = c._day_path(env.root, FRI)
    path.write_text('{"payload": {}, "hash": "invalid"}')
    with pytest.raises(ValueError, match="HASH"):
        env.run()
    assert len(env.calls) == 1


def test_no_storage_or_permission_bypass(env, monkeypatch):
    def stop():
        raise StorageStop

    monkeypatch.setattr(c, "check_storage", stop)
    with pytest.raises(StorageStop):
        env.run()
    assert not env.calls and not list(env.root.iterdir())


def test_prior_complete_anchor_survives_two_failed_reads(env, monkeypatch):
    assert env.run()["observed"] == 14
    first = env.record()["receipt_set"]
    env.missed[FRI] = {"980017.SZ": "MISSING"}
    for _ in range(2):
        assert env.run()["status"] == "REVIEW"
        assert env.record()["first_receipt_set"] == first and len(env.calls) == 1
    altered = {s: c.digest(["new", s]) for s in c.EXPECTED}
    monkeypatch.setattr(c, "_audit", lambda day, at: dict(receipts=altered, missing={}))
    assert env.run()["status"] == "REVIEW"
    assert env.record()["reason"] == "RECEIPTS_CHANGED" and len(env.calls) == 1


def test_subsequent_loss_is_not_a_missed_collection(env):
    assert env.run()["status"] == "COMPLETE"
    first = env.record()["receipt_set"]
    env.at = END + timedelta(seconds=3)
    env.missed[FRI] = {"980017.SZ": "MISSING"}
    result = env.run()
    assert result["notify"] and result["last_gap"]["status"] == "REVIEW"
    assert env.record()["first_receipt_set"] == first and len(env.calls) == 1


def test_no_double_cycle(env):
    with c._lock(env.root), pytest.raises(Busy):
        env.run()
    assert not env.calls


def test_missing_calendar_fails_closed(env):
    env.at = OPEN + timedelta(days=60)
    with pytest.raises(ValueError, match="CALENDAR"):
        env.run()
    assert not env.calls


def test_final_confirmed_session_is_not_lost_at_year_end(env, monkeypatch):
    from app.services import fund_ready_sources_receipts as receipts
    last = date(2026, 12, 31)
    for mod in (c, receipts):
        monkeypatch.setattr(mod, "calendar", lambda: ((last,), "end"))
    env.at = c.bounds(last)[1] - timedelta(minutes=1)
    assert receipts.required_session(env.at) == str(last)
    assert env.run()["observed"] == 14
    env.at += timedelta(minutes=1)
    assert env.run()["audited"] == [str(last)] and env.calls == [str(last)]
    env.at = env.at.replace(hour=17)
    with pytest.raises(ValueError):
        receipts.required_session(env.at)
    with pytest.raises(ValueError, match="CALENDAR"):
        env.run()
    assert len(env.calls) == 1


def test_audit_filters_out_of_window_and_duplicates(monkeypatch):
    from app.commands import fund_008888_trial as trial
    idx = {s: dict(status="OBSERVED", received_at=OPEN.isoformat(), receipt=s) for s in c.EXPECTED[:3]}
    ex = {s: dict(status="OBSERVED", received_at=OPEN.isoformat(), receipt=s) for s in c.EXPECTED[3:]}
    grants = dict(index_daily="1", daily="1", fund_daily="1")
    monkeypatch.setattr(trial, "_indices", lambda d, at: dict(period=d, rows=idx, grants=grants))
    monkeypatch.setattr(c.exchange, "run", lambda d: dict(period=d, cutoff=END.isoformat(), network_requests=0,
                                                          rows=ex))
    idx[c.EXPECTED[0]]["received_at"] = END.isoformat()
    assert len(c._audit(FRI, END)["receipts"]) == 13
    ex[c.EXPECTED[-1]]["receipt"] = c.EXPECTED[1]
    with pytest.raises(ValueError, match="DUPLICATE"):
        c._audit(FRI, END)


@pytest.mark.parametrize("failure,exit_code", [(Busy, 0), (StorageStop, 3), (OSError, 3), (ValueError, 2)])
def test_cli_one_line_no_error_text(monkeypatch, capsys, failure, exit_code):
    def fail():
        raise failure("secret")

    monkeypatch.setattr(cli, "cycle", fail)
    assert cli.main(["--run", "--fund-code", c.CODE]) == exit_code
    raw = capsys.readouterr().out
    assert len(raw.splitlines()) == 1 and "secret" not in raw and json.loads(raw)["next_check_at"]


def test_cycle_uses_exact_scope(env):
    assert len(c.EXPECTED) == len(set(c.EXPECTED)) == 14
    assert c.EXPECTED[:3] == ("000300.SH", "000905.SH", "980017.SZ")
    assert c.EXPECTED[3] == "159995.SZ"
    assert datetime.fromisoformat(env.run()["next_check_at"]) == END - timedelta(minutes=45)


def test_only_paid_rows_remain_review_without_retry_and_rating_runs(env):
    env.missed[FRI] = dict.fromkeys(c.EXPECTED[:4], "PAID_API_DISABLED")
    first = env.run()
    assert first["status"] == "REVIEW" and first["observed"] == 10
    assert env.record()["retry_at"] is None and first["next_check_at"] == END.isoformat()
    assert c.read(env.root / "state.json")["rating"]["status"] == "CHECKED"
    env.at += timedelta(minutes=30)
    assert env.run()["status"] == "REVIEW" and env.calls == [str(FRI)]
    env.at = END
    env.missed[FRI] = dict.fromkeys(c.EXPECTED[:4], "MISSING")
    assert env.run()["last_gap"]["status"] == "MISSED"
    assert set(env.record()["missing"].values()) == {"PAID_API_DISABLED"}


def test_quota_before_wire_does_not_hide_any_missing_stock_or_retry_before_midnight(env):
    env.missed[FRI] = dict.fromkeys(c.EXPECTED[4:], "MISSING")
    env.result = {"exchange": {"stopped": "FREE_DAILY_LIMIT"}}
    first = env.run()
    assert first["next_check_at"] == END.replace(minute=0).isoformat()
    assert env.record()["missing"] == dict.fromkeys(c.EXPECTED[4:], "FREE_DAILY_LIMIT")
    env.at = END.replace(minute=0) - timedelta(seconds=1)
    assert env.run()["status"] == "WAITING_RETRY" and env.calls == [str(FRI)]


def test_audit_never_counts_observed_paid_rows_without_a_current_grant(monkeypatch):
    from app.commands import fund_008888_trial as trial

    idx = {s: dict(status="REVIEW_REQUIRED") for s in c.EXPECTED[:3]}
    ex = {s: dict(status="OBSERVED", received_at=OPEN.isoformat(), receipt=s) for s in c.EXPECTED[3:]}
    grants = dict(index_daily=None, daily="daily-grant", fund_daily=None)
    monkeypatch.setattr(trial, "_indices", lambda d, at: dict(period=d, rows=idx, grants=grants))
    monkeypatch.setattr(c.exchange, "symbols_at", lambda _: c.EXPECTED[3:])
    monkeypatch.setattr(c.exchange, "run", lambda d: dict(period=d, cutoff=END.isoformat(), network_requests=0,
                                                          rows=ex))
    with pytest.raises(ValueError, match="CLOSE_BINDING"):
        c._audit(FRI, OPEN)
    ex[c.exchange.TARGET] = dict(status="NO_PERMISSION")
    result = c._audit(FRI, OPEN)
    assert list(result["receipts"]) == list(c.EXPECTED[4:])
    assert result["missing"] == dict.fromkeys(c.EXPECTED[:4], "PAID_API_DISABLED")


def test_rating_error_does_not_cause_new_download_and_notifies_once(env, monkeypatch):
    def broken(*args):
        raise ValueError("BROKEN_RATING")

    monkeypatch.setattr(c, "review", broken)
    first = env.run()
    assert first["notify"] and first["status"] == "COMPLETE" and first["observed"] == 14
    assert not env.run()["notify"] and len(env.calls) == 1
    monkeypatch.setattr(c, "review", lambda *args: dict(pending=[], inputs_hash="ok"))
    assert not env.run()["notify"]
    assert c.read(env.root / "state.json")["rating"] == dict(status="CHECKED", pending=0, version="ok")


def test_index_failure_propagates_retry_before_exchange(monkeypatch):
    from app.commands import fund_ready_sources as src

    due = OPEN + timedelta(minutes=13)
    monkeypatch.setattr(src, "now", lambda: OPEN)
    monkeypatch.setattr(src, "owner_id", lambda: "owner")
    monkeypatch.setattr(src, "_holdings", lambda owner, code: {code: True})
    monkeypatch.setattr(src, "prefetch_held", lambda **kw: dict(
        status="PENDING", reason="RATE_LIMITED", items=[], retry_at=due.isoformat()))
    monkeypatch.setattr(src, "prefetch_exchange", lambda *a, **kw: pytest.fail())
    result = src.prefetch_trial_close(c.CODE, period=FRI.isoformat())
    assert result["retry_at"] == due.isoformat()
    assert c._retry(result, OPEN, END) == due
