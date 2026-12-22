"""按日演练的只读边界。只构造隔离输入，不启动正式任务或调用模型。"""

import io
import json
import os
from copy import deepcopy
from types import SimpleNamespace as Box

import pytest
from app.commands import fund_008888_round_trial as command
from app.services import fund_008888_formal_rating as monthly
from app.services import fund_008888_round_prepare as prep
from app.services import fund_008888_round_trial as trial
from app.services import fund_daily_commander as commander
from app.services import fund_daily_guard as guard
from app.services.direction_1d_protocol import digest

DAY = "2026-12-21"
AT = prep.cutoff_for(DAY)
CODE = prep.CODE


@pytest.mark.parametrize("action", ["start", "finish", "verify"])
def test_cli_routes_explicit_day_without_opening_a_trial(monkeypatch, capsys, action):
    calls = []

    def fake(*args, **kwargs):
        calls.append((args, kwargs))
        return {}

    monkeypatch.setattr(command, action, fake)
    monkeypatch.setattr(command.sys, "stdin", Box(buffer=io.BytesIO(b"{}")))
    assert command.main([action, "--trial", "fixture", "--day", DAY]) == 0
    assert calls == [(("fixture", {}) if action == "finish" else ("fixture",), {"day": DAY})]
    assert json.loads(capsys.readouterr().out) == {}


def test_trial_paths_and_cutoffs_do_not_mix_days():
    assert trial.folder("fixture") == trial.HOME / "fixture"
    assert trial.folder("fixture", DAY) != trial.folder("fixture")
    assert DAY in trial.folder("fixture", DAY).parts
    assert AT.isoformat() == "2026-12-21T00:30:00+08:00"
    assert prep.directory_for(DAY).name == "daily-prediction-20261221-fund-008888"
    assert prep.cutoff_for("2026-12-22").isoformat() == "2026-12-22T00:30:00+08:00"
    assert prep.cutoff_for("2027-03-12").isoformat() == "2027-03-12T00:30:00+08:00"
    for day in ("2026-12-19", "../2026-12-21", "20261221", "2027-02-29", "2027-W01-1", None):
        with pytest.raises(ValueError, match="ROUND_DAY"):
            trial.folder("fixture", day)
    item = dict(model=dict(cutoff=AT.isoformat()), original="v", sources=dict(original="v"))
    assert trial._matches_day(item, DAY)
    item["model"]["cutoff"] = prep.FIRST.isoformat()
    assert not trial._matches_day(item, DAY)


@pytest.fixture
def closed(monkeypatch, tmp_path):
    monkeypatch.setattr(prep, "ROOT", tmp_path)
    directory = prep.directory_for(DAY)
    gate = tmp_path / "daily-recovery" / "funds" / CODE
    report = gate / "reports" / DAY
    scope = Box(cutoff=AT.isoformat(), fund_code=CODE, keys=lambda: {"batch": "job"})
    monkeypatch.setattr(prep, "scope_of", lambda _: scope)
    monkeypatch.setattr(commander, "identity", lambda s: dict(job_id=s["supplement_run_id"]))
    binding = dict(job_id="job")
    proof = dict(published=False, binding=digest(scope.keys()), cutoff=scope.cutoff)
    market = dict(maintenance=dict(position="original"))
    state = dict(checklist_day=DAY, status="READY_FOR_DISPATCH", checked_at=scope.cutoff,
                 scope_selection=dict(ranked=[dict(fund_code=CODE)]), funds={}, supplement_run_id="job",
                 chip_rating_receipt=dict(digest=digest(proof)), scheduled_market_refresh=market, window={})
    profiles = {CODE: dict(market_cutoff=scope.cutoff)}
    summary = dict(stop_new_work=True, status="PAUSED_TOKEN_LIMIT")
    quality = dict(day=DAY, fund_code=CODE, phase="STOP", planned_at=scope.cutoff, armed_at=scope.cutoff,
                   stop_checked_at=scope.cutoff, stop_status=summary["status"], independent_rerun=False,
                   binding_hash=digest(binding), guard=summary, stop_invocation_id="stop", release_id=None,
                   advice_saved=None, saved_period_count=None, live_verified=None)
    ticket = dict(day=DAY, enabled=False, run_dir=str(directory), fund_code=CODE, identity=binding,
                  armed_at=scope.cutoff, thread_id="thread", paused_at=scope.cutoff, pause_status=summary["status"])
    stop = dict(status=summary["status"], accepted=False, checked_at=scope.cutoff, thread_id="thread",
                invocation_id="stop", guard=summary)
    guard = dict(identity=digest(binding), summary=summary)
    tasks, rechecks, catalog = dict(job_id="job", window={}), dict(job_id="job"), dict(job_id="job", window={})
    files = {directory / "run.json": state, directory / "fund-profiles.json": profiles,
             report / "execution-quality.json": quality, report / "work-guard.json": guard,
             gate / "armed.json": ticket, gate / "last-stop-check.json": stop,
             monthly._path(directory, digest(proof)): proof, directory / "simulation-market-refresh.json": market,
             directory / "supplement-tasks.json": tasks, directory / "source-rechecks.json": rechecks,
             directory / "supplement-catalog.json": catalog}
    for path in files:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.touch()
    monkeypatch.setattr(prep, "read", files.__getitem__)
    monkeypatch.setattr(prep, "TICKET_21", digest(ticket))
    monkeypatch.setattr(prep, "STOP_21", digest(stop))
    monkeypatch.setattr(prep, "ORIGINAL_21", digest([state, profiles, quality, guard, ticket, stop, proof,
                                                   market, tasks, rechecks, catalog]))
    return Box(**locals())


@pytest.mark.parametrize("change", ["status", "enabled", "stop", "published", "accepted", "profile",
                                    "job", "catalog", "proof", "guard", "cutoff"])
def test_original_rejects_changed_ticket_or_artifacts(closed, change):
    s = closed
    assert prep._original(DAY)[2] == prep.ORIGINAL_21
    target, key, changed = {
        "status": (s.state, "status", "CHECKING"), "enabled": (s.ticket, "enabled", True),
        "stop": (s.quality, "stop_status", "ACCEPTED"), "published": (s.quality, "release_id", "other"),
        "accepted": (s.stop, "accepted", True), "profile": (s.profiles[CODE], "other", True),
        "job": (s.state, "supplement_run_id", "other"), "catalog": (s.catalog, "tasks", ["changed"]),
        "proof": (s.proof, "published", True), "guard": (s.guard, "identity", "other"),
        "cutoff": (s.quality, "planned_at", prep.FIRST.isoformat()),
    }[change]
    target[key] = changed
    with pytest.raises(ValueError, match="CHIP_REPLAY_ROUND"):
        prep._original(DAY)


def test_after_rollover_read_the_pinned_ticket_and_stop_only(closed):
    s = closed
    for name in ("armed.json", "last-stop-check.json"):
        path = s.gate / name
        old = s.gate / "versions" / f"{digest(s.files[path])}.json"
        old.parent.mkdir(exist_ok=True)
        old.touch()
        s.files[old], s.files[path] = s.files[path], dict(day="2026-12-22")
    assert prep._original(DAY)[2] == prep.ORIGINAL_21
    s.files[old]["accepted"] = True
    with pytest.raises(ValueError, match="ROUND_TICKET"):
        prep._original(DAY)


@pytest.fixture
def terminal(monkeypatch, tmp_path):
    """下一次原派发。所有业务文件都是本测试自建样例。"""
    day = "2026-12-23"
    at = prep.cutoff_for(day)
    marker = at.isoformat()
    monkeypatch.setattr(prep, "ROOT", tmp_path)
    monkeypatch.setattr(prep, "now", lambda: at)
    directory = prep.directory_for(day)
    gate = tmp_path / "daily-recovery" / "funds" / CODE
    report = gate / "reports" / day
    scope = Box(cutoff=marker, fund_code=CODE, keys=lambda: {"batch": "one"})
    monkeypatch.setattr(prep, "scope_of", lambda _: scope)
    state = dict(checklist_day=day, status="READY_FOR_DISPATCH", checked_at=marker, scope=[CODE], owner_user_id="u",
                 scope_selection=dict(ranked=[dict(fund_code=CODE)]), funds={}, supplement_run_id="job",
                 scheduled_market_refresh=dict(maintenance=dict(position="balance")), window={})
    binding = commander.identity(state)
    ticket = dict(day=day, enabled=False, run_dir=str(directory), fund_code=CODE, identity=binding,
                  armed_at=marker, thread_id="thread", paused_at=marker, pause_status="PAUSED_TOKEN_RESERVE",
                  work_guard=guard.VERSION)
    summary = dict(status=ticket["pause_status"], stop_new_work=True, limit_tokens=guard.LIMIT, checked_at=marker)
    usage = dict(key=guard._key(ticket), identity=digest(binding), seen=[], dispatch={}, summary=summary)
    stop = dict(status=summary["status"], accepted=False, checked_at=marker, thread_id="thread", turn_id="turn",
                invocation_id="stop", guard=summary)
    dispatch = dict(fund_code=CODE, day=day, dispatch_count=1, planned_at=marker, thread_matched=True)
    quality = dict(day=day, fund_code=CODE, phase="STOP", planned_at=marker, armed_at=marker, stop_checked_at=marker,
                   key=digest([CODE, day, "thread", str(directory), marker]), stop_status=summary["status"],
                   independent_rerun=False, binding_hash=digest(binding), guard=summary, stop_invocation_id="stop",
                   dispatch_audit={"current": dispatch})
    task = dict(fund_code=CODE, field="advice_conditions", required_date=day)
    ledger = dict(job_id="job", window={}, day=day, fund_code=CODE, items=[dict(task, status="REVIEW_REQUIRED")])
    files = {directory / "run.json": state, directory / "fund-profiles.json": {CODE: dict(market_cutoff=marker)},
             gate / "armed.json": ticket, gate / "last-stop-check.json": stop,
             report / "execution-quality.json": quality, report / "work-guard.json": usage,
             directory / "simulation-market-refresh.json": state["scheduled_market_refresh"],
             directory / "supplement-tasks.json": dict(job_id="job", window={}),
             directory / "source-rechecks.json": dict(job_id="job", items=deepcopy(ledger["items"])),
             directory / "supplement-catalog.json": dict(job_id="job", window={}, tasks=[task]),
             directory / "supplement-funds/008888.json": ledger,
             directory / "worker-evidence/008888/observations/discovery.json":
                 dict(identity=binding, fund_code=CODE, cutoff=marker, evidence_eligible=False)}
    for path in files:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.touch()
    monkeypatch.setattr(prep, "read", files.__getitem__)
    monkeypatch.setattr(guard, "read", files.__getitem__)
    return Box(**locals())


@pytest.mark.parametrize("field", ["enabled", "key", "rerun", "thread", "time", "invocation", "binding", "guard",
                                   "catalog", "ledger", "cutoff", "incomplete", "dispatch", "accepted"])
def test_next_day_requires_an_independently_bound_closed_batch(terminal, field):
    s = terminal
    assert prep._original(s.day)[0] == s.state
    obj, key, wrong = {
        "enabled": (s.ticket, "enabled", True), "key": (s.quality, "key", "another"),
        "rerun": (s.ticket, "independent_rerun", True), "thread": (s.stop, "thread_id", "another"),
        "time": (s.ticket, "paused_at", "later"), "invocation": (s.stop, "invocation_id", "other"),
        "binding": (s.ticket, "identity", {}), "guard": (s.usage, "identity", "wrong"),
        "catalog": (s.task, "field", "wrong"), "ledger": (s.ledger["items"][0], "status", "NEW_VERIFIED"),
        "cutoff": (s.quality, "planned_at", AT.isoformat()), "incomplete": (s.quality, "phase", "BOUND"),
        "dispatch": (s.dispatch, "thread_matched", False), "accepted": (s.stop, "accepted", True),
    }[field]
    obj[key] = wrong
    with pytest.raises(ValueError):
        prep._original(s.day)


def test_accepted_release_and_time_limit_need_their_own_proof(terminal):
    s = terminal
    s.summary.update(status="OPEN", stop_new_work=False)
    s.ticket["pause_status"] = s.stop["status"] = s.quality["stop_status"] = "PAUSED_TIME_LIMIT"
    assert prep._original(s.day)[0] == s.state
    s.ticket["accepted_at"] = s.ticket.pop("paused_at")
    del s.ticket["pause_status"]
    s.stop.update(status="ACCEPTED", accepted=True, identity=s.binding)
    s.quality.update(stop_status="ACCEPTED", live_verified=True, release_id="one",
                     saved_period_count=4, advice_readback=True)
    s.state.update(status="CLOSED")
    assert prep._original(s.day)[0] == s.state
    s.quality["advice_readback"] = False
    with pytest.raises(ValueError, match="ROUND_ACCEPTED"):
        prep._original(s.day)


def test_actual_version_wrapper_after_another_dispatch(terminal):
    s = terminal
    before = prep._original(s.day)[2]
    for name in ("armed.json", "last-stop-check.json"):
        value = s.files[s.gate / name]
        wrapper = dict(source_file=name, value=value)
        path = s.gate / "versions" / f"{digest(wrapper)}.json"
        path.parent.mkdir(exist_ok=True)
        path.touch()
        os.utime(path, (s.at.timestamp(), s.at.timestamp()))
        s.files[path] = wrapper
        s.files[s.gate / name] = dict(day="2026-12-24")
    assert prep._original(s.day)[2] == before
    wrapper["value"]["invocation_id"] = "other"
    with pytest.raises(ValueError, match="ROUND_ARCHIVE"):
        prep._original(s.day)


def test_following_day_stages_only_the_original_scope_without_reusing_approvals(terminal, monkeypatch):
    from datetime import timedelta

    s = terminal
    later = s.at + timedelta(days=1)
    monkeypatch.setattr(prep, "now", lambda: later)
    folder = s.tmp_path / ".trial-008888-round-fixture"
    folder.mkdir()
    monkeypatch.setattr(prep, "PROJECT", s.tmp_path / "project")
    profile = dict(market_portfolio=dict(basis="DISCLOSED_ONLY", share="C"))
    s.state.update(status="CLOSED", research_runtime={}, scope_hash=digest([CODE]),
                   chip_auto_receipts={"version": "historical"}, chip_rating_receipt={"status": "prior"},
                   advice={"published": True}, f03_preparation={"coverage_version": "old", "missing": []})
    original = deepcopy(s.state)
    updated = dict(position="current", parts=dict(rating=dict(checks=[], status="CHECKED", missing_count=0)))
    market = dict(formal=False, maintenance=updated, items=[{}])
    s.files[folder / "simulation-market-refresh.json"] = market

    def bind(staged):
        assert commander.identity(staged) == s.binding
        assert staged["status"] == "READY_FOR_DISPATCH" and staged["replay_only"] is True
        assert not {"chip_auto_receipts", "chip_rating_receipt", "advice"} & set(staged)
        staged["f03_preparation"]["coverage_version"] = "new"

    svc = Box(bind=bind, prepare_market=lambda *_: market, _options={CODE: {}}, clock=lambda: later,
              readers=Box(positions=lambda _: {"positive": True}, clock=lambda: later))
    monkeypatch.setattr(prep, "ReadyPreparation", lambda _: svc)
    monkeypatch.setattr(prep, "freeze", lambda *a: profile)
    monkeypatch.setattr(prep.stage, "checked", lambda *a, **kw: dict(approved=False))
    monkeypatch.setattr(prep, "_monthly", lambda *a, **kw: {"published": False})
    init, *_ = prep._initialize(s.state, profile, folder, lambda: None, day=s.day)
    assert svc.clock() == s.at and svc.readers.clock() == later and init["simulation_clock"]["formal"] is False
    assert not init["current_position_version_matches"] and s.state == original


def test_retained_trial_binding_and_readback(tmp_path, monkeypatch):
    monkeypatch.setattr(prep, "PROJECT", tmp_path / "project")
    for bad in ("../a", ".trial-008888-round-z", ".trial-008888-round-aaaaaaaaaaab/child"):
        with pytest.raises(ValueError, match="ROUND_ISOLATION"):
            prep.evidence_path(bad)
    path = prep.evidence_path(".trial-008888-round-aaaaaaaaaaab")
    with prep._workspace(path):
        for name in ("run.json", "fund-profiles.json", "supplement-catalog.json", "supplement-funds/008888.json",
                     "worker-evidence/008888/observations/discovery.json", "simulation-market-refresh.json"):
            file = path / name
            file.parent.mkdir(parents=True, exist_ok=True)
            file.write_bytes(b"{}")
    record = dict(trial="test", original="original", model_hash="inputs", evidence_directory=path.name)
    proof = trial._evidence_binding(path, record, DAY)
    trial.save_once(path / "round-isolation.json", proof)
    record["evidence_hash"] = digest(proof)
    assert trial.retained_evidence(record, day=DAY) == path
    with pytest.raises(ValueError, match="ROUND_EVIDENCE_CHANGED"):
        trial.retained_evidence(dict(record, trial="another"), day=DAY)
    with pytest.raises(ValueError, match="ROUND_ISOLATION"), prep._workspace(path):
        pytest.fail("cannot reuse existing directory")
    (path / "run.json").write_bytes(b'{"change":1}')
    with pytest.raises(ValueError, match="ROUND_EVIDENCE_CHANGED"):
        trial.retained_evidence(record, day=DAY)


def test_isolation_recomputes_receipt_and_tracks_changed_position(closed, monkeypatch, tmp_path):
    s = closed
    folder = tmp_path / ".trial-008888-round-test"
    folder.mkdir()
    monkeypatch.setattr(prep, "PROJECT", tmp_path / "project")
    profile = dict(market_portfolio=dict(basis="DISCLOSED_ONLY", share="C"))
    s.state["f03_preparation"] = dict(coverage_version="original", missing=["old"])
    original = deepcopy(s.state)
    updated = dict(position="current", parts=dict(rating=dict(checks=[], status="CHECKED", missing_count=1)))
    market = dict(formal=False, maintenance=updated, items=[{}])
    s.files[folder / "simulation-market-refresh.json"] = market

    def bind(staged):
        assert "chip_rating_receipt" not in staged
        staged["f03_preparation"]["coverage_version"] = "new"

    service = Box(bind=bind, prepare_market=lambda *_: market, _options={CODE: {}},
                  readers=Box(positions=lambda _: {"positive": True}))
    monkeypatch.setattr(prep, "ReadyPreparation", lambda _: service)
    monkeypatch.setattr(prep, "freeze", lambda *a: profile)
    monkeypatch.setattr(prep.stage, "checked", lambda *a, **kw: dict(approved=False))
    proof = {"applicability": {"verified": 1}}
    monkeypatch.setattr(prep, "_monthly", lambda *a, **kw: proof)
    init, *_ = prep._initialize(s.state, profile, folder, lambda: None, day=DAY)
    assert init["positive"] and init["current_position_version_matches"] is False
    assert init["formal_review"] == proof and not init["original_coverage_matches"]
    assert s.state == original


def test_packet_limits_receipt_and_preserves_advice_only(monkeypatch):
    monkeypatch.setattr(trial, "targets", lambda t, _: {"cutoff": t.isoformat()})
    proof = dict(remaining=1, verified=["rating_return"], pending=["rating_cost"], checked_dependencies=1,
                 applicability={"count": 1}, published=False, private="hidden")
    rating = dict(fund_code=CODE, published=False, formal=False, read_back=True, score="42", dimensions=[0] * 5,
                  as_of="2026-11-30", status="ESTIMATED", weights={}, gaps=[], pending=["fee"], sources={})
    prepared = dict(fund_code=CODE, cutoff=AT.isoformat(), formal=False, rating=rating, versions={}, market={},
                    initialization=dict(positive=True, current_position_version_matches=False, formal_review=proof),
                    account=dict(positive=True, execution_approved=False, advice_only=True),
                    local=dict(nav={}, fees={}, fundamentals={}, companies={}), gaps=[], blocked_sections=[])
    result = trial.packet(prepared, {}, day=DAY)
    assert result["account"]["current_position_version_matches"] is False
    assert result["rating"]["evidence_review"]["applicability"] == proof["applicability"]
    assert "hidden" not in str(result)
    del proof["applicability"]
    assert "applicability" not in trial.packet(prepared, {}, day=DAY)["rating"]["evidence_review"]
    # 整包远小于演练上限，也必须能按正式入口逐次输出并对齐同版数据。
    prepared["initialization"]["auto_review"] = dict(checks_passed=True, published=False, counts={}, breadth={})
    startup = dict(guard_fixture=True, formal=False, limit=4096, bytes=dict(overview=3200, round=4096, checks=3000),
                   periods=result["targets"], rating="42", nav={"through": "2026-12-18"})
    prepared["initialization"]["startup"] = startup
    prepared["market"]["through"] = "2026-12-18"
    assert trial.packet(prepared, {}, day=DAY)["published"] is False
    for key in ("overview", "round", "checks"):
        before = startup["bytes"][key]
        startup["bytes"][key] = 4097
        with pytest.raises(ValueError, match="DAILY_FOCUS"):
            trial.packet(prepared, {}, day=DAY)
        startup["bytes"][key] = before
    for key, wrong in (("rating", "99"), ("periods", {}), ("nav", {"through": "2026-12-21"})):
        before = startup[key]
        startup[key] = wrong
        with pytest.raises(ValueError, match="DAILY_FOCUS"):
            trial.packet(prepared, {}, day=DAY)
        startup[key] = before
    prepared["account"]["advice_only"] = False
    with pytest.raises(ValueError, match="POSITION"):
        trial.packet(prepared, {}, day=DAY)
