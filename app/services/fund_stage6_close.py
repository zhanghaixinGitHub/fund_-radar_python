"""T18 隔离收尾。用演练时钟、票据和本地派发样本，核验真实读回、结束决定及同轮审计逻辑。"""

import json
import sqlite3
from contextlib import closing
from copy import deepcopy
from datetime import datetime, timedelta
from pathlib import Path

from app.commands.fund_daily_commander import verify_readback
from app.commands.fund_daily_gate import _light_decision, _save_ticket
from app.services import fund_daily_execution as execution
from app.services import fund_daily_stop_receipt as receipts
from app.services import fund_f04_release as release
from app.services.direction_1d_protocol import digest
from app.services.fund_daily_budget import assert_runtime
from app.services.fund_daily_commander import Commander, business_result, identity
from app.services.fund_daily_execution_view import markdown
from app.services.fund_daily_originals import audit_supplement_originals
from app.services.fund_daily_quality import quality_code
from app.services.fund_daily_quality_readback import _release_id, quality_passed
from app.services.fund_daily_run_audit import CODES, TARGET, plan
from app.services.fund_daily_scope import select_single_holding, single_run_name
from app.services.fund_daily_stop_gate import armed_ticket, block
from app.services.fund_evidence_index import Scope
from app.services.fund_exposure_common import PROJECT, read, save
from app.services.fund_f04_execution import audit_day
from app.services.prediction_daily_guidance import scheduled_information_cutoff

SCENARIOS = {"normal", "missing_dispatch", "delay", "model", "config", "aborted", "callback_missing",
             "callback_timeout", "expired", "no_progress", "wrong_invocation", "duplicate", "stale", "changed"}


def _put(path, value):
    save(path, value, replace=True, share_materials=False)


def _sandbox(directory, due, code):
    base = Path(directory).absolute()
    gate = base / "g" / "funds" / code
    run = base / single_run_name(due, code)
    # 长路径会把版本副本引到项目共享目录。演练必须能把所有版本留在指定的空目录。
    roots = (run, gate, gate / "reports" / str(due.date()))
    if (base != base.resolve() or base.drive.upper() != "D:" or base.is_relative_to(PROJECT / ".local-runs")
            or any(len(str(root / "versions" / ("0" * 64 + ".json"))) > 210 for root in roots)
            or (base.exists() and any(base.iterdir()))):
        raise ValueError("ISOLATED_DIRECTORY_REQUIRED")
    base.mkdir(exist_ok=True, parents=True)
    return gate, run, base / "s"


def _scheduler(home, code, due, thread, scenario):
    """仅创建两张演练用索引和一条无会话正文的轨迹。绝不修改本机应用。"""
    dispatch = due + timedelta(minutes=16 if scenario == "delay" else 0)
    (home / "sqlite").mkdir(parents=True)
    with closing(sqlite3.connect(home / "sqlite" / "codex.db")) as db:
        db.execute("CREATE TABLE automations(id,status,model,reasoning_effort,rrule)")
        db.execute("CREATE TABLE automation_runs(automation_id,thread_id,created_at,status)")
        for item in sorted(CODES):
            planned = plan(due.date(), item)
            rule = f"FREQ=DAILY;BYHOUR={planned.hour};BYMINUTE={planned.minute}"
            model = "fixture-other" if item == code and scenario == "config" else TARGET[0]
            db.execute("INSERT INTO automations VALUES(?,?,?,?,?)", (item, "ACTIVE", model, TARGET[1], rule))
        if scenario != "missing_dispatch":
            for name in ([thread, "other-thread"] if scenario == "duplicate" else [thread]):
                db.execute("INSERT INTO automation_runs VALUES(?,?,?,?)",
                           (code, name, int(dispatch.timestamp() * 1000), "COMPLETED"))
        db.commit()
    if scenario == "missing_dispatch":
        return dispatch
    trace = home / "sessions" / f"rollout-{thread}.jsonl"
    trace.parent.mkdir()
    with closing(sqlite3.connect(home / "state_5.sqlite")) as db:
        db.execute("CREATE TABLE threads(id,rollout_path)")
        db.execute("INSERT INTO threads VALUES (?,?)", (thread, str(trace)))
        db.commit()
    started = dispatch + timedelta(seconds=1)
    lines = [(dispatch, "session_meta", dict(id=thread)),
             (started, "event_msg", dict(type="task_started", turn_id="first")),
             (started, "turn_context", dict(turn_id="first", model=TARGET[0], effort=TARGET[1]))]
    # 预制报告生成后再切换模型或中断，确认最终审计不会沿用起步时的记录。
    if scenario == "model":
        lines.append((due + timedelta(minutes=43, seconds=20), "turn_context",
                      dict(turn_id="first", model="fixture-other", effort=TARGET[1])))
    event = "turn_aborted" if scenario == "aborted" else "task_complete"
    lines.append((due + timedelta(minutes=44, seconds=2), "event_msg", dict(type=event, turn_id="first")))
    trace.write_text("".join(json.dumps(dict(timestamp=t.isoformat(), type=kind, payload=body)) + "\n"
                             for t, kind, body in lines), encoding="utf-8")
    return dispatch


class _IsolatedCommander(Commander):
    def _check_budget(self):
        # 与正式入口分别定位计时票据，不替换模块全局路径或系统时钟。
        gate = self.directory.parent / "g" / "funds" / self.state["scope"][0]
        ticket = read(gate / "armed.json")
        receipts._bound(gate, ticket, self.state, self.at)
        assert_runtime(ticket, self.at)


def _check_handoff(sample, scope, owner, due, release_id, release_hash, at):
    state, business, quality = (sample[k] for k in ("state", "business", "quality"))
    code = scope.fund_code
    summary = sample["summary"]
    if not (summary["fixture_only"] is True and summary["passed"] is True and summary["production_accepted"] == 0
            and summary["evidence_eligible"] is False and summary["binding"] == digest(scope.keys())
            and summary["release_id"] == release_id == _release_id(business["periods"], code)
            and release_hash == summary["release_hash"] == digest(dict(report=sample["report"],
                                                                        forecast=sample["forecast"], quality=quality))
            and quality_code(state) == code and state["owner_user_id"] == owner and state["scope"] == [code]
            and state["supplement_run_id"] == scope.batch_id and business["identity"] == identity(state)
            and scheduled_information_cutoff(state["window"], code) == due
            and due < datetime.fromisoformat(state["checked_at"]) <= at and quality_passed(state, quality)):
        raise ValueError("RELEASE_MISMATCH")
    release._compare(state, business, sample["report"], sample["forecast"], quality, checked_at=at)
    release.check_pages(sample["report"], sample["pages"], cutoff=due, checked_at=at)


def _verify_and_finish(gate, ticket, state, sample, due, payload):
    code = ticket["fund_code"]
    run = Path(ticket["run_dir"])
    if sample:
        _put(run / "fund-business" / code / "business-status.json", sample["business"])
    audit = {"status": "SUCCEEDED", "funds": {code: {"counts": {"CONTINUE": 1}, "remaining": []}}}
    verify_at = due + timedelta(minutes=42)
    commander = _IsolatedCommander(run, state, verify_at, audit=audit)
    commander.change("accept", code=code)
    results = {code: business_result(commander.business(code), state, code)} if sample else {}
    live = dict(checked_at=verify_at.isoformat(), issues=[] if sample else ["SCOPE_RECEIPT_MISMATCH"],
                daily_quality=sample["quality"] if sample else {}, status="SUCCEEDED" if sample else "INCOMPLETE")
    originals = audit_supplement_originals(run)
    verify_readback(commander, live, [code], results, bool(sample), originals)
    _put(run / "commander-live-check.json", live)
    snapshot = commander.snapshot(original_storage=originals)
    receipts.prepare(gate, ticket, snapshot, "VERIFY", verify_at)
    _, early = receipts.evaluate_ready(gate, payload, ticket, verify_at, {})
    if early.get("accepted"):
        raise ValueError("PREMATURE_STOP")
    commander.at = due + timedelta(minutes=43)
    snapshot = commander.change("finish")
    receipts.prepare(gate, ticket, snapshot, "FINISH", commander.at)
    report = execution.build_report(gate, ticket, commander.at, phase="FINISH", snapshot=snapshot,
                                    audit_home=run.parent / "s")
    path = execution.report_path(gate, ticket)
    _put(path, report)
    path.with_suffix(".md").write_text(markdown(report), encoding="utf8")
    live = read(run / "commander-live-check.json")
    latest = read(run / "commander-next.json")
    event = read(run / "commander.json")["events"][-1]
    verified = (live["holdings_results_verified"] is True and live["commander_identity"] == ticket["identity"]
                and latest["live_verified"] is True
                and latest["verification_fingerprint"] == live["commander_fingerprint"])
    finished = (verified and event["action"] == "FINISH" and latest["can_finish"] is True
                and read(run / "run.json")["status"] == "CLOSED")
    return early["status"], verified, finished


def _callback(gate, ticket, payload, at, scenario):
    """运行实际轻量决策，外层调用、回包及封装时间为演练样本。"""
    run = Path(ticket["run_dir"])
    if scenario == "changed":
        _put(run / "commander-live-check.json", {**read(run / "commander-live-check.json"), "changed": True})
    thread = ticket["thread_id"]
    invocation = digest([thread, ticket["day"], "callback"])[:32]
    stamp = at.isoformat()
    _put(gate / "last-hook-invocation.json", dict(invocation_id=invocation, received_at=stamp, event_name="Stop",
         session_id=thread, turn_id=payload["turn_id"], expected_thread_id=thread, ticket_thread_id=thread,
         ticket_enabled=ticket["enabled"], applicable=True))
    _, record, _ = _light_decision(gate, ticket, payload, at, {}, "enforce", block)
    if scenario == "no_progress" and not record.get("accepted"):
        _, record, _ = _light_decision(gate, ticket, payload, at, record, "enforce", block)
    record.update(invocation_id=invocation, checked_at=stamp, turn_id=payload["turn_id"], thread_id=thread)
    _put(gate / "last-stop-check.json", record)
    if record.get("accepted"):
        _save_ticket(gate / "armed.json", dict(ticket, enabled=False, accepted_at=stamp))
    elif record["status"].startswith("PAUSED_"):
        _save_ticket(gate / "armed.json", dict(ticket, enabled=False, pause_status=record["status"], paused_at=stamp))
    report = execution.finalize_report(gate, read(gate / "armed.json"), at, record)
    _put(gate / "last-hook-response.json", dict(invocation_id=invocation, elapsed_ms=10, report=report,
                                                 status=record["status"]))
    if scenario != "callback_missing":
        wrapper = dict(stage="RESPONSE_VALIDATED",
                       invocation_id="other" if scenario == "wrong_invocation" else invocation,
                       fund_code=ticket["fund_code"], elapsed_ms=60000 if scenario == "callback_timeout" else 1000,
                       completed_at=(at + timedelta(seconds=1)).isoformat())
        (gate / "last-hook-wrapper.json").write_text(json.dumps(wrapper), encoding="utf8")
    return record["status"]


def run(code, *, owner_hash, batch_id, cutoff, release_id, release_hash, verified, directory, owner_id="owner",
        handoff=None, scenario="normal"):
    """只接受上游演练样本。无回执、拒绝或错绑时实际走未通过收尾，汇总永远不作正式证据。"""
    due = datetime.fromisoformat(cutoff)
    if (code not in CODES or scenario not in SCENARIOS or type(verified) is not bool
            or owner_id != "owner" or digest(owner_id) != owner_hash or cutoff != plan(due.date(), code).isoformat()):
        raise ValueError("ISOLATED_INPUT")
    scope = Scope(owner_hash, code, batch_id, cutoff)
    gate, run_dir, home = _sandbox(directory, due, code)
    thread = "isolated-" + code
    dispatch = _scheduler(home, code, due, thread, scenario)
    at = due + timedelta(minutes=44)
    blockers = []
    sample, releases, early, callback = None, {}, None, None
    read_back = finished = False
    if scenario != "missing_dispatch":
        if verified and handoff and scenario != "no_progress":
            try:
                _check_handoff(handoff, scope, owner_id, due, release_id, release_hash, due + timedelta(minutes=42))
                sample = deepcopy(handoff)
            except (KeyError, TypeError, AttributeError, IndexError, ValueError):
                blockers.append("RELEASE_MISMATCH")
        if sample:
            state = sample["state"]
            releases[code] = dict(binding_hash=digest(identity(state)), release_id=release_id,
                                  adopted_at=sample["forecast"]["review"]["adoptedAt"])
        else:
            blockers.append("RELEASE_UNVERIFIED")
            opened = due.replace(hour=0, minute=0)
            end = opened + timedelta(days=1)
            window = dict(base_nav_date=str(opened.date()), target_nav_date=str(end.date()),
                          window_open_at=opened.isoformat(), deadline_at=end.isoformat())
            state = dict(scope=[code], scope_hash=digest([code]), owner_user_id=owner_id, supplement_run_id=batch_id,
                         scope_selection=select_single_holding(code, [code]), window=window,
                         checked_at=(due + timedelta(minutes=41)).isoformat())
        state["status"] = "OPEN"
        _put(run_dir / "run.json", state)
        ticket = armed_ticket(run_dir, state, thread, dispatch + timedelta(minutes=1), fund_code=code)
        ticket["stop_protocol"] = receipts.PROTOCOL
        _save_ticket(gate / "armed.json", ticket)
        payload = dict(hook_event_name="Stop", session_id=thread, turn_id="first")
        early, read_back, finished = _verify_and_finish(gate, ticket, state, sample, due, payload)
        if scenario == "expired":
            at = receipts.deadline(ticket)
        elif scenario == "stale":
            at += timedelta(minutes=6)
        callback = _callback(gate, ticket, payload, at, scenario)
    else:
        blockers.append("NO_DISPATCH")
    row = audit_day(due.date(), at=at + timedelta(minutes=1), root=gate.parent.parent, home=home,
                    inspect_models=True, releases=releases)["items"][code]
    blockers.extend(row["issues"])
    confirmed = row["status"] == "CONFIRMED"
    timely = row["started_at"] is not None and "START_DELAY" not in row["issues"]
    configured = (row["config_matches_target"] is True and row["schedule_matches_target"] is True
                  and row["config_now"].get("status") == "ACTIVE")
    eligible = confirmed and timely and configured and finished and sample is not None
    if not eligible and not blockers:
        blockers.append("INCOMPLETE")
    return dict(status="SIMULATED_CONFIRMED" if eligible else "BLOCKED", simulation=True, production_accepted=0,
                real_end_verified=False, evidence_eligible=False, fund_code=code, batch_id=batch_id, cutoff=cutoff,
                binding=digest(scope.keys()), release_hash=release_hash if sample else None,
                verify=read_back, finish=finished, final=eligible,
                timely=timely, configured=configured, event_confirmed=confirmed, model=row["model_check"],
                schedule=row["schedule_status"], audit=row["status"], callback=callback, before_finish=early,
                blockers=sorted(set(blockers)))
