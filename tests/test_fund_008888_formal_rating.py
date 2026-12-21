"""月评本地原件只能证明对应补件。试件、业务批次及用户资料相互隔离。"""

from copy import deepcopy
from datetime import timedelta
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace

import pytest
from app.services import fund_008888_formal_rating as form
from app.services import fund_daily_commander as commander
from app.services import fund_daily_guard as guard
from app.services import fund_daily_quality as quality
from app.services import fund_f03_preparation as f03
from app.services import fund_stage4_runtime as stage
from app.services import simulation_recovery
from app.services.direction_1d_protocol import digest
from app.services.fund_008888_daily_scope import CODE, FIRST
from app.services.fund_evidence_index import Scope
from app.services.fund_exposure_common import read, save
from app.services.fund_materials_store import versioned_save
from app.services.fund_rating_chip_composite import WEIGHTS
from app.services.fund_ready_account import AccountReaders
from app.services.fund_ready_runtime import ReadyPreparation

MONTH = "2026-11-30"
NOW = FIRST + timedelta(minutes=1)
END = FIRST + timedelta(minutes=30)
KEY = (CODE, form.RETURN, MONTH)


@pytest.fixture
def data(monkeypatch, tmp_path):
    scope = Scope(digest("test"), CODE, "trial", FIRST.isoformat())
    monkeypatch.setattr(form, "scope_of", lambda state: scope)
    monkeypatch.setattr(f03, "scope_of", lambda state: scope)
    monkeypatch.setattr(simulation_recovery, "check_storage", lambda: None)
    events = {}
    returns = dict(method="adjusted", scope=digest(scope.keys()), published=False, event_coverage=False,
                   zero_inferred=False, as_of=MONTH, directory="periods", receipts={},
                   result=dict(weight_pct=25, score="35", ranks=["3/3", "2/3"],
                               windows={"three_year": dict(max_drawdown_pct="52.88")}))
    for code in form.returns.GROUP:
        key = "dividend" if code == CODE else "dividend:" + code
        events[key] = dict(directory_proof="periods", nav=code, dividend="open", adjusted_curve=digest(code),
                           local_verification={"version": digest(key), "remaining": "核实施或未分配证明"})
        returns["receipts"][code] = dict(nav=code, events="open", curve=digest(code))
    deps = {k: ["adjusted_return"] if k == form.RETURN else list(events) for k in form.FIELDS}
    checks = dict(events, adjusted_return=returns)
    options = dict(available={"_rating_checks": checks}, dossier_ref=dict(sha256=digest("document")))
    plan = dict(as_of=MONTH, dependencies=deps, missing=list(events),
                maintenance=dict(return_basis="REPLAY_ADJUSTED_NAV", checks=checks))
    monkeypatch.setattr(form, "plan_rating", lambda *a, **k: plan)
    monkeypatch.setattr(form, "rating_gaps", lambda _, name, day: dict(
        missing=[] if name == form.RETURN else list(events), restricted=list(events), dependencies=deps[name]))
    monkeypatch.setattr(form.returns, "replay", lambda sc, opts, proof: deepcopy(proof))
    monkeypatch.setattr(AccountReaders, "rating_options", lambda self, sc: deepcopy(options))
    market = dict(scope=[CODE], information_cutoff=scope.cutoff)
    part = dict(fund_code=CODE, as_of=MONTH, rating_published=False, frozen_changed=False,
                status="REVIEW_REQUIRED", plan_hash=digest(plan), checks=checks)
    maintenance = dict(parts=dict(rating=part), market=digest(market), scope=digest(scope.keys()),
                       observed_at=NOW.isoformat(), approved=False, version=stage.VERSION)
    detail = stage._pack_rating(maintenance, options)
    save(stage._checks_path(tmp_path, digest(detail)), detail, share_materials=False)
    maintenance["receipt"] = digest(maintenance)
    market["maintenance"] = maintenance
    save(tmp_path / "simulation-market-refresh.json", market, share_materials=False)
    window = {"base_nav_date": "2026-12-18", "target_nav_date": "2026-12-21"}
    frozen = dict(binding=digest([scope.keys(), window]), coverage_version=digest(options),
                  dossier_version=digest(options["dossier_ref"]), missing=list(events), dependencies=deps)
    state = dict(checked_at=FIRST.isoformat(), scope=[CODE], research_runtime={"version": "test"},
                 f03_preparation=frozen, scheduled_market_refresh=market, window=window, owner_user_id="test",
                 supplement_run_id="trial")
    service = ReadyPreparation(tmp_path, clock=lambda: NOW)
    service.scope, service.guard, service._options = scope, lambda: None, {CODE: options}
    tasks = [dict(fund_code=CODE, field=k, required_date=MONTH) for k in form.FIELDS]
    dims = [dict(key=form.KEYS[k], score="35", explanation="取值状态：当期。") for k in WEIGHTS]
    rating = dict(fundCode=CODE, asOfDate=MONTH, dimensions=dims, scoreCoverage=dict(pointWeight="100"))
    return SimpleNamespace(root=tmp_path, state=state, tasks=tasks, service=service, opts=options, proof=returns,
                           rating=rating, scope=scope, plan=plan)


def start(d, **kwargs):
    return form.initialize(d.root, d.state, d.service, d.tasks, {}, deadline=kwargs.get("end", END))


def verify(d, rows):
    return form.audit(d.root, d.state, list(rows.values()), rating=d.rating)


def test_bound_options_without_copied_series_and_no_duplicate(data):
    d = data
    assert "f03_rating" not in d.state
    assert d.service.bound_rating_options(d.state, CODE) == d.opts
    rows = start(d)
    assert len(rows) == 6 and rows[KEY]["status"] == "REUSED_VERIFIED"
    assert all(r["status"] == "ACCESS_REQUIRED" for k, r in rows.items() if k != KEY)
    record = verify(d, rows)
    assert record["verified"] == [form.RETURN] and record["remaining"] == record["checked_dependencies"] == 3
    assert not record["published"] and not record["fully_verified"]
    assert len({r["evidence_ref"] for r in rows.values()}) == 1
    assert form.initialize(d.root, d.state, d.service, d.tasks, rows, deadline=END) == {}
    d.state["f03_preparation"]["coverage_version"] = digest("stale")
    with pytest.raises(ValueError, match="READY_RATING_CHANGED"):
        d.service.bound_rating_options(d.state, CODE)


@pytest.mark.parametrize("key", ["scope", "zero", "unapproved", "price", "directory", "month", "weight"])
def test_wrong_curve_or_scope_never_approved(data, key):
    p = data.proof
    if key == "scope":
        p["scope"] = digest("previous")
    elif key == "zero":
        p["zero_inferred"] = True
    elif key == "unapproved":
        p["event_coverage"] = True
    elif key == "price":
        p["receipts"][CODE]["curve"] = digest("other")
    elif key == "directory":
        p["directory"] = "unrelated"
    elif key == "month":
        p["as_of"] = "2026-10-30"
    else:
        p["result"]["weight_pct"] = 100
    with pytest.raises(ValueError, match="CHIP_RECEIPT_RETURN"):
        form._replay(data.scope, data.plan, data.opts)


@pytest.mark.parametrize("bad", ["sha", "status", "version", "observations", "date", "move", "stripped",
                                 "claim", "edited", "missing", "changed", "score", "carried", "month", "grant",
                                 "coverage", "window", "checks", "market", "time", "duplicate"])
def test_replay_rejects_changed_references(data, bad, monkeypatch):
    d = data
    rows = start(d)
    row, path = rows[KEY], Path(rows[KEY]["evidence_ref"])
    pending = rows[CODE, "rating_cost", MONTH]
    if bad == "sha":
        row["evidence_sha256"] = digest("unrelated")
    elif bad == "status":
        pending["status"] = "NEW_VERIFIED"
    elif bad == "version":
        d.state["chip_rating_receipt"]["digest"] = digest("old")
    elif bad == "observations":
        row["observations"]["details"]["score"] = "100"
    elif bad == "date":
        row["required_date"] = "2026-09-30"
    elif bad == "move":
        other = d.root / "other.json"
        other.write_bytes(path.read_bytes())
        row["evidence_ref"] = str(other)
    elif bad == "stripped":
        row.update(observations={}, attempted_source="claim", evidence_ref="other.json")
        d.state.pop("chip_rating_receipt")
        for other in rows.values():
            other.update(observations={}, attempted_source="claim", evidence_ref="other.json")
    elif bad == "claim":
        pending.update(status="REUSED_VERIFIED", observations={"verified": True},
                       attempted_source="claim", evidence_ref="other.json")
    elif bad == "edited":
        save(path, dict(read(path), published=True), replace=True, share_materials=False)
        for item in rows.values():
            item["evidence_sha256"] = sha256(path.read_bytes()).hexdigest()
    elif bad == "missing":
        del rows[KEY]
    elif bad == "changed":
        d.state["scope"] = ["002112"]
    elif bad in {"score", "carried"}:
        component = next(r for r in d.rating["dimensions"] if r["key"] == form.KEYS["return"])
        component.update(score="98" if bad == "score" else "35",
                         explanation="取值状态：当期。" if bad == "score" else "取值状态：沿用 2026-09-30 实测。")
    elif bad == "month":
        d.rating["asOfDate"] = "2026-09-30"
    elif bad == "grant":
        monkeypatch.setattr(form.returns, "replay", lambda sc, opts, proof: dict(proof, revoked=True))
    elif bad == "coverage":
        d.opts["available"]["new"] = True
    elif bad == "window":
        d.state["window"]["target_nav_date"] = "2026-12-22"
    elif bad == "checks":
        file, = (d.root / "rating-checks").glob("*.json")
        save(file, {}, replace=True, share_materials=False)
    elif bad == "market":
        d.state["scheduled_market_refresh"]["extra"] = True
    elif bad == "time":
        row["attempted_at"] = END.isoformat()
    else:
        rows["other"] = row
    with pytest.raises(ValueError):
        verify(d, rows)


@pytest.mark.parametrize("case", ["expired", "not_armed", "other", "public", "wrong_date", "during"])
def test_no_early_or_late_or_wrong_attempt(data, case):
    d = data
    if case == "other":
        d.state["scope"] = ["017437"]
    if case in {"public", "wrong_date"}:
        for t in d.tasks:
            t.update({"information_cutoff": FIRST.isoformat()} if case == "public" else {"required_date": None})
    if case == "during":
        times = iter([NOW, NOW, END])
        d.service.clock = lambda: next(times)
    assert not start(d, end={"expired": NOW, "not_armed": None}.get(case, END))
    assert "chip_rating_receipt" not in d.state and not (d.root / "worker-evidence").exists()


def test_catalog_to_merge_and_business_quality(data, monkeypatch):
    """三项与月评无关的必备字段仅用测试夹具。不能把这组隔离试件用于业务交付。"""
    d = data
    monkeypatch.setattr(guard, "collection_deadline", lambda *args: END)
    monkeypatch.setattr(commander, "quality_code", lambda state: None)
    monkeypatch.setattr(commander, "is_midnight", lambda window: False)
    extras = [dict(fund_code=CODE, field=name, required_date="2026-12-20")
              for name in ("advice_conditions", "advice_ledger", "prediction_exposure")]
    header = dict(job_id="trial", window=d.state["window"])
    versioned_save(d.root / "supplement-catalog.json", dict(header, tasks=d.tasks + extras))
    service = SimpleNamespace(prepare=lambda state: None, preparation=d.service, previous={})
    result = commander.initialize_material_ledger(d.root, d.state, service)
    assert result["counts"] == dict(REUSED_VERIFIED=1, ACCESS_REQUIRED=5, NOT_ATTEMPTED=3)
    ledger = d.root / "supplement-funds" / (CODE + ".json")
    rows = read(ledger)["items"]
    receipt = dict(items=rows, reviewed_by="test", identity=commander.identity(d.state), fund_code=CODE)
    local = d.root / "fixture.json"
    local.write_bytes(b'{"test":true}')
    for row in rows[-3:]:
        row.update(status="REVIEW_REQUIRED", attempted_at=NOW.isoformat(), evidence_ref=str(local),
                   evidence_sha256=sha256(local.read_bytes()).hexdigest(), observations=dict(gap_effect="QUALIFY"))
    original = rows[0]["observations"]["version"]
    rows[0]["observations"]["version"] = digest("wrong job")
    with pytest.raises(ValueError, match="ROW_CHANGED"):
        commander.merge_worker_receipt(d.root, d.state, receipt, project=d.root)
    assert read(ledger)["items"][0]["observations"]["version"] == original
    rows[0]["observations"]["version"] = original
    merged = commander.merge_worker_receipt(d.root, d.state, receipt, project=d.root)
    assert merged["pending_item_count"] == 8
    business = {"ratings": {"readback": [d.rating]}}
    with pytest.raises(ValueError, match="DEPENDENCIES_PENDING"):
        quality.check_ledger(d.root, d.state, CODE, FIRST, business)
    dimension = next(row for row in d.rating["dimensions"] if row["key"] == form.KEYS["execution"])
    dimension["explanation"] = "取值状态：沿用 2026-09-30 实测。"
    d.rating["scoreCoverage"] = dict(pointWeight="75", missingWeight="25")
    result = quality.check_ledger(d.root, d.state, CODE, FIRST, business)
    assert result["local_rating"]["verified"] == [form.RETURN]
    assert set(result["local_rating"]["pending"]) == set(form.FIELDS) - {form.RETURN}
    assert not result["local_rating"]["fully_verified"] and len(result["critical_pending"]) == 8
    next(row for row in d.rating["dimensions"] if row["key"] == form.KEYS["return"])["score"] = "99"
    with pytest.raises(ValueError, match="RETURN_SCORE"):
        quality.check_ledger(d.root, d.state, CODE, FIRST, business)


def test_preparation_reader_supplies_same_bound_data(data, monkeypatch):
    from app.services.fund_daily_supplements import DailySupplements

    runner = DailySupplements.__new__(DailySupplements)
    runner.window, runner.preparation, runner.discovery_state = data.state["window"], data.service, data.state
    runner._indexed_quote = lambda key: False
    prepared = dict(required_date=MONTH, plan=data.plan)

    def acquire():
        return runner.acquire(data.tasks[0], {}, {}, {}, {}, dict(rating_inputs={CODE: prepared}))

    assert "f03_rating" not in data.state
    assert acquire()["status"] == "REUSED_VERIFIED"
    data.opts["available"]["changed"] = True
    assert acquire()["status"] == "REVIEW_REQUIRED"


def test_html_rate_values_remain_pre_tax(monkeypatch):
    from app.services import fund_stage3_terms as terms
    from app.services import fund_stage4_rating_access as access

    saved = {"retention_days": 10}
    session = SimpleNamespace(execute=lambda sql: SimpleNamespace(
        mappings=lambda: SimpleNamespace(first=lambda: saved)))
    monkeypatch.setattr(access, "_access", lambda *args: (FIRST, [MONTH]))
    texts = []
    monkeypatch.setattr(access, "_read", lambda *args: (b"<html><body>0.35</body></html>", "version"))
    monkeypatch.setattr(terms, "rates", lambda *values: texts.extend(values))
    output = access._existing(session, None, "cash_rate", [MONTH], FIRST, {})
    assert texts == ["0.35", "0.35"]
    assert output["status"] == "TAX_AND_CONTRACT_REQUIRED"
