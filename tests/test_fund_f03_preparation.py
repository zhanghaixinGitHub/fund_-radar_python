"""F03 接入原日常入口。只用模拟账户、短路径临时目录和内存索引。"""

import json
from contextlib import nullcontext
from copy import deepcopy
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

import pytest
from app.commands import fund_daily_fund, fund_prediction_followthrough
from app.services import (
    fund_daily_advice,
    fund_daily_commander,
    fund_daily_prediction,
    fund_daily_profiles,
    fund_materials_store,
)
from app.services import fund_daily_runtime as runtime
from app.services import fund_f03_preparation as prep
from app.services.direction_1d_protocol import digest
from app.services.fund_daily_prediction import DailyPredictionRun
from app.services.fund_daily_quality import CROSS_MARKET_FIELDS, HORIZONS
from app.services.fund_daily_review import prepare_daily_review
from app.services.fund_daily_scope import select_single_holding, single_run_name
from app.services.fund_daily_supplements import DailySupplements
from app.services.fund_exposure_common import read, save
from app.services.fund_f03_impact import VERSION
from app.services.fund_f03_preparation import Preparation, bind, scope_of
from app.services.fund_f03_sources import FieldSources, index_route, verify_indexed
from app.services.fund_f03_us import sample_input

from test_fund_evidence_quotes import CHECKED, CODE, CUTOFF, _task
from test_fund_evidence_quotes import sample as sample
from test_fund_evidence_workflow import trial as trial


def _state(code=CODE, *, at=CHECKED):
    day = at[:10]
    window = dict(window_open_at=day + "T00:00:00+08:00", base_nav_date="2026-12-15",
                  target_nav_date=day, calendar_version="test-calendar", deadline_at=day + "T23:59:59+08:00")
    return dict(checked_at=at, owner_user_id="owner", scope=[code], scope_hash=digest([code]),
                scope_selection=select_single_holding(code, [code]), window=window, supplement_run_id="job-" + code)


@pytest.fixture(autouse=True)
def _local_archives(tmp_path, monkeypatch):
    monkeypatch.setattr(fund_materials_store, "PROJECT", tmp_path)


@pytest.mark.parametrize(("code", "at", "cutoff"), [
    ("017437", CHECKED, CUTOFF),
    ("017437", "2026-12-17T08:15:00+08:00", "2026-12-17T07:00:00+08:00"),
    ("008888", "2026-12-17T02:00:00+08:00", "2026-12-17T00:30:00+08:00"),
    (CODE, "2026-12-17T02:00:00+08:00", "2026-12-17T00:30:00+08:00"),
])
def test_bound_schedule_comes_from_original_window_and_only_missing_dates_are_requested(code, at, cutoff):
    calls = []

    def factory(scope):
        calls.append(scope.keys())
        return SimpleNamespace(scope=scope)

    options = dict(sessions=["2026-11-27", "2026-11-30"], month_end="2026-11-30",
                   available={"nav": ["2026-11-27"]})
    service = Preparation(source_factory=factory, rating_options=lambda _: options)
    state = _state(code, at=at)
    service.bind(state)
    previous = deepcopy(state)
    service.bind(state)
    assert state == previous and calls == [scope_of(state).keys()]
    assert service.scope.cutoff == cutoff and service.nav_dates == ("2026-11-30",)
    assert state["f03_preparation"]["version"] == VERSION
    assert state["f03_preparation"]["missing_date_counts"]["nav"] == 1
    assert state["f03_preparation"]["rating_month"] == "2026-11"
    assert service.rating_input(state, code)["plan"]["missing_dates"]["nav"] == ["2026-11-30"]
    with pytest.raises(ValueError, match="RATING_SCOPE"):
        service.rating_input(dict(state, owner_user_id="another"), code)


@pytest.mark.parametrize("change", ["owner", "batch", "window", "version", "hash", "selection", "day", "multi"])
def test_wrong_binding_rejected_in_memory_and_after_restart(change):
    state = _state()
    service = Preparation()
    service.bind(state)
    if change == "owner":
        state["owner_user_id"] = "wrong"
    elif change == "batch":
        state["supplement_run_id"] = "other"
    elif change == "window":
        state["window"]["calendar_version"] = "different"
    elif change == "version":
        state["f03_preparation"]["version"] = "foreign"
    elif change == "hash":
        state["scope_hash"] = digest(["008888"])
    elif change == "selection":
        state["scope_selection"]["fund_code"] = "008888"
    elif change == "day":
        state["checked_at"] = "2026-12-17T00:35:00+08:00"
    else:
        state["scope"].append("008888")
    for current in (service, Preparation()):
        with pytest.raises(ValueError):
            current.bind(state)


def test_prepared_job_cannot_fall_back_to_an_old_backend(tmp_path):
    state = _state()
    backend = SimpleNamespace()
    bind(backend, state)
    assert "f03_preparation" not in state
    assert DailySupplements(tmp_path, state, {}).quote_consumer is None
    Preparation().bind(state)
    with pytest.raises(ValueError, match="PREPARATION_NOT_CONFIGURED"):
        bind(backend, state)
    with pytest.raises(ValueError, match="PREPARATION_NOT_CONFIGURED"):
        DailySupplements(tmp_path, state, {})
    foreign = Preparation(source_factory=lambda scope: SimpleNamespace(scope=replace(scope, batch_id="other")))
    with pytest.raises(ValueError, match="SOURCE_SCOPE"):
        foreign.bind(state)


def test_resume_identity_checked_before_creating_sources_or_opening_any_account():
    original = _state()
    Preparation().bind(original)
    guard = Preparation(source_factory=lambda _: pytest.fail("unexpected source"),
                        rating_options=lambda _: pytest.fail("unexpected rating"),
                        account_reader=lambda _: pytest.fail("unexpected account"))
    with pytest.raises(ValueError, match="PREPARATION_SCOPE"):
        guard.bind(dict(original, supplement_run_id="foreign"))
    assert guard.scope is None
    with pytest.raises(ValueError, match="TIMEZONE"):
        guard.bind(dict(original, checked_at="2026-12-16T00:45:00"))


def test_execution_verifies_all_periods_as_of_advice_time_without_exporting_the_account():
    state = _state("017437", at="2026-12-17T07:15:00+08:00")
    scope = scope_of(state)
    account = sample_input()
    account.update(binding=digest(scope.keys()), owner_scope=scope.owner_hash, business_version="private-ledger-v2")
    for row in account["periods"].values():
        row["cross_market"]["overlap"]["owner_scope"] = scope.owner_hash
    service = Preparation(clock=lambda: datetime.fromisoformat(state["checked_at"]))
    service.bind(state)
    assert service.execution(state)["status"] == "PENDING"
    service.account_reader = lambda _: account
    result = service.execution(state)
    assert result["status"] == "VERIFIED" and result["checked_at"] == account["advice_as_of"]
    assert set(result["cross_market"]) == HORIZONS
    for checks in result["cross_market"].values():
        assert set(checks) == set(CROSS_MARKET_FIELDS) and all(len(v) == 64 for v in checks.values())
    assert all(key not in json.dumps(result) for key in (scope.owner_hash, "private-ledger-v2", "limit_cny"))
    with pytest.raises(ValueError, match="EXECUTION_SCOPE"):
        service.execution(dict(state, owner_user_id="foreign"))
    account["periods"]["T5_V1"]["cross_market"]["fees"]["share_class"] = "A"
    with pytest.raises(ValueError):
        service.execution(state)


@pytest.mark.parametrize(("key", "value"), [
    ("business_version", ""), ("owner_scope", digest("other")), ("binding", digest("foreign")),
    ("advice_as_of", "2026-12-16T00:20:00+08:00"), ("advice_as_of", "2026-12-16T00:45:00+08:00"),
])
def test_account_version_and_check_time_must_fit_this_advice(key, value):
    state = _state()
    scope = scope_of(state)
    account = dict(binding=digest(scope.keys()), owner_scope=scope.owner_hash, business_version="bound-version",
                   advice_as_of=CHECKED, trade_conditions=dict(fund_code=CODE, verified=True, source_ref="terms"))
    service = Preparation(account_reader=lambda _: account, clock=lambda: datetime.fromisoformat(CHECKED))
    service.bind(state)
    assert service.execution(state)["status"] == "VERIFIED"
    account[key] = value
    with pytest.raises(ValueError, match="ACCOUNT_VERSION|EXECUTION_TIME"):
        service.execution(state)


def test_supplement_entry_uses_authorized_index_and_rejects_changed_owner(trial, tmp_path):
    s = trial
    state = _state()

    def factory(scope):
        route = index_route(s.consumer, permit=lambda *_: True, provider=None, remember=None)
        return FieldSources(scope=scope, routes={_task()["field"]: (route,)}, verify=verify_indexed(s.store),
                            budget=lambda: None, clock=s.consumer.clock)

    backend = object.__new__(runtime.LocalDailyBackend)
    backend.directory = tmp_path
    backend.preparation = Preparation(source_factory=factory)
    service = backend.supplements(state, {})
    assert service.quote_consumer is backend.preparation.sources
    first = service.acquire(_task(), {}, {}, {}, {}, {})
    second = service.acquire(_task(), {}, {}, {}, {}, {})
    assert first["status"] == "REUSED_VERIFIED" and first["observations"]["route"] == s.consumer.provider
    assert first["evidence_index_ref"] == second["evidence_index_ref"] and s.count() == 1
    state["owner_user_id"] = "another"
    assert service.acquire(_task(), {}, {}, {}, {}, {})["status"] == "REVIEW_REQUIRED"
    assert s.count() == 1


@pytest.fixture
def entry(tmp_path, monkeypatch):
    """使用原 LocalDailyBackend.context 和每日运行器。替换持仓读取、网络及业务写入。"""
    clock = datetime.fromisoformat(CHECKED)
    directory = tmp_path / ".local-runs" / single_run_name(clock, CODE)
    binding = directory.parent / "automation-owner"
    binding.mkdir(parents=True)
    (binding / "account.json").write_text(json.dumps({"owner_user_id": "owner"}), encoding="utf-8")
    calls, guards, positions = [], [], ["008888", CODE]
    monkeypatch.setattr(runtime, "PROJECT", tmp_path)
    monkeypatch.setattr(runtime, "now", lambda: clock)
    monkeypatch.setattr(runtime, "window", lambda _: _state()["window"])
    monkeypatch.setattr(fund_prediction_followthrough, "owner_scope", lambda *_: positions)
    monkeypatch.setattr(fund_prediction_followthrough, "saved_records", lambda *_: [])
    monkeypatch.setattr(fund_daily_prediction, "assert_daily_budget", lambda *_: None)
    monkeypatch.setattr(prep, "assert_daily_budget", lambda path, at: guards.append((path, at)))
    monkeypatch.setattr("app.services.fund_daily_prediction_v2.adoption", lambda: True)
    monkeypatch.setattr(fund_daily_profiles, "reset_fund_checklists", lambda *_: None)
    monkeypatch.setattr(fund_daily_commander, "initialize_material_ledger", lambda *_: None)

    def market(codes, *, directory, cutoff, check_budget, required_dates):
        check_budget()
        calls.append((list(codes), cutoff, required_dates))
        return dict(scope=list(codes), information_cutoff=cutoff, items=[dict(fund_code=c) for c in codes])

    service = Preparation(market=market, clock=lambda: clock)
    backend = object.__new__(runtime.LocalDailyBackend)
    backend.directory, backend.core, backend.single_fund = directory, tmp_path, CODE
    backend.settings = SimpleNamespace(core_service_base_url="http://local")
    backend.get = lambda _: {}
    backend.preparation = service
    backend.save_profiles = lambda codes: {code: {} for code in codes}
    job = DailyPredictionRun(directory, backend)
    return SimpleNamespace(path=directory, job=job, calls=calls, guards=guards, backend=backend, positions=positions,
                           service=service, clock=clock)


def test_real_single_fund_initialization_saves_only_its_own_receipt_and_rebinds(entry):
    e = entry
    state = e.job.advance(initialize_only=True, market_slot=lambda: nullcontext({"wait_seconds": 0.125}))
    assert state == read(e.path / "run.json")
    assert state["status"] == "READY_FOR_DISPATCH" and state["scope"] == [CODE]
    assert state["initialization_lock_wait_seconds"] == 0.125
    assert state["scheduled_market_refresh"] == read(e.path / "simulation-market-refresh.json")
    assert e.calls == [([CODE], CUTOFF, {CODE: []})] and e.guards == [(e.path, e.clock)] * 3
    e.backend.preparation = None
    with pytest.raises(ValueError, match="PREPARATION_NOT_CONFIGURED"):
        e.job.advance(initialize_only=True, resume_only=True)
    assert len(e.calls) == 1


def test_empty_position_never_enters_market_or_another_fund(entry):
    e = entry
    e.positions.remove(CODE)
    state = e.job.advance(initialize_only=True)
    assert state["status"] == "NO_POSITIVE_POSITION" and state["scope"] == []
    assert e.service.scope is None and not e.calls and not e.guards
    assert "f03_preparation" not in state and not (e.path / "simulation-market-refresh.json").exists()


@pytest.mark.parametrize("wrong", ["scope", "items", "cutoff", "readback", "budget"])
def test_no_success_on_wrong_market_binding_or_failed_readback(entry, monkeypatch, wrong):
    e = entry
    e.service.bind(_state())
    if wrong == "readback":
        monkeypatch.setattr(prep, "read", lambda _: {"bad": True})
    elif wrong == "budget":
        def expired(*_):
            raise ValueError("EXPIRED_TEST")
        monkeypatch.setattr(prep, "assert_daily_budget", expired)
    else:
        response = dict(scope=[CODE], information_cutoff=CUTOFF, items=[dict(fund_code=CODE)])
        response[{"scope": "scope", "items": "items", "cutoff": "information_cutoff"}[wrong]] = {
            "scope": ["008888"], "items": [dict(fund_code="008888")], "cutoff": CHECKED,
        }[wrong]
        e.service.market = lambda *a, **k: response
    with pytest.raises(ValueError, match="MARKET_BINDING|MARKET_READBACK|EXPIRED_TEST"):
        e.service.prepare_market([CODE], e.path)
    assert not e.calls or wrong == "readback"
    with pytest.raises(ValueError, match="MARKET_SCOPE"):
        e.service.prepare_market(["008888"], e.path)


def test_same_research_identity_freezes_once_without_reusing_legacy_or_changed_input(tmp_path, monkeypatch):
    from app.commands import fund_prediction_v2_sources as sources
    from app.services import prediction_trial_v2 as trial_service

    freezes, writes, confirms = [], [], []
    monkeypatch.setattr(trial_service, "storage_check", lambda _: {"healthy": True})

    def freeze(folder, *, analysis_requests, evidence_plans=None):
        freezes.append((folder, evidence_plans))
        frozen = {"frozen_count": 1, "selection_path": str(folder / "selection.json")}
        save(folder / "freeze-summary.json", frozen)
        return frozen

    def write_input(folder, selection):
        writes.append(folder)
        save(folder / "manifest.json", {"selection": str(selection)})
        save(folder / "inputs" / f"{CODE}.json", {"unique": str(selection)})

    monkeypatch.setattr(sources, "freeze_sources", freeze)
    monkeypatch.setattr(trial_service, "prepare_trial", write_input)
    path = tmp_path / "request.json"
    save(path, dict(owner_hash=digest("owner"), fund_code=CODE, window=_state()["window"], policy_hash=digest("policy"),
                    materials_input_hash=digest("materials"), materials_hash=digest("version")))
    packet = {"path": str(path)}
    research = SimpleNamespace(identity=lambda: digest("f03"), confirm=confirms.append)
    legacy = prepare_daily_review(tmp_path, packet)
    first = prepare_daily_review(tmp_path, packet, research=research)
    again = prepare_daily_review(tmp_path, packet, research=research)
    assert first == again and first["prepared_input"] != legacy["prepared_input"]
    assert len(writes) == len(freezes) == len(confirms) == 2
    assert freezes[0][1] is None and freezes[1][1] == {CODE: research}
    assert first["evaluation"] is None and Path(first["prepared_input"]).is_file()
    research.identity = lambda: digest("revised")
    changed = prepare_daily_review(tmp_path, packet, research=research)
    assert len(writes) == len(freezes) == 3 and changed["prepared_input"] != first["prepared_input"]
    assert Path(first["prepared_input"]).is_file()


def test_single_business_second_pass_reads_back_without_republishing(tmp_path, monkeypatch):
    state = _state()
    published, prepared = [], []
    service = Preparation()
    service.bind(state)
    monkeypatch.setattr(fund_daily_advice, "read_saved_advice", lambda *a, **k: [])

    def freeze(code, horizon, folder):
        prepared.append(horizon)
        path = folder / "review.json"
        save(path, {"decision": "UP"})
        return dict(review_path=str(path), directory=str(folder), evaluation={"results": [
            dict(fund_code=code, horizon=horizon, decision="UP")]})

    backend = SimpleNamespace(
        preparation=service, context=lambda: (CHECKED, "owner", [CODE], state["window"]),
        prepare_monthly=lambda codes: {}, ratings=lambda *args: {}, advice=lambda *args: {"items": []},
        periods=lambda *args: [{"horizon": "T1", "status": "READY"}], freeze=freeze,
        read_back=lambda code, horizon, window: horizon in published,
        import_and_archive=lambda code, horizon, *args: published.append(horizon),
    )
    for _ in range(2):
        result = fund_daily_fund.advance_fund(tmp_path, state, CODE, backend, publish=True)
        assert not result.get("failures") and result["identity"]["job_id"] == service.scope.batch_id
    assert published == prepared == ["T1"]
    with pytest.raises(ValueError, match="PREPARATION_SCOPE"):
        fund_daily_fund.advance_fund(tmp_path, dict(state, supplement_run_id="foreign"), CODE, backend, publish=True)
    assert published == ["T1"]
