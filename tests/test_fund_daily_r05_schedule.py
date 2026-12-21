"""七日派发回看与关机证据。使用本地样本库，不查真实系统事件或补跑。"""

import json
import sqlite3
from contextlib import closing
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest
from app.services import fund_daily_run_audit as audit
from app.services.direction_1d_protocol import digest
from app.services.fund_daily_scope import single_run_name

DUE = datetime.fromisoformat("2026-12-24T00:30:00+08:00")
AT = DUE + audit.GRACE
CODE, THREAD = "002112", "original-task"


def period(**extras):
    return {"shutdown_at": (DUE - timedelta(hours=3)).isoformat(),
            "boot_at": (DUE + timedelta(minutes=5)).isoformat(),
            "shutdown_record_id": 41, "boot_record_id": 51, **extras}


def database(tmp_path, dispatch=False, paused=False):
    folder = tmp_path / "sqlite"
    folder.mkdir()
    db_path = folder / "codex.db"
    with closing(sqlite3.connect(db_path)) as db:
        db.execute("CREATE TABLE automations (id, status, model, reasoning_effort, updated_at)")
        db.executemany("INSERT INTO automations VALUES (?,?,?,?,?)", [
            (code, "PAUSED" if paused else "ACTIVE", *audit.TARGET, int(DUE.timestamp() * 1000)) for code in audit.CODES
        ])
        db.execute("CREATE TABLE automation_runs (automation_id, thread_id, created_at, status)")
        if dispatch:
            db.execute("INSERT INTO automation_runs VALUES (?,?,?,?)",
                       (CODE, THREAD, int(DUE.timestamp() * 1000), "IN_PROGRESS"))
        db.commit()
    return db_path


def find(audit_result, code=CODE):
    return next(item for item in audit_result["schedule"]
                if item["day"] == str(DUE.date()) and item["fund_code"] == code)


def save(path, value):
    path.parent.mkdir(exist_ok=True, parents=True)
    path.write_text(json.dumps({"hash": digest(value), "payload": value}), encoding="utf-8")


def test_seven_days_grace_offline_and_no_dispatch_writes(tmp_path, monkeypatch):
    db = database(tmp_path)
    prior = db.read_bytes()
    monkeypatch.setattr(audit, "windows_power_intervals", lambda _: pytest.fail("测试不得查本机"))
    result = audit.audit_runs(AT, home=tmp_path, check_power=True)
    assert len(result["schedule"]) == 7 * 3
    assert result["from_day"] == "2026-12-18" and find(result)["status"] == "LATE_NO_DISPATCH"
    assert find(audit.audit_runs(AT - timedelta(seconds=1), home=tmp_path,
                                 power_intervals=[period()]))["status"] == "PENDING"
    result = audit.audit_runs(AT, home=tmp_path, power_intervals=[period()])
    assert find(result)["status"] == "OFFLINE_AT_SCHEDULE" and find(result)["power_evidence"] == period()
    assert find(result, "017437")["status"] == "NOT_DUE"
    assert db.read_bytes() == prior


@pytest.mark.parametrize("changed", [{"boot_record_id": 40}, {"shutdown_record_id": None},
                                    {"boot_at": "2026-12-24T00:45:01+08:00"},
                                    {"shutdown_at": "2026-12-24T00:20:00"}])
def test_incomplete_or_future_power_evidence_does_not_guess_shutdown(tmp_path, changed):
    database(tmp_path)
    result = audit.audit_runs(AT, home=tmp_path, power_intervals=[period(**changed)])
    assert "POWER_EVIDENCE_INVALID" in result["warnings"] and find(result)["status"] == "LATE_NO_DISPATCH"


def test_cannot_replace_unavailable_or_paused_with_offline(tmp_path):
    assert find(audit.audit_runs(AT, home=tmp_path, power_intervals=[period()]))["status"] == "UNKNOWN"
    database(tmp_path, paused=True)
    assert find(audit.audit_runs(AT, home=tmp_path, power_intervals=[period()]))["status"] == "PAUSED"


def test_only_same_dispatch_can_confirm_opening_and_shutdown_cannot_erase_dispatch(tmp_path):
    database(tmp_path, dispatch=True)
    gate = tmp_path / "daily-recovery" / "funds"
    save(gate.parent / "power-intervals.json", {"intervals": [period()]})
    receipt = gate / CODE / "reports" / str(DUE.date()) / "execution-quality.json"
    row = {"day": str(DUE.date()), "fund_code": CODE, "armed_at": DUE.isoformat()}
    save(receipt, {**row, "key": "another-dispatch"})
    result = audit.audit_runs(AT, home=tmp_path, gate_base=gate)
    assert find(result)["status"] == "ARM_UNCONFIRMED" and "POWER_EVIDENCE_INVALID" in result["warnings"]
    assert find(result, "008888")["status"] == "LATE_NO_DISPATCH"
    directory = str((tmp_path / single_run_name(DUE, CODE)).resolve())
    key = digest([CODE, row["day"], THREAD, directory, DUE.isoformat()])
    save(receipt, {**row, "key": key})
    assert find(audit.audit_runs(AT, home=tmp_path, gate_base=gate))["status"] == "DISPATCHED"
    receipt.write_text("{}", encoding="utf-8")
    assert find(audit.audit_runs(AT, home=tmp_path, gate_base=gate))["status"] == "ARM_UNCONFIRMED"
    save(gate / CODE / "armed.json", {**row, "thread_id": THREAD, "run_dir": directory})
    assert find(audit.audit_runs(AT, home=tmp_path, gate_base=gate))["status"] == "DISPATCHED"


def test_system_event_query_is_bounded_and_pairs_only_adjacent_records(monkeypatch):
    pair = period()

    def query(args, **kwargs):
        assert kwargs["timeout"] <= 5 and "-MaxEvents 128" in args[-1]
        assert (AT - timedelta(days=7)).isoformat() in args[-1]
        rows = [{"id": 13, "stamp": AT.isoformat(), "record": 61},
                {"id": 12, "stamp": pair["boot_at"], "record": 51},
                {"id": 13, "stamp": pair["shutdown_at"], "record": 41},
                {"id": 12, "stamp": pair["shutdown_at"], "record": 35}]
        return SimpleNamespace(stdout=json.dumps(rows))

    monkeypatch.setattr(audit.subprocess, "run", query)
    assert audit.windows_power_intervals(AT) == [pair]
