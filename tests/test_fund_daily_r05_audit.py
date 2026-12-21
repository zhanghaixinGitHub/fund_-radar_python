"""T06、T07 的离线回放。所有事件均为临时样本。"""

import json
from datetime import datetime, timedelta

import pytest
from app.services.direction_1d_protocol import digest
from app.services.fund_daily_callback_audit import CHECK, ENTRY, RESPONSE, audit_history

AT = datetime.fromisoformat("2026-12-16T10:54:05+08:00")


def _save(path, data):
    path.write_text(json.dumps({"hash": digest(data), "payload": data}), encoding="utf-8")


def _archive(gate, name, data):
    record = {"source_file": name, "value": data}
    _save(gate / "versions" / (digest(record) + ".json"), record)


@pytest.fixture
def batch(tmp_path):
    gate, run = tmp_path / "local-gate", tmp_path / "sample-run"
    (gate / "versions").mkdir(parents=True)
    run.mkdir()
    identity = {"day": AT.date().isoformat(), "scope": ["008888"], "owner_hash": "private",
                "window": {"deadline_at": (AT + timedelta(hours=4)).isoformat()}}
    ticket = {"fund_code": "008888", "day": identity["day"], "identity": identity, "armed_at": AT.isoformat(),
              "thread_id": "session", "run_dir": str(run.resolve()), "enabled": False}
    control = {"identity": identity, "status": "INTERRUPTED", "events": [{"action": "CHECKPOINT"}]}
    _save(gate / "armed.json", ticket)
    _save(run / "commander.json", control)
    return gate, run, ticket, control


def _pair(at=AT, **extras):
    entry = {"received_at": at.isoformat(), "turn_id": "one", "session_id": "session",
             "applicable": True, "event_name": "Stop", **extras}
    check = {"checked_at": at.isoformat(), "turn_id": "one", "thread_id": "session",
             "accepted": False, "status": "BLOCKED_INCOMPLETE", **extras}
    return entry, check


def test_legacy_pairs_are_deduplicated_and_do_not_imply_a_timeout_or_limit(batch):
    gate, run, ticket, _ = batch
    for index in range(33):
        entry, check = _pair(AT + timedelta(seconds=65 * index))
        _archive(gate, ENTRY, entry)
        _archive(gate, CHECK, check)
    _save(gate / ENTRY, entry)
    _save(gate / CHECK, check)
    _save(gate / "armed.json", {**ticket, "pause_source": "EXPIRED_TICKET_MAINTENANCE",
                                "pause_status": "PAUSED_TIME_LIMIT"})
    _archive(gate, ENTRY, {**entry, "session_id": "another"})
    _archive(gate, CHECK, _pair(AT - timedelta(minutes=1))[1])
    report = audit_history(gate, run)
    assert report["matched_count"] == report["entry_count"] == 33
    assert report["last_entry_gap_seconds"] == 65 and report["last_response_ms"] is None
    assert report["last_stage"] == "NO_TERMINAL_CHECK"
    assert report["check_counts"] == {"BLOCKED_INCOMPLETE": 33}
    assert report["deadline"] == (AT + timedelta(hours=2)).isoformat()
    assert not any(text in json.dumps(report) for text in ("private", "session", "sample-run"))


def test_missing_response_and_check_are_distinct_from_no_entry(batch):
    gate, run, _, _ = batch
    assert audit_history(gate, run)["last_stage"] == "NO_ENTRY"
    entry, check = _pair(invocation_id="current")
    _save(gate / ENTRY, entry)
    _save(gate / CHECK, {**check, "invocation_id": "other"})
    result = audit_history(gate, run)
    assert result["last_stage"] == "CHECK_MISSING"
    assert result["missing_checks"] == result["unmatched_checks"] == 1
    _save(gate / CHECK, check)
    _save(gate / RESPONSE, {"invocation_id": "other", "elapsed_ms": 200})
    assert audit_history(gate, run)["last_stage"] == "RESPONSE_MISSING"
    _save(gate / RESPONSE, {"invocation_id": "current", "elapsed_ms": 51000})
    result = audit_history(gate, run)
    assert result["last_stage"] == "NO_TERMINAL_CHECK" and result["last_response_ms"] == 51000


def test_dispatch_without_acceptance_and_pause(batch):
    gate, run, ticket, control = batch
    _save(run / "commander.json", {**control, "events": [{"action": "DISPATCH"}]})
    _save(gate / "armed.json", {**ticket, "pause_status": "PAUSED_TIME_LIMIT"})
    entry, check = _pair(AT + timedelta(minutes=120))
    _save(gate / ENTRY, entry)
    _save(gate / CHECK, {**check, "status": "PAUSED_TIME_LIMIT"})
    report = audit_history(gate, run)
    assert report["dispatch_without_accept"] and report["last_stage"] == "PAUSE_RECORDED"


@pytest.mark.parametrize("seconds,status,matched", [(1, "BLOCKED_INCOMPLETE", 1), (1, "ACCEPTED", 0),
                                                    (-1, "BLOCKED_INCOMPLETE", 0), (60, "BLOCKED_INCOMPLETE", 0)])
def test_delayed_hook_requires_bounded_matching_response(batch, seconds, status, matched):
    gate, run, ticket, _ = batch
    _save(gate / "armed.json", {**ticket, "stop_protocol": "R05_V1"})
    start = AT + timedelta(minutes=1)
    entry, check = _pair(start, invocation_id="bound")
    _save(gate / ENTRY, entry)
    _save(gate / CHECK, {**check, "checked_at": (start + timedelta(seconds=seconds)).isoformat()})
    _save(gate / RESPONSE, dict(invocation_id="bound", status=status, elapsed_ms=930))
    row = audit_history(gate, run)
    assert row["matched_count"] == matched and row["missing_checks"] == 1 - matched


def test_checkpoint_cannot_substitute_for_finish_or_erase_cutoff(batch):
    gate, run, ticket, control = batch
    entry, check = _pair()
    ticket.update(accepted_at=check["checked_at"])
    control.update(status="SUCCEEDED")
    _save(gate / ENTRY, entry)
    _save(gate / CHECK, {**check, "accepted": True, "status": "ACCEPTED", "identity": ticket["identity"]})
    _save(gate / "armed.json", ticket)
    _save(run / "commander.json", control)
    assert audit_history(gate, run)["last_stage"] == "INCONSISTENT_ACCEPTANCE"
    control["events"].append({"action": "FINISH"})
    _save(run / "commander.json", control)
    assert audit_history(gate, run)["last_stage"] == "ACCEPTANCE_RECORDED"
    ticket["identity"]["window"]["deadline_at"] = AT.isoformat()
    _save(gate / CHECK, {**check, "accepted": True, "status": "ACCEPTED", "identity": ticket["identity"]})
    _save(gate / "armed.json", ticket)
    _save(run / "commander.json", control)
    assert audit_history(gate, run)["last_stage"] == "INCONSISTENT_ACCEPTANCE"


def test_wrong_directory_corrupt_archive_and_conflict_are_rejected(batch):
    gate, run, ticket, _ = batch
    _save(gate / "armed.json", {**ticket, "run_dir": "other"})
    with pytest.raises(ValueError, match="BINDING"):
        audit_history(gate, run)
    _save(gate / "armed.json", ticket)
    entry, _ = _pair()
    _archive(gate, ENTRY, entry)
    _save(gate / ENTRY, {**entry, "other": True})
    with pytest.raises(ValueError, match="CONFLICT"):
        audit_history(gate, run)
    (gate / ENTRY).write_text('{"hash":"bad","payload":{}}', encoding="utf-8")
    with pytest.raises(ValueError, match="HASH"):
        audit_history(gate, run)
