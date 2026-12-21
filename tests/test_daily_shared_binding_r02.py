"""T03 只用隔离目录中的最小批次凭据，不读取本机持仓和调度记录。"""

from datetime import date

import pytest
from app.services import daily_shared_inputs as shared
from app.services.direction_1d_protocol import canonical, digest
from app.services.fund_daily_budget import INDEPENDENT_RERUN_TICKET, initializing_rerun
from app.services.fund_daily_scope import select_single_holding, single_run_name

DAY = date(2026, 12, 17)
CODE = "008888"
WINDOW = {"target_nav_date": "2026-12-18", "deadline_at": "2026-12-18T00:00:00+08:00"}


def _write(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(canonical({"payload": data, "hash": digest(data)}), encoding="utf-8")


def _state(code, job):
    return {"checked_at": "2026-12-17T07:00:00+08:00", "owner_user_id": "local-owner",
            "scope": [code], "scope_hash": digest([code]), "scope_selection": select_single_holding(code, [code]),
            "supplement_run_id": job, "window": WINDOW}


@pytest.fixture
def local(tmp_path, monkeypatch):
    project = tmp_path / "project"
    monkeypatch.setattr(shared, "PROJECT", project)
    monkeypatch.setattr(shared, "STORE_ROOT", project / "objects")
    monkeypatch.delenv("FUND_DAILY_SHARED_WRITES", raising=False)
    return project / ".local-runs"


def _batch(path, code=CODE):
    return shared.verified_batch(path, fund_code=code, owner_hash=digest("local-owner"), window=WINDOW)


@pytest.mark.parametrize("code", ["002112", "008888", "017437"])
def test_real_directory_format_and_rollback_do_not_change_evidence_identity(local, monkeypatch, code):
    run = local / single_run_name(DAY, code)
    _write(run / "run.json", _state(code, "first"))
    path = run / "analysis" / code / "attempt" / "funds" / code / "T1"
    assert shared.enabled_for(path, funds=[code], strict=True)
    assert _batch(path, code) == "first"
    monkeypatch.setenv("FUND_DAILY_SHARED_WRITES", "0")
    assert not shared.enabled_for(path, funds=[code], strict=True)
    assert shared.binding_enabled_for(path, funds=[code], strict=True)
    assert _batch(path, code) == "first"
    with pytest.raises(ValueError):
        shared.verified_batch(path, fund_code=code, owner_hash=digest("wrong"), window=WINDOW)
    with pytest.raises(ValueError):
        shared.verified_batch(path, fund_code=code, owner_hash=None, window=WINDOW)
    with pytest.raises(ValueError):
        shared.verified_batch(path, fund_code=code, owner_hash=digest("local-owner"), window={"changed": True})


def test_ordinary_and_target_preserve_start_date_but_never_substitute_for_single(local):
    assert not shared.enabled_for(local / "daily-prediction-20261126")
    assert shared.enabled_for(local / "daily-prediction-20261127")
    old = local / "daily-prediction-20261217-target-20261218"
    assert shared.enabled_for(old, window=WINDOW)
    assert not shared.enabled_for(old, window={"target_nav_date": "2026-12-19"})
    legacy = _state(CODE, "legacy")
    legacy.pop("scope_selection")
    _write(old / "run.json", legacy)
    assert shared.enabled_for(old, funds=[CODE], owner_hash=digest("local-owner"), window=WINDOW)
    assert not shared.enabled_for(old / "worker-evidence" / "017437", funds=[CODE])
    with pytest.raises(ValueError, match="F02_DAILY_SCOPE"):
        _batch(old)
    for change in ({"scope_hash": "other"}, {"scope": CODE}, {"scope": [CODE, CODE]},
                   {"window": {"target_nav_date": "2026-12-19"}}, {"checked_at": "2026-12-17T20:00:00Z"},
                   {"checked_at": "2026-12-17T00:00:00"}, {"scope_selection": {"policy": "SINGLE_HOLDING"}}):
        _write(old / "run.json", {**legacy, **change})
        assert not shared.enabled_for(old, funds=[CODE])


@pytest.mark.parametrize("suffix", [
    "analysis/00888", "ANALYSIS/002112", "worker-evidence/008888-copy", "funds/1234567",
    "analysis/008888/sources/funds/002112", "analysis/008888/daily-prediction-20261217",
])
def test_reserved_components_cannot_change_scope(local, suffix):
    run = local / single_run_name(DAY, CODE)
    _write(run / "run.json", _state(CODE, "old"))
    with pytest.raises(ValueError, match="DAILY_SHARED_RUN_REJECTED"):
        shared.enabled_for(run / suffix, strict=True)


@pytest.mark.parametrize("name", [
    "daily-prediction-20261131", "daily-prediction-20261217-target-20260229",
    "daily-prediction-20261217-fund-008888-copy", "DAILY-PREDICTION-20261217-fund-008888-extra",
    "daily-prediction-20261217-fund-123456", "nested/daily-prediction-20261217",
])
def test_invalid_route_cannot_silently_write_full_package(local, name):
    _write(local / name / "run.json", _state(CODE, "some-job"))
    with pytest.raises(ValueError, match="DAILY_SHARED_RUN_REJECTED"):
        shared.enabled_for(local / name, strict=True)


def test_missing_and_malformed_job_do_not_bind(local):
    run = local / single_run_name(DAY, CODE)
    for job in (" ", {}, ["job"], True):
        _write(run / "run.json", _state(CODE, job))
        assert not shared.enabled_for(run)
    _write(run / "run.json", {**_state(CODE, None), "batch": {"job_id": "old-job"}})
    assert _batch(run) == "old-job"
    assert not shared.enabled_for(run / ".." / run.name)
    assert not shared.enabled_for(local.parent / run.name)


def test_arbitrary_rerun_directory_proves_original_and_new_binding(local, monkeypatch):
    original = local / single_run_name(DAY, CODE)
    new = local / "manual-isolated-retry"
    _write(original / "run.json", _state(CODE, "original"))
    _write(new / "run.json", _state(CODE, "retry"))
    with pytest.raises(ValueError, match="DAILY_SHARED_RUN_REJECTED"):
        shared.enabled_for(new / "materials-normalized.json", strict=True)
    ticket = dict(mode="AUTHORIZED_INDEPENDENT_RERUN", run_dir=str(new), source_run_dir=str(original),
                  fund_code=CODE, armed_at="2026-12-17T07:00:00+08:00", thread_id="original-thread",
                  window_deadline_at=WINDOW["deadline_at"])
    _write(new / INDEPENDENT_RERUN_TICKET, ticket)
    gate = local / "daily-recovery/funds" / CODE / "armed.json"
    identity = dict(owner_hash=digest("local-owner"), scope=[CODE], day=str(DAY), job_id="original", window=WINDOW)
    paused = dict(fund_code=CODE, enabled=False, thread_id=ticket["thread_id"], identity=identity,
                  run_dir=str(original), day=str(DAY), pause_status="PAUSED_TIME_LIMIT")
    _write(gate, paused)
    assert not shared.enabled_for(new)
    with initializing_rerun():
        assert _batch(new) == "retry"
    active = dict(ticket, enabled=True, independent_rerun=True, day=str(DAY), identity=dict(identity, job_id="retry"))
    _write(gate, active)
    monkeypatch.setenv("FUND_DAILY_SHARED_WRITES", "0")
    assert _batch(new) == "retry" and not shared.enabled_for(new)
    for change in ({"thread_id": "wrong"}, {"source_run_dir": str(new)}, {"armed_at": "2026-12-17T07:01:00+08:00"},
                   {"identity": identity}, {"enabled": 1}, {"independent_rerun": False}):
        _write(gate, {**active, **change})
        with pytest.raises(ValueError):
            _batch(new)


def test_no_symlink_permission_needed_to_verify_suspicious_resolution(local, monkeypatch):
    run = local / single_run_name(DAY, CODE)
    _write(run / "run.json", _state(CODE, "original"))
    dest = run / "analysis" / CODE
    real_resolve = type(dest).resolve
    monkeypatch.setattr(type(dest), "resolve", lambda path, *a, **kw: (
        local.parent / "outside" if path == dest else real_resolve(path, *a, **kw)))
    with pytest.raises(ValueError, match="DAILY_SHARED_RUN_REJECTED"):
        shared.enabled_for(dest, strict=True)
