"""本地隔离验证。无外部请求、实际账本和通知。"""

import json
import os
from contextlib import nullcontext
from datetime import datetime, timedelta
from unittest.mock import Mock

import pytest
from app.commands import simulation_recovery as command
from app.services import simulation_recovery as worker

AT = datetime(2026, 12, 18, 10, 0, tzinfo=worker.ZONE)
OWNER = worker.digest("fixture")


def ledger(at=AT):
    return dict(owner_hash=OWNER, codes=["002112", "008888"], as_of=at.isoformat(), history_start="2026-11-19",
                plans=[], alerts=[], settlement_job=dict(status="SUCCEEDED", attempted_at=at.isoformat()),
                pending_orders=[dict(fund_code="008888", trade_date="2026-12-16", count=1),
                                dict(fund_code="008888", trade_date="2026-12-18", count=1)],
                counts=dict(ordered_today=1, skipped_today=0, due=0, missed_today=0, missed=0, pending=2, expired=0))


@pytest.fixture
def system(monkeypatch, tmp_path):
    clock = [AT]
    calls = []
    monkeypatch.delenv("FUND_RECOVERY_LOGON", raising=False)
    monkeypatch.setattr(worker, "check_storage", lambda root: clock[0])
    monkeypatch.setattr(worker, "now", lambda: clock[0])
    monkeypatch.setattr(worker, "_owner", lambda: "fixture")
    monkeypatch.setattr(worker, "read_ledger", ledger)
    if os.name != "nt":
        monkeypatch.setattr(worker, "_lock", lambda _: nullcontext())

    def sync(code, at, *, budget, required_dates):
        budget()
        calls.append((code, required_dates))
        return dict(fund_code=code, status="PARTIAL", nav_status="SUCCEEDED", dividend_status="EMPTY_UNRESOLVED",
                    written_dates=["2026-12-17"], read_back_dates=["2026-12-16", "2026-12-17"],
                    latest_nav_date="2026-12-17", network_requests=2)

    return clock, calls, sync


def test_first_login_missed_slots_then_no_duplicate_on_restart(system, tmp_path):
    clock, calls, sync = system
    notice = Mock()
    summary = worker.run_cycle(tmp_path, sync=sync, notify=notice)
    assert calls == [("002112", []), ("008888", ["2026-12-16"])]
    assert summary["market"]["nav_ok"] == 2
    assert summary["market"]["dividend_ok"] == 0
    assert summary["cycle"]["written_dates_count"] == 2
    assert summary["settlement"]["status"] == "SUCCEEDED"
    clock[0] += timedelta(hours=2)
    current = worker.run_cycle(tmp_path, sync=sync, notify=notice)
    assert current["cycle"] == dict(attempted=[], network_requests=0, written_dates_count=0)
    assert len(calls) == 2
    assert "空表待核" in (tmp_path / "summary.md").read_text(encoding="utf-8")
    clock[0] = AT.replace(hour=19)
    worker.run_cycle(tmp_path, sync=sync, notify=notice)
    assert len(calls) == 4 and calls[-1] == ("008888", ["2026-12-16", "2026-12-18"])
    notice.assert_not_called()


@pytest.mark.parametrize("hour,slot", [(0, 0), (6, 0), (7, 7), (18, 7), (19, 19), (21, 19), (22, 22), (23, 22)])
def test_real_beijing_slots(hour, slot):
    assert datetime.fromisoformat(worker._slot(AT.replace(hour=hour))).hour == slot


def test_retry_is_bounded_and_new_day_recovers():
    row = dict(slot=worker._slot(AT), at=AT.isoformat(), required=[], attempts=1,
               result=dict(status="PARTIAL", nav_status="FAILED", dividend_status="UNKNOWN"))
    assert not worker._due(row, AT + timedelta(minutes=29), [])
    assert worker._due(row, AT + timedelta(minutes=30), [])
    row["attempts"] = 2
    assert not worker._due(row, AT + timedelta(minutes=89), [])
    assert worker._due(row, AT + timedelta(minutes=90), [])
    row["attempts"] = 3
    assert not worker._due(row, AT + timedelta(hours=3), [])
    assert worker._due(row, AT + timedelta(days=1), [])


def test_failure_isolated_no_sensitive_log_and_only_failed_code_retried(system, tmp_path):
    clock, calls, sync = system

    def fail_first(code, at, **kwargs):
        if code == "002112":
            raise RuntimeError("PRIVATE_PAYLOAD")
        return sync(code, at, **kwargs)

    result = worker.run_cycle(tmp_path, sync=fail_first)
    assert result["cycle"]["network_requests"] is None and calls[0][0] == "008888"
    assert "PRIVATE_PAYLOAD" not in (tmp_path / "state.json").read_text()
    clock[0] += timedelta(minutes=31)
    assert worker.run_cycle(tmp_path, sync=sync)["cycle"]["attempted"] == ["002112"]


def test_unfinished_gap_reused_even_after_pending_order_disappears(system, tmp_path, monkeypatch):
    clock, calls, sync = system

    def with_gap(code, at, **kwargs):
        return {**sync(code, at, **kwargs), "nav_status": "PARTIAL", "nav_missing": ["2026-11-19"]}

    worker.run_cycle(tmp_path, sync=with_gap)
    monkeypatch.setattr(worker, "read_ledger", lambda at: {**ledger(at), "pending_orders": []})
    clock[0] += timedelta(minutes=31)
    worker.run_cycle(tmp_path, sync=sync)
    assert calls[-1] == ("008888", ["2026-11-19"])


def test_due_grace_expiry_and_real_missed_are_separate_from_orders():
    entry = ledger()
    state, send = {}, Mock(return_value=True)
    entry["plans"] = [dict(state="DUE", fund_code="008888", execution_date="2026-12-18",
                           scheduled_date="2026-12-18")]
    assert worker._alerts(entry, state, AT) == []
    later = AT + timedelta(minutes=5)
    alerts = worker._alerts(entry, state, later)
    assert alerts[0]["kind"] == "DUE"
    assert worker._remind(alerts, state, later, send)["new_count"] == 1
    assert worker._remind(alerts, state, later, send)["new_count"] == 0
    alerts[0]["kind"] = "EXPIRED"
    assert worker._remind(alerts, state, AT.replace(hour=15), send)["new_count"] == 1
    alerts[0]["kind"] = "MISSED"
    assert worker._remind(alerts, state, AT.replace(hour=16), send)["new_count"] == 0
    assert send.call_count == 2


def test_notification_failure_keeps_report_then_retries_once_per_hour():
    state, send = {}, Mock(side_effect=[False, True])
    alert = [dict(kind="SKIPPED", scheduled_date="2026-12-18", date="2026-12-18", count=2, fund_code="002112")]
    assert worker._remind(alert, state, AT, send)["status"] == "LOCAL_REPORT_ONLY"
    worker._remind(alert, state, AT + timedelta(minutes=10), send)
    assert send.call_count == 1
    assert worker._remind(alert, state, AT + timedelta(hours=1), send)["status"] == "WINDOWS_REQUESTED"
    assert send.call_count == 2


def test_owner_change_blocks_before_first_request(system, tmp_path, monkeypatch):
    _, calls, sync = system
    monkeypatch.setattr(worker, "_owner", lambda: "other")
    with pytest.raises(worker.ScopeChanged):
        worker.run_cycle(tmp_path, sync=sync)
    assert not calls and not (tmp_path / "latest.json").exists()


def test_manual_stop_interrupts_in_flight_before_next_provider_write(system, tmp_path, monkeypatch):
    monkeypatch.setenv("FUND_RECOVERY_LOGON", "1300000000")
    stop = tmp_path / "workspace-runtime/recovery-manual-stop.txt"
    stop.parent.mkdir()
    check = worker._guard(OWNER, worker.time.monotonic(), tmp_path / "current")
    stop.write_text("1200000000")
    check()
    stop.write_text("1300000000")
    with pytest.raises(worker.Busy):
        check()


def test_disk_alarm_prevents_write_and_does_not_advance_checkpoint(tmp_path, monkeypatch):
    import app.services.prediction_trial_v2 as storage

    checkpoint = tmp_path / "storage.json"
    checkpoint.write_text(json.dumps({"since": AT.isoformat()}))
    monkeypatch.setattr(worker, "now", lambda: AT + timedelta(hours=3))
    check = Mock(side_effect=OSError("STOP"))
    monkeypatch.setattr(storage, "storage_check", check)
    with pytest.raises(worker.StorageStop):
        worker.run_cycle(tmp_path, sync=Mock())
    check.assert_called_once_with(AT.isoformat())
    assert worker._read(checkpoint)["since"] == AT.isoformat()
    assert not (tmp_path / "state.json").exists()


@pytest.mark.skipif(os.name != "nt", reason="本机 Windows 文件锁")
def test_cross_process_lock(tmp_path):
    with worker._lock(tmp_path), pytest.raises(worker.Busy), worker._lock(tmp_path):
        pytest.fail("parallel cycle")
    with worker._lock(tmp_path):
        pass


@pytest.mark.parametrize("error,code", [(worker.Busy, 4), (worker.StorageStop, 3), (worker.ScopeChanged, 2)])
def test_safe_command_failure(error, code, monkeypatch, capsys):
    monkeypatch.setattr(worker, "run_cycle", Mock(side_effect=error("PRIVATE")))
    assert command.main(["--apply"]) == code
    assert "PRIVATE" not in capsys.readouterr().out


def test_default_command_never_contacts_providers(monkeypatch):
    work = Mock()
    monkeypatch.setattr(worker, "run_cycle", work)
    monkeypatch.setattr(worker, "_read", lambda _: {})
    assert command.main([]) == 0
    work.assert_not_called()
