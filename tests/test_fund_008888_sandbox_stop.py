"""仅使用隔离样例和本地 SQLite。通过及拒绝均调用真实 Commander 和 Stop。"""

import json
import sqlite3
import sys
from contextlib import closing
from datetime import datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory

import pytest
from app.commands.fund_daily_commander import verify_readback
from app.services import fund_008888_sandbox_identity as scope
from app.services import fund_008888_sandbox_stop as stop
from app.services import fund_daily_budget as budget
from app.services import fund_daily_guard as guard
from app.services import prediction_trial_v2
from app.services.direction_1d_protocol import digest
from app.services.fund_008888_auto_index import QUOTE_POLICY
from app.services.fund_008888_sandbox_release import _IsolatedCommander
from app.services.fund_daily_analysis import PERIODS, VERSION
from app.services.fund_daily_commander import Commander, business_result, identity
from app.services.fund_daily_originals import audit_supplement_originals
from app.services.fund_daily_quality_readback import quality_passed
from app.services.fund_daily_scope import select_single_holding, single_run_name
from app.services.fund_exposure_common import read, save
from app.services.prediction_daily_guidance import scheduled_information_cutoff
from app.services.prediction_window_v2 import window
from tests.test_fund_daily_resources import MAIN, _header
from tests.test_fund_daily_wait_reserve import USAGE, _records, _value

AT = datetime.fromisoformat("2026-12-21T01:00:00+08:00")
CODE = scope.CODE


@pytest.fixture
def trial(tmp_path, monkeypatch, request):
    if hasattr(request, "param"):
        monkeypatch.setattr(sys.modules[__name__], "AT", AT.replace(day=request.param))
    monkeypatch.setattr(scope, "BASE", tmp_path)
    monkeypatch.setattr(stop, "now", lambda: AT + timedelta(days=1))
    monkeypatch.setattr(budget, "GATE_ROOT", None)  # 若按正式目录查票，会直接失败。
    root = scope.folder(str(AT.date()), "test-a")
    batch = root / "batch"
    stamp = AT.isoformat()
    meta = dict(day=str(AT.date()), trial=root.name, job_id="test-008888", started_at=stamp, formal=False,
                fund_code=CODE)
    state = dict(scope=[CODE], scope_hash=digest([CODE]), scope_selection=select_single_holding(CODE, [CODE]),
                 sandbox_008888="FRESH_V1", sandbox_only=True, formal=False, published=False, status="OPEN",
                 checked_at=stamp, created_at=stamp, window=window(AT), supplement_run_id=meta["job_id"],
                 owner_user_id="test")
    if AT.day == 24:
        state["quote_policy"] = QUOTE_POLICY
    save(root / "start.json", dict(meta, window=state["window"]))
    prepared = dict(state=state, formal=False, versions=dict(batch=digest(state), evidence=digest({})), local={},
                    timing=dict(within_30_minutes=True), initialization=dict(positive=True))
    save(root / "prepared.json", prepared)
    header = dict(job_id=meta["job_id"], window=state["window"])
    data = {"run.json": state, "supplement-execution.json": dict(header, counts={}),
            "source-rechecks.json": dict(header, items=[]), "supplement-tasks.json": dict(header, tasks=[]),
            "supplement-catalog.json": dict(header, tasks=[dict(fund_code=CODE, field="advice_conditions")]),
            "simulation-market-refresh.json": {}, "fund-profiles.json": {},
            "supplement-funds/008888.json": dict(header, fund_code=CODE, day=meta["day"], items=[]),
            "fund-business/008888/business-status.json": dict(fund_code=CODE, identity=identity(state))}
    for name, value in data.items():
        save(batch / name, value)
    command = Commander(batch, state, AT)
    command.control["events"].append(dict(action="ACCEPT", at=stamp))
    command.control["acceptances"][CODE] = dict(fingerprint=command.fingerprint(CODE), checked_at=stamp)
    save(batch / "commander.json", command.control)
    snapshot = command.snapshot(check_originals=True)
    save(batch / "commander-next.json", snapshot)
    issues = ["FRESH_ACCOUNT_PENDING:advice_conditions"]
    live = dict(checked_at=stamp, formal=False, sandbox_008888="FRESH_V1", issues=issues, status="INCOMPLETE",
                holdings_results_verified=False, daily_quality=dict(passed=False, issues=issues),
                commander_identity=identity(state), commander_fingerprint=snapshot["verification_fingerprint"],
                original_storage=snapshot["original_storage"])
    save(batch / "commander-live-check.json", live)
    blockers = [*issues, "FRESH_FINISH_" + snapshot["status"]]
    delivery = dict(passed=False, published=False, execution_approved=False, formal=False, blockers=blockers,
                    receipt_hashes=stop._receipt_hashes(batch), steps=dict(finish=dict(status="NOT_REACHED"),
                    verify=dict(status="BLOCKED", issues=issues)))
    delivery["binding_hash"] = digest([state, delivery])
    save(root / "delivery.json", delivery)
    save(root / "validation.json", dict(meta, prepared_hash=digest(prepared), finished_at=stamp, read_back=True,
         verification_hash=digest(dict(delivery, read_back=True)), passed=False, published=False,
         execution_approved=False, orders=0, blockers=blockers))
    return root


@pytest.fixture
def closed(trial):
    batch = trial / "batch"
    state = read(batch / "run.json")
    job, planning = state["supplement_run_id"], state["window"]
    cutoff = scheduled_information_cutoff(planning, CODE).isoformat()
    header = dict(job_id=job, day=str(AT.date()), base_nav_date=planning["base_nav_date"],
                  target_nav_date=planning["target_nav_date"])
    row = dict(fund_code=CODE, field="advice_conditions", status="ACCESS_REQUIRED",
               summary="测试样例", evidence_ref="test", next_source="待核")
    save(batch / "source-rechecks.json", dict(header, items=[row]), replace=True)
    save(batch / "supplement-tasks.json", dict(job_id=job, window=planning, tasks=[row]), replace=True)
    save(batch / "supplement-execution.json", dict(header, counts={"ACCESS_REQUIRED": 1}, item_count=1,
                                                   pending_item_count=1), replace=True)
    save(batch / "worker-evidence/008888/observations/test.json", {"example": True})
    rating = dict(fundCode=CODE, status="SCORED", asOfDate="2026-11-30", score=62, scoreCoverage=dict(pointWeight=100),
                  dimensions=[dict(key=key, score=62, explanation="取值状态：当期。")
                              for key in ("efficiency", "return", "risk", "holdings", "cost")])
    periods = [dict(horizon=h, review_complete=True, direction_available=True, counts_as_dated_forecast=True,
                    record_ids=[f"release:{CODE}:{h}"]) for h in PERIODS]
    item = dict(fund_code=CODE, status="READY", decision="HOLD", inputs_current=True, read_back=True,
                checklist_current_predictions=True, company_release_id="release", report_id="advice")
    execution = dict(status="VERIFIED", fixture=True)
    business = dict(identity=identity(state), fund_code=CODE, periods=periods,
                    ratings=dict(readback=[rating], checklist_month_covered=[CODE], newRule=dict(items=[rating])),
                    advice=dict(items=[item], f03_execution=execution))
    save(batch / "fund-business/008888/business-status.json", business, replace=True)
    store = stop.Storage(batch, state)
    store.insert("forecast", dict(release_id="release"))
    store.insert("rating", dict(rating=rating))
    store.insert("presentation", dict(review=dict(periods=periods)))
    store.insert("advice", dict(report=dict(ratingSnapshot=rating, reportId="advice", periodAssessments=periods),
                                execution=execution))
    analysis = dict(version=VERSION, fund_code=CODE, cutoff=cutoff, basis_hash=digest("test"),
                    metrics={"test": 1}, periods=dict.fromkeys(PERIODS, True))
    coverage = dict(as_of=rating["asOfDate"], kind="样例", measured_pct=100, carried_pct=0,
                    default_pct=0, interval_pct=0, missing_pct=0)
    quality = dict(passed=True, issues=[], fund_code=CODE, information_cutoff=cutoff, rating=coverage,
                   ledger=dict(done=True), refresh=dict(done=True),
                   release=dict(release_id="release", periods=sorted(PERIODS), analysis=analysis))
    command = _IsolatedCommander(batch, state, lambda: AT, lambda: None)
    command.change("accept", code=CODE)
    live = dict(checked_at=AT.isoformat(), formal=False, sandbox_008888="FRESH_V1", issues=[], status="SUCCEEDED",
                daily_quality=quality)
    verify_readback(command, live, [CODE], {CODE: business_result(business, state, CODE)},
                    quality_passed(state, quality), audit_supplement_originals(batch))
    save(batch / "commander-live-check.json", live, replace=True)
    command.at = AT + timedelta(seconds=3)
    assert command.change("finish")["can_finish"]
    stages = {key: dict(status="PASSED") for key in stop.STAGES}
    stages["publication"].update(release_id="release", periods=periods,
                                 published_online=False, storage="ISOLATED_SQLITE")
    stages["verify"].update(issues=[])
    stages["advice"].update(report_id="advice")
    stages["finish"].update(read_back=True, commander="SUCCEEDED")
    response = dict(fixture_only=True)
    if state.get("quote_policy"):
        response.update(session_hash=digest(MAIN), review_index=3, usage=_value(USAGE[2]))
    save(trial / "model-response.json", response)
    delivery = dict(read(trial / "delivery.json"), passed=True, blockers=[], steps=stages,
                    receipt_hashes=stop._receipt_hashes(batch), store_hashes=store.hashes)
    delivery.pop("binding_hash")
    delivery["binding_hash"] = digest([state, delivery])
    save(trial / "delivery.json", delivery, replace=True)
    report = dict(read(trial / "validation.json"), passed=True, blockers=[], model_hash=digest(response),
                  finished_at=(AT + timedelta(seconds=4)).isoformat(), stages=dict.fromkeys(stop.STAGES, "PASSED"),
                  verification_hash=digest(dict(delivery, read_back=True)))
    save(trial / "validation.json", report, replace=True)
    return trial


@pytest.fixture
def desktop(monkeypatch):
    monkeypatch.setenv("FUND_DAILY_PROGRESS_GATE", "enforce")
    monkeypatch.setattr(prediction_trial_v2, "storage_check", lambda *_: None)
    # 只建本次用量与调度索引。工作区路径与实际演练同样短，避免长路径归档回退至工程目录。
    parent = stop.PROJECT / ".test-tmp"
    parent.mkdir(exist_ok=True)
    with TemporaryDirectory(dir=parent, prefix="d24") as temporary:
        work = Path(temporary)
        (work / ".trial-root").write_text("008888 isolated", "utf8")
        home = work / "home"
        monkeypatch.setenv("CODEX_HOME", str(home))
        (home / "sqlite").mkdir(parents=True)
        (home / "sessions").mkdir()
        trace = home / "sessions" / f"rollout-{MAIN}.jsonl"
        with closing(sqlite3.connect(home / "sqlite/codex.db")) as db, db:
            db.execute("CREATE TABLE automation_runs(automation_id,thread_id,created_at,source_cwd,status)")
            db.execute("INSERT INTO automation_runs VALUES('008888',?,?,?,'IN_PROGRESS')",
                       (MAIN, int(AT.timestamp() * 1000), str(work)))
        with closing(sqlite3.connect(home / "state_5.sqlite")) as db, db:
            db.execute("CREATE TABLE threads(id,rollout_path,created_at,updated_at)")
            db.execute("CREATE TABLE thread_spawn_edges(parent_thread_id,child_thread_id)")
            db.execute("INSERT INTO threads VALUES(?,?,?,?)",
                       (MAIN, str(trace), int(AT.timestamp()), int(AT.timestamp())))

        def register(state, count=5):
            local = work / "03-python/.local-runs"
            original = local / "daily-recovery/funds" / CODE
            run = local / single_run_name(AT, CODE)
            save(run / "run.json", state, share_materials=False)
            ticket = stop.armed_ticket(run, state, MAIN, AT, fund_code=CODE)
            ticket["stop_protocol"] = stop.receipts.PROTOCOL
            guard.configure(ticket)
            stop._save_ticket(original / "armed.json", ticket)
            records, total = [], 0
            trace.write_bytes(_header(MAIN))
            with trace.open("ab") as stream:
                for index, row in enumerate(USAGE[:count]):
                    instant = AT + timedelta(seconds=index * 2)
                    stream.writelines(_records(index, instant))
                    usage = _value(row)
                    total += usage["total_tokens"]
                    records.append(dict(usage=usage, cumulative=total, at=instant.isoformat()))
            (work / "usage.json").write_text(json.dumps(dict(thread_id=MAIN, records=records)), "utf8")
            assert guard.checkpoint(original, ticket, AT, "arm", create=True)["meter"] == "OBSERVED"
            return dict(work=work, thread_id=MAIN, turn_id="turn-only", at=AT + timedelta(seconds=12),
                        confirmed=total, records=records)

        yield register


@pytest.mark.parametrize("trial", [24], indirect=True)
def test_desktop_five_native_events_accept_only_existing_finish(closed, desktop, monkeypatch):
    before = stop.receipts._inputs(closed / "batch", CODE)
    args = desktop(read(closed / "prepared.json")["state"])
    monkeypatch.setattr(Commander, "change", lambda *_: pytest.fail("must not reissue FINISH"))
    result = stop.verify_desktop_stop(closed, **args)
    assert result["stop"] == "ACCEPTED" and result["receipt_phase"] == "FINISH" and result["read_back"]
    assert result["events"] == 5 and result["token_total"] == 140057 and result["meter"] == "OBSERVED"
    assert result["report"] == "SAVED" and not result["continuation_sent"] and not result["actual_desktop_hook"]
    assert result["simulation"] and not result["formal"] and not result["published"]
    assert stop.receipts._inputs(closed / "batch", CODE) == before
    with pytest.raises(ValueError, match="STOP_USAGE"):
        stop.verify_desktop_stop(closed, **dict(args, confirmed=140056))


@pytest.mark.parametrize("trial", [24], indirect=True)
def test_desktop_early_failure_keeps_three_events_without_finish(trial, desktop):
    args = desktop(read(trial / "prepared.json")["state"], count=3)
    root = scope.folder(str(AT.date()), "not-prepared")
    failure = dict(stage="joint", reason="DAILY_BUSINESS_UNVERIFIED_CLOSE_MARKET")
    result = stop.verify_desktop_stop(root, **args, failure=failure)
    assert result["events"] == 3 and result["token_total"] == 75297 and result["failure"] == failure
    assert result["receipt_phase"] is None and result["finish"] == "NOT_REACHED" and not result["accepted"]
    assert result["report"] == "SAVED" and not result["continuation_sent"] and not root.exists()


def test_closed_batch_only_replays_its_original_finish(closed, monkeypatch):
    monkeypatch.setattr(Commander, "change", lambda *_: pytest.fail("must not reissue FINISH"))
    result = stop.verify_stop(closed)
    assert result["verify_stop"] == "BLOCKED_INCOMPLETE"
    assert result["finish"] == "FINISH" and result["stop"] == "ACCEPTED" and result["accepted"]
    assert result["simulation"] and result["source_expired"] and result["read_back"]
    assert not (result["formal"] or result["published"] or result["execution_approved"])


def test_late_original_callback_is_not_retimed(closed):
    report = read(closed / "validation.json")
    report["finished_at"] = (AT + stop.receipts.TTL + timedelta(seconds=1)).isoformat()
    save(closed / "validation.json", report, replace=True)
    with pytest.raises(ValueError, match="STOP_TIME"):
        stop.verify_stop(closed)


@pytest.mark.parametrize("changed,reason", [("publication", "STOP_PUBLICATION"), ("event", "STOP_CLOSED")])
def test_resealed_foreign_release_or_missing_finish_cannot_pass(closed, changed, reason):
    batch = closed / "batch"
    delivery = read(closed / "delivery.json")
    if changed == "publication":
        delivery["steps"]["publication"]["release_id"] = "different"
    else:
        control = read(batch / "commander.json")
        control["events"].pop()
        save(batch / "commander.json", control, replace=True)
        delivery["receipt_hashes"] = stop._receipt_hashes(batch)
    delivery.pop("binding_hash")
    delivery["binding_hash"] = digest([read(closed / "prepared.json")["state"], delivery])
    save(closed / "delivery.json", delivery, replace=True)
    report = dict(read(closed / "validation.json"), verification_hash=digest(dict(delivery, read_back=True)))
    save(closed / "validation.json", report, replace=True)
    with pytest.raises(ValueError, match=reason):
        stop.verify_stop(closed)


def test_actual_stop_rejects_changed_original_in_mirror(closed, monkeypatch):
    light = stop._light_decision

    def change(gate, ticket, *args):
        path = stop.Path(ticket["run_dir"]) / "worker-evidence/008888/observations/test.json"
        assert path.is_file() and not path.is_relative_to(closed)
        path.write_bytes(b"changed")
        return light(gate, ticket, *args)

    monkeypatch.setattr(stop, "_light_decision", change)
    with pytest.raises(ValueError, match="STOP_CALLBACK"):
        stop.verify_stop(closed)
    assert read(closed / "batch/worker-evidence/008888/observations/test.json") == {"example": True}


def test_original_unchanged_and_expired_replay_does_not_accept(trial):
    def versions():
        return {p: (p.stat().st_mtime_ns, p.read_bytes()) for p in trial.rglob("*") if p.is_file()}

    before = versions()
    result = stop.verify_stop(trial)
    assert versions() == before
    assert result["simulation"] and result["simulated_ticket"] and result["source_expired"]
    assert result["formal"] is result["accepted"] is False
    assert result["finish"] == "FINISH_REJECTED"
    assert result["verify_stop"] == result["stop"] == "BLOCKED_INCOMPLETE"
    assert result["replay_at"] == AT.isoformat() and result["checked_at"] != result["replay_at"]


@pytest.mark.parametrize("file,key,value,error", [
    ("validation.json", "passed", True, "STOP_SCOPE"),
    ("validation.json", "finished_at", (AT + timedelta(hours=2)).isoformat(), "STOP_TIME"),
    ("validation.json", "blockers", [], "STOP_RECEIPTS"),
    ("batch/commander-next.json", "can_finish", True, "STOP_RECEIPTS"),
    ("batch/fund-profiles.json", "changed", True, "STOP_SNAPSHOT"),
])
def test_wrong_or_successful_source_never_reaches_finish(trial, monkeypatch, file, key, value, error):
    monkeypatch.setattr(stop, "_replay", lambda *_: pytest.fail("unexpected replay"))
    save(trial / file, {**read(trial / file), key: value}, replace=True)
    with pytest.raises(ValueError, match=error):
        stop.verify_stop(trial)


def test_reject_foreign_root(tmp_path):
    with pytest.raises(ValueError):
        stop.verify_stop(tmp_path / "2026-12-21/008888-fresh/test-a")


@pytest.mark.parametrize("changed", [False, True])
def test_cli_reports_stop_replay_without_approving_delivery(trial, monkeypatch, capsys, changed):
    from app.commands import fund_008888_sandbox as cli

    report = dict(passed=False, read_back=True, stages={"verify": "BLOCKED"}, blockers=["FRESH_BUSINESS_INCOMPLETE"])
    monkeypatch.setattr(cli, "folder", lambda *_: trial)
    monkeypatch.setattr(cli, "finish", lambda root, create: dict(report))
    if changed:
        save(trial / "validation.json", {**read(trial / "validation.json"), "passed": True}, replace=True)
    assert cli.main(["verify", "--day", "2026-12-22", "--trial", "check"]) == 2
    result = json.loads(capsys.readouterr().out)
    replay = result.pop("stop_simulation")
    assert result == report and replay["formal"] is False and replay["read_back"] is not changed
    if changed:
        assert replay["error"] == "FRESH_STOP_SCOPE"
    else:
        assert replay["stop"] == "BLOCKED_INCOMPLETE" and replay["accepted"] is False


def test_recomputed_can_finish_never_enters_rejection_replay(trial, monkeypatch):
    original = Commander.snapshot
    monkeypatch.setattr(Commander, "snapshot",
                        lambda self, **kwargs: dict(original(self, **kwargs), can_finish=True))
    monkeypatch.setattr(stop, "_replay", lambda *_: pytest.fail("unexpected replay"))
    with pytest.raises(ValueError, match="STOP_SNAPSHOT"):
        stop.verify_stop(trial)


@pytest.mark.parametrize("status,accepted", [("ACCEPTED", True), ("BLOCKED_RECEIPT", False)])
def test_invalid_stop_reason_is_not_a_business_rejection(trial, monkeypatch, status, accepted):
    monkeypatch.setattr(stop, "_light_decision", lambda *_: ({}, dict(status=status, accepted=accepted), {}))
    with pytest.raises(ValueError, match="STOP_CALLBACK"):
        stop.verify_stop(trial)
