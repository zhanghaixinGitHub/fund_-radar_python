"""接线回归。用真实 F02 回执格式、四期冻结、档案和提取。库、目录、凭证均隔离。"""

from datetime import datetime
from types import SimpleNamespace

import pytest
from app.services import fund_ready_runtime as runtime
from app.services.direction_1d_protocol import digest
from app.services.fund_daily_scope import select_single_holding
from app.services.fund_evidence_index import inspect_use
from app.services.fund_exposure_common import save
from app.services.fund_f03_impact import impacts
from app.services.fund_f03_preparation import Preparation, bind
from app.services.fund_f04_archive import Archive
from app.services.fund_f04_brief import ShadowReview
from app.services.fund_ready_research import impact_item, research_plan
from app.services.fund_ready_schema import inspect_schema
from sqlalchemy import create_engine

from test_fund_evidence_quotes import CHECKED, CODE, CUTOFF, _task
from test_fund_evidence_quotes import sample as sample
from test_fund_evidence_workflow import packets
from test_fund_evidence_workflow import trial as trial
from test_fund_f04_brief import position, previous


def _ledger(root, scope, tasks, rows):
    shared = dict(job_id=scope.batch_id, window={"version": 1})
    save(root / "supplement-catalog.json", dict(shared, tasks=tasks))
    save(root / "supplement-funds" / (CODE + ".json"),
         dict(shared, day=CUTOFF[:10], fund_code=CODE, items=rows))


def test_actual_ledger_to_four_periods_and_shadow(tmp_path, trial):
    s = trial
    ref, _ = inspect_use(s.conn, s.scope, s.receipt)
    tasks = [_task(), dict(_task(), field="NOTICES"), dict(_task(), field="outcome_nav")]
    rows = [dict(_task(), status="REUSED_VERIFIED", evidence_index_ref=ref)]
    _ledger(tmp_path, s.scope, tasks, rows)
    plan = research_plan(tmp_path, s.scope, {"version": 1}, s.store)
    data = plan.enrich(s.packets["T1"]["input"])
    prepared = packets(data)
    manifest = plan.freeze(owner_hash=s.scope.owner_hash, fund_code=CODE, batch_id=s.scope.batch_id,
                           captured_at=CHECKED, expected_cutoff=CUTOFF, packets=prepared)
    frozen = {"funds": [dict(fund_code=CODE, evidence_manifest=manifest)]}
    assert plan.confirm(frozen) == digest(data["f03_research"])
    shadow = ShadowReview(Archive(tmp_path / "profiles"), positions=position, references=previous)
    brief = shadow.prepare(plan, frozen)["packet"]
    assert len(brief["gaps"]) == 2 and len(brief["evidence"]) == 1
    assert not brief["impacts"]["T1"]["eligible"]
    assert shadow.compare(plan, frozen, brief)["exact"]
    assert shadow.expand(plan, frozen, brief, 1, "CONFLICT")["receipt"] == s.receipt


@pytest.mark.parametrize("bad", ["missing", "other_fund", "other_job", "later", "repeat", "orphan",
                                 "unverified", "changed", "no_index", "wrong_date"])
def test_mismatch_never_becomes_a_frozen_fact(tmp_path, trial, bad):
    s = trial
    ref, _ = inspect_use(s.conn, s.scope, s.receipt)
    task = _task()
    row = dict(task, status="REUSED_VERIFIED", evidence_index_ref=ref)
    if bad == "other_fund":
        row["fund_code"] = "008888"
    if bad == "later":
        task["information_cutoff"] = CHECKED
    if bad == "unverified":
        row["status"] = "REVIEW_REQUIRED"
    if bad == "changed":
        ref["fact_version_id"] = digest("other")
    if bad == "no_index":
        del row["evidence_index_ref"]
    if bad == "wrong_date":
        row["required_date"] = task["required_date"] = "2026-12-14"
    if bad != "missing":
        _ledger(tmp_path, s.scope, [] if bad == "orphan" else [task], [row] * (2 if bad == "repeat" else 1))
    if bad == "other_job":
        save(tmp_path / "supplement-catalog.json", dict(job_id="previous", window={"version": 1}, tasks=[task]),
             replace=True)
    if bad in {"missing", "no_index"}:
        assert research_plan(tmp_path, s.scope, {"version": 1}, s.store) is None
    else:
        with pytest.raises(ValueError):
            research_plan(tmp_path, s.scope, {"version": 1}, s.store).identity()


@pytest.mark.parametrize("field", ["outcome_nav", "advice_conditions", "discovery_discussion", "prediction_t1"])
def test_dependent_work_does_not_hold_up_forecasts(field):
    item = impact_item(dict(_task(), field=field), dict(status="REVIEW_REQUIRED"))
    result = impacts([item], CUTOFF)
    assert result["T1"]["eligible"]
    assert result["outcome"]["eligible"] == (field != "outcome_nav")


@pytest.fixture
def isolated_engine(request):
    engine = create_engine("sqlite://")
    request.addfinalizer(engine.dispose)
    return engine


@pytest.mark.parametrize("result", ["ok", "pending", "missing_receipt", "crash", "deadline"])
def test_transaction_boundaries_and_budget(result, isolated_engine):
    calls = []

    def budget():
        calls.append(True)
        if result == "deadline" and len(calls) > 1:
            raise TimeoutError()

    with isolated_engine.connect() as conn:
        with conn.begin():
            conn.exec_driver_sql("CREATE TABLE probe (value INTEGER)")

        def consume(task, scope):
            conn.exec_driver_sql("INSERT INTO probe VALUES (1)")
            if result == "crash":
                raise RuntimeError()
            if result == "pending":
                return dict(status="ACCESS_REQUIRED")
            if result == "missing_receipt":
                return dict(status="REUSED_VERIFIED")
            return dict(status="NEW_VERIFIED", evidence_index_ref=dict(receipt_id=digest("receipt")))

        scope = SimpleNamespace(keys=lambda: {}, fund_code=CODE)
        wrapped = runtime.TransactionalSources(conn, SimpleNamespace(consume=consume), scope, budget)
        if result in {"ok", "pending"}:
            wrapped.consume(_task(), scope=scope)
        else:
            with pytest.raises((RuntimeError, ValueError, TimeoutError)):
                wrapped.consume(_task(), scope=scope)
        assert not conn.in_transaction()
        assert conn.exec_driver_sql("SELECT count(*) FROM probe").scalar_one() == int(result == "ok")


def test_schema_precheck_does_not_write_other_databases(isolated_engine):
    with isolated_engine.connect() as conn:
        with pytest.raises(ValueError, match="DATABASE"):
            inspect_schema(conn)
        assert not conn.in_transaction()


def test_pending_execution_preserves_fund_and_binding(trial):
    scope = trial.scope
    account = dict(binding=digest(scope.keys()), owner_scope=scope.owner_hash, business_version=digest("account"),
                   pending=["advice_conditions"], advice_as_of=CHECKED)
    prep = Preparation(account_reader=lambda _: account, clock=lambda: datetime.fromisoformat(CHECKED))
    prep.scope = scope
    from unittest.mock import patch

    with patch("app.services.fund_f03_preparation.scope_of", return_value=scope):
        result = prep.execution({})
        assert result["status"] == "PENDING" and result["missing"] == ["advice_conditions"]
        account["owner_scope"] = digest("wrong")
        with pytest.raises(ValueError, match="ACCOUNT_VERSION"):
            prep.execution({})


@pytest.mark.parametrize("case", ["other_directory", "empty", "old", "disabled", "bound", "unarmed", "wrong_dir"])
def test_production_connector_is_scoped(tmp_path, monkeypatch, case):
    monkeypatch.setattr(runtime, "LOCAL", tmp_path)
    when = "2026-12-18T00:31:00+08:00" if case != "old" else CHECKED
    state = dict(checked_at=when, scope=[] if case == "empty" else [CODE],
                 scope_selection=select_single_holding(CODE, [CODE]))
    name = "daily-prediction-20261218-fund-" + ("008888" if case == "wrong_dir" else CODE)
    directory = tmp_path / ("other" if case == "other_directory" else name)
    backend = SimpleNamespace(directory=directory)
    if case in {"disabled", "bound"}:
        monkeypatch.setenv("FUND_DAILY_RESEARCH_WRITES", "0")
    if case == "bound":
        state["research_runtime"] = {"version": "bound"}
    if case == "wrong_dir":
        monkeypatch.setattr(runtime, "assert_daily_budget", lambda *_: None)
    if case in {"unarmed", "bound", "wrong_dir"}:
        with pytest.raises(ValueError, match="GATE_NOT_ACTIVE|DISABLED_ON_RESUME|READY_DIRECTORY"):
            runtime.connect(backend, state)
    else:
        assert runtime.connect(backend, state) is None


def test_marked_resume_cannot_fall_back():
    with pytest.raises(ValueError, match="PREPARATION_NOT_CONFIGURED"):
        bind(SimpleNamespace(connect_research=lambda state: None), {"research_runtime": {}})


@pytest.mark.parametrize("case", ["empty", "partial", "conflict", "wrong_source", "wrong_date"])
def test_fill_missing_current_quote_without_overwriting_a_conflict(trial, tmp_path, case):
    s = trial
    ref, _ = inspect_use(s.conn, s.scope, s.receipt)
    _ledger(tmp_path, s.scope, [_task()], [dict(_task(), status="NEW_VERIFIED", evidence_index_ref=ref)])
    plan = research_plan(tmp_path, s.scope, {"version": 1}, s.store)
    changes = {"partial": {"change_pct": 1}, "conflict": {"close": 99},
               "wrong_date": {"date": "2026-12-01"}, "wrong_source": {"source_ref": "another"}}
    market = {} if case == "empty" else {"000300.SH": changes[case]}
    data = dict(fund_code=CODE, information_cutoff=CUTOFF, market=market)
    if case not in ("empty", "partial"):
        with pytest.raises(ValueError, match="INDEX_CONFLICT"):
            plan.enrich(data)
        return
    enriched = plan.enrich(data)
    assert enriched["market"] == s.market and market != s.market
    assert len(enriched["f03_research"]["facts"]["indices"]["000300.SH"]["points"]) == 1
    assert plan.enrich(enriched) == enriched


@pytest.mark.parametrize("code,expected", [("002112", 4), ("008888", 3), ("017437", 13)])
@pytest.mark.parametrize("rollback", [False, True])
def test_daily_entry_uses_the_original_arm_and_keeps_distinct_dates(
        tmp_path, monkeypatch, code, expected, rollback, isolated_engine):
    from app.services import fund_daily_supplements as supplements
    from app.services import fund_ready_sources
    from app.services.fund_daily_runtime import LocalDailyBackend
    from app.services.fund_exposure_common import read
    from app.services.fund_ready_account import AccountReaders
    from app.services.prediction_window_v2 import window

    instant = datetime.fromisoformat("2026-12-18T07:05:00+08:00")
    directory = tmp_path / runtime.single_run_name(instant, code)
    directory.mkdir()
    selected = select_single_holding(code, [code])
    state = dict(scope=[code], scope_hash=digest([code]), scope_selection=selected, owner_user_id="owner",
                 checked_at=instant.isoformat(), window=window(instant), supplement_run_id="bound-123")
    checked = []
    monkeypatch.setattr(runtime, "LOCAL", tmp_path)
    monkeypatch.setattr(runtime, "now", lambda: instant)
    monkeypatch.setattr(runtime, "assert_daily_budget", lambda directory, at: checked.append(directory))
    monkeypatch.setattr(runtime, "get_nav_sample_storage_engine", lambda: isolated_engine)
    monkeypatch.setattr(runtime, "inspect_schema", lambda _: {"revision": runtime.REV})
    monkeypatch.setattr(AccountReaders, "positions", lambda self, scope: {"positive": True})
    monkeypatch.setattr(AccountReaders, "rating_options", lambda self, scope: {"sessions": ["2026-11-30"]})
    monkeypatch.setattr(supplements.DailySupplements, "check_storage", lambda self: None)
    monkeypatch.setattr(supplements, "save_pending", lambda *args, **kw: [])
    monkeypatch.setattr(fund_ready_sources, "ReadySources", lambda *a, **kw: SimpleNamespace(
        source_factory=lambda scope: SimpleNamespace(supports=lambda c, f: True), store=None))
    monkeypatch.setenv("FUND_DAILY_SHARED_WRITES", "0" if rollback else "1")
    monkeypatch.delenv("FUND_DAILY_RESEARCH_WRITES", raising=False)
    backend = object.__new__(LocalDailyBackend)
    backend.directory, backend.owner, backend.scope = directory, "owner", [code]
    backend.scope_selection, backend.window = selected, state["window"]
    backend.client = SimpleNamespace(close=lambda: None)
    bind(backend, state)
    service = backend.preparation
    profile = dict(market_cutoff=service.scope.cutoff, market_portfolio=dict(
        reports={code: dict(id="nominal", sourceUrl="https://example.org", endDate="2026-09-30",
                            publishedDate="2026-10-27")}, watch=[{"security": "AAPL.US"}]))
    work = backend.supplements(state, {code: profile})
    work.prepare(state)
    tasks = read(directory / "supplement-catalog.json")["tasks"]
    assert len(tasks) == expected and len({supplements.task_key(t) for t in tasks}) == expected
    assert all(t["information_cutoff"][11:16] == ("07:00" if code == "017437" else "00:30") for t in tasks)
    assert "f03_rating" not in state and state["research_runtime"]["version"] == runtime.BINDING
    assert state["research_runtime"].get("full_inputs", False) == rollback
    assert service.rating_input(state, code)["plan"]["rating_month"] == "2026-11"
    assert service.prepare_review(code, {})["preparation_status"] == "WAITING_SOURCE_REPAIR"
    assert not service.conn.in_transaction()
    assert checked and all(p == directory for p in checked)
    work.prepare(state)
    assert read(directory / "supplement-catalog.json")["tasks"] == tasks
    backend.close()
    assert service.conn is None


@pytest.mark.parametrize("held,n", [([], 0), (["017437"], 0), (["008888"], 3), (["002112"], 3),
                                    (["002112", "008888", "017437"], 4)])
def test_prefetch_limits_shared_symbols_to_held_funds(held, n):
    from app.commands.fund_ready_sources import selected

    picks = selected(held)
    assert len(picks) == n and set(picks.values()) <= set(held)
    assert ("980017.SZ" in picks) == ("008888" in held)
    assert ("000171.SH" in picks) == ("002112" in held)


@pytest.mark.parametrize("issue", ["ok", "different_calendar", "unverified"])
def test_verified_calendar_is_an_independent_program_check(issue, trial):
    from app.services.fund_ready_research import _calendar_check
    from app.services.prediction_window_v2 import window

    original = window(datetime.fromisoformat(CUTOFF))
    observed = dict(profile="现有沪深官方日历规则", calendar_version=original["calendar_version"])
    if issue == "different_calendar":
        observed["calendar_version"] = digest("unrelated")
    row = dict(status="REVIEW_REQUIRED" if issue == "unverified" else "REUSED_VERIFIED", observations=observed)
    assert bool(_calendar_check(trial.scope, original, row)) == (issue == "ok")
