"""只读复核已有 008888 隔离批次。仅在临时目录回放 Stop，不创建正式派发或补签原批次。"""

import io
import json
import os
from contextlib import redirect_stdout
from datetime import datetime, timedelta
from hashlib import file_digest
from pathlib import Path
from shutil import copyfile
from tempfile import TemporaryDirectory
from time import monotonic
from types import SimpleNamespace
from unittest.mock import patch

from app.commands.fund_daily_gate import _light_decision, _save_ticket
from app.services import fund_daily_stop_receipt as receipts
from app.services.daily_shared_inputs import isolated_directory
from app.services.direction_1d_protocol import digest
from app.services.fund_008888_sandbox_identity import CODE, folder, require
from app.services.fund_008888_sandbox_release import STAGES, _receipt_hashes
from app.services.fund_008888_sandbox_release_store import Storage
from app.services.fund_008888_sandbox_run import _load, binding, deadline
from app.services.fund_daily_commander import Commander
from app.services.fund_daily_quality_readback import _release_id
from app.services.fund_daily_scope import single_run_name
from app.services.fund_daily_stop_gate import armed_ticket, block
from app.services.fund_exposure_common import PROJECT, now, read, save

_CONTROLS = (
    "run.json", "commander.json", "commander-next.json", "commander-live-check.json",
    "supplement-catalog.json", "supplement-execution.json", "supplement-tasks.json",
    "source-rechecks.json", "fund-profiles.json", "simulation-market-refresh.json",
    "supplement-funds/008888.json", "fund-business/008888/business-status.json",
)
_BUSINESS_BLOCKERS = ("FRESH_ACCOUNT_PENDING:", "DAILY_RELEASE_DIRECTION_UNAVAILABLE:", "FRESH_BUSINESS_INCOMPLETE")


def _completed(command, delivery, report, live, snapshot, previous):
    # 仅使用原批次已实际写出的成功事件，不能用新的计时、状态或本轮回放代替。
    steps = delivery["steps"]
    event = command.control["events"][-1]
    require(not report["blockers"] and report["stages"] == dict.fromkeys(STAGES, "PASSED")
            and {k: v["status"] for k, v in steps.items()} == report["stages"]
            and steps["finish"]["read_back"] is True and steps["finish"]["commander"] == "SUCCEEDED"
            and command.state["status"] == "CLOSED" and command.state["commander_status"]
            == command.control["status"] == snapshot["status"] == live["status"] == "SUCCEEDED"
            and previous == snapshot and event["action"] == "FINISH" and event["at"] == snapshot["checked_at"]
            and live["issues"] == [] and snapshot["funds"][0]["action"] == "COMPLETE"
            and report["model_hash"] == digest(_load(command.directory.parent, "model-response.json")),
            "STOP_CLOSED")
    store = Storage(command.directory, command.state, expected=delivery["store_hashes"])
    require(set(store.hashes) == {"rating", "forecast", "presentation", "advice"}, "STOP_STORE")
    advice = store.load("advice")
    business = command.business(CODE)
    item, = business["advice"]["items"]
    rating, = business["ratings"]["readback"]
    publication = steps["publication"]
    require(publication["published_online"] is False and publication["storage"] == "ISOLATED_SQLITE"
            and _release_id(business["periods"], CODE) == store.load("forecast")["release_id"]
            == publication["release_id"] == live["daily_quality"]["release"]["release_id"]
            == item["company_release_id"] and publication["periods"] == business["periods"]
            and advice["execution"] == business["advice"]["f03_execution"]
            and advice["report"]["reportId"] == item["report_id"] == steps["advice"]["report_id"]
            and advice["report"]["ratingSnapshot"] == store.load("rating")["rating"] == rating
            and advice["report"]["periodAssessments"] == store.load("presentation")["review"]["periods"],
            "STOP_PUBLICATION")


def _source(root, checked):
    batch = root / "batch"
    report = _load(root, "validation.json")
    delivery = _load(root, "delivery.json")
    passed = report["passed"]
    require(type(passed) is bool and passed is delivery["passed"], "STOP_SCOPE")
    start, prepared, state = binding(root, closed=passed)
    require(all(record["formal"] is False and record["published"] is False
                and record["execution_approved"] is False for record in (report, delivery))
            and report["orders"] == 0 and report["read_back"] is True and prepared["state"]["status"] != "CLOSED"
            and state["sandbox_only"] is True and state["formal"] is False and state["published"] is False
            and report["fund_code"] == CODE
            and all(report[k] == start[k] for k in ("day", "trial", "job_id", "started_at")), "STOP_SCOPE")
    require(report["prepared_hash"] == digest(prepared)
            and report["verification_hash"] == digest(dict(delivery, read_back=True))
            and report["blockers"] == delivery["blockers"]
            and delivery["receipt_hashes"] == _receipt_hashes(batch), "STOP_RECEIPTS")
    if not passed:
        require(any(reason.startswith(_BUSINESS_BLOCKERS) for reason in report["blockers"])
                and delivery["steps"]["finish"]["status"] == "NOT_REACHED"
                and delivery["steps"]["verify"]["status"] == "BLOCKED", "STOP_RECEIPTS")
    proof = delivery.pop("binding_hash")
    require(proof == digest([prepared["state"], delivery]), "STOP_DELIVERY")
    live = _load(batch, "commander-live-check.json")
    previous = _load(batch, "commander-next.json")
    verified = datetime.fromisoformat(live["checked_at"])
    at = datetime.fromisoformat(previous["checked_at"]) if passed else verified
    finished = datetime.fromisoformat(report["finished_at"])
    require(datetime.fromisoformat(state["checked_at"]) <= verified <= at <= finished <= checked
            and finished < deadline(start) and (not passed or finished - verified <= receipts.TTL), "STOP_TIME")
    command = Commander(batch, state, at)
    snapshot = command.snapshot(check_originals=True)
    control = command.control
    require(live["formal"] is False and live["sandbox_008888"] == "FRESH_V1"
            and live["holdings_results_verified"] is passed and live["issues"] == delivery["steps"]["verify"]["issues"]
            and live["original_storage"] == snapshot["original_storage"]
            and live["commander_identity"] == previous["identity"] == snapshot["identity"]
            and live["commander_fingerprint"] == previous["verification_fingerprint"]
            == snapshot["verification_fingerprint"] and live["daily_quality"] == snapshot["daily_quality"]
            and snapshot["can_finish"] is passed and previous["can_finish"] is passed
            and snapshot["live_verified"] is passed and snapshot["original_storage"]["status"] == "PASSED"
            and snapshot["funds"][0]["receipt_bound"]
            and control["acceptances"][CODE]["fingerprint"] == command.fingerprint(CODE)
            and not any(control.get(k) for k in ("assignments", "work_orders", "pending_receipts")), "STOP_SNAPSHOT")
    if passed:
        _completed(command, delivery, report, live, snapshot, previous)
    else:
        expected = list(dict.fromkeys([*live["issues"], "FRESH_FINISH_" + snapshot["status"]]))
        require(expected == report["blockers"] and control["status"] == "OPEN" and live["status"] == "INCOMPLETE"
                and control["events"][-1]["action"] == "ACCEPT", "STOP_SNAPSHOT")
    return start, command, snapshot, finished if passed else at


class _RejectOnly(Commander):
    """只将拒绝事件写入临时控制表。用原 batch 复核证据，避免按临时目录名查找正式派发票。"""

    def __init__(self, gate, ticket, source, snapshot):
        self.gate, self.ticket, self.source, self.expected = gate, ticket, source, snapshot
        directory = Path(ticket["run_dir"])
        super().__init__(directory, read(directory / "run.json"), source.at, audit=source.audit)

    def _check_budget(self):
        receipts._bound(self.gate, self.ticket, self.state, self.at)

    def snapshot(self, *, check_originals=False, original_storage=None):
        current = self.source.snapshot(check_originals=True)
        require(check_originals and original_storage is None and current == self.expected
                and current["can_finish"] is False and self.state == self.source.state
                and self.control == self.source.control and self.fingerprint(CODE) == self.source.fingerprint(CODE),
                "STOP_MIRROR")
        return current


def _mirror_originals(source, run):
    # 原件只在临时目录短暂映射，逐文件比对内容。共用原件保持原路径，绝不改写或建立硬链接。
    versions = receipts._originals(source)
    for shared, name, stamp in versions:
        if shared or stamp is None:
            continue
        origin, target = source / name, run / name
        require(origin.resolve() == origin and origin.is_relative_to(source)
                and target.resolve() == target and target.is_relative_to(run), "STOP_ORIGINAL_PATH")
        if origin.is_dir():
            target.mkdir(parents=True, exist_ok=True)
            continue
        require(origin.is_file() and not target.exists(), "STOP_ORIGINAL_PATH")
        target.parent.mkdir(parents=True, exist_ok=True)
        copyfile(origin, target)
        with origin.open("rb") as first, target.open("rb") as second:
            require(file_digest(first, "sha256").digest() == file_digest(second, "sha256").digest(),
                    "STOP_ORIGINAL_COPY")
    expected = {(shared, name, stamp is not None) for shared, name, stamp in versions}
    require(expected == {(s, n, v is not None) for s, n, v in receipts._originals(run)}, "STOP_ORIGINAL_SET")
    return versions


def _copy_controls(base, at, source):
    run = base / single_run_name(at, CODE)
    require(base.resolve() == base and base.drive.upper() == "D:"
            and len(str(run / "versions" / ("0" * 64 + ".json"))) <= 210, "STOP_TEMP")
    for name in _CONTROLS if source else ():
        # 解开历史清单的版本指针，核对完整内容。
        value = _load(source.directory, name)
        save(run / name, value, share_materials=False)
        require(read(run / name) == value, "STOP_COPY")
    return run


def _replay(base, start, source, snapshot, callback_at):
    at = source.at
    gate = base / "g" / "funds" / CODE
    run = _copy_controls(base, at, source)
    started = datetime.fromisoformat(start["started_at"])
    ticket = armed_ticket(run, source.state, "isolated-stop-" + CODE, started, fund_code=CODE)
    ticket["stop_protocol"] = receipts.PROTOCOL
    _save_ticket(gate / "armed.json", ticket)
    payload = dict(hook_event_name="Stop", session_id=ticket["thread_id"])
    receipts.prepare(gate, ticket, snapshot, "VERIFY", at)
    _, early = receipts.evaluate_ready(gate, payload, ticket, at, {})
    require(early["accepted"] is False and early["status"] == "BLOCKED_INCOMPLETE"
            and early["receipt_phase"] == "VERIFY", "STOP_EARLY")
    passed = snapshot["can_finish"]
    if passed:
        # 不再次 finish。只接受原批次已经封存的 FINISH 和同版原件。
        originals = _mirror_originals(source.directory, run)
        require(read(run / "commander.json") == source.control and read(run / "commander-next.json") == snapshot
                and read(run / "run.json") == source.state, "STOP_FINISH")
        event = source.control["events"][-1]
    else:
        rejected = _RejectOnly(gate, ticket, source, snapshot).change("finish")
        control = read(run / "commander.json")
        event = control["events"][-1]
        require(rejected == snapshot == read(run / "commander-next.json") and rejected["can_finish"] is False
                and read(run / "run.json") == source.state and event["action"] == "FINISH_REJECTED"
                and event["at"] == at.isoformat()
                and control == dict(source.control, events=[*source.control["events"], event]), "STOP_FINISH")
    receipts.prepare(gate, ticket, snapshot, "FINISH", at)
    # 观察模式保留真实 Stop 判断，不等待或发起任何续办。
    decision, record, saved = _light_decision(gate, ticket, payload, callback_at, {}, "observe", block)
    require(record["status"] == ("ACCEPTED" if passed else "BLOCKED_INCOMPLETE") and record["accepted"] is passed
            and record["receipt_phase"] == "FINISH"
            and (decision == {} if passed else decision.get("decision") == "block")
            and saved["can_finish"] is passed
            and saved["verification_fingerprint"] == snapshot["verification_fingerprint"], "STOP_CALLBACK")
    if passed:
        receipts._check_originals(source.directory, originals)
        require(receipts._originals(source.directory) == originals, "STOP_ORIGINAL_CHANGED")
    return dict(finish=event["action"], stop=record["status"], accepted=record["accepted"],
                verify_stop=early["status"], replay_at=callback_at.isoformat(), simulated_ticket=True, mode="observe")


def verify_stop(root):
    """回放本批实际结果。accepted 仅代表隔离回调，不代表定时任务或线上发布通过。"""
    root = Path(root).absolute()
    require(root == folder(root.parent.parent.name, root.name), "STOP_ROOT")
    batch = root / "batch"
    require(all((batch / part).resolve() == batch / part for part in ("objects", "versions", *_CONTROLS)),
            "STOP_LINK")
    checked = now()
    scratch = PROJECT / ".pytest_cache"
    require(scratch.drive.upper() == "D:" and scratch.resolve() == scratch, "STOP_TEMP")
    with isolated_directory(batch / "objects"):
        version = receipts._inputs(batch, CODE)
        start, source, snapshot, callback_at = _source(root, checked)
        scratch.mkdir(exist_ok=True)
        with TemporaryDirectory(dir=scratch, prefix="r05-") as temporary:
            result = _replay(Path(temporary), start, source, snapshot, callback_at)
        require(receipts._inputs(batch, CODE) == version, "STOP_CHANGED")
    return dict(**result, formal=False, simulation=True, published=False, read_back=True, execution_approved=False,
                checked_at=checked.isoformat(), source_expired=checked >= deadline(start))


def _desktop_hook(base, original, ticket, turn_id, at, native, source, snapshot):
    """只替换临时目录绑定。保留原开票时间、预算停止和完成事件。计量器遇到目录变更会重读原日志。"""
    from app.commands import fund_daily_gate as gate
    from app.commands.fund_daily_prediction import run_lock
    from app.services import fund_daily_execution as execution
    from app.services import fund_daily_guard as guard

    directory = base / "g" / "funds" / CODE
    path = directory / "armed.json"
    run = _copy_controls(base, at, source)
    scratch = dict(ticket, run_dir=str(run))
    _save_ticket(path, scratch)
    previous = guard._read(guard._path(original, ticket), ticket)
    save(guard._path(directory, scratch), dict(previous, key=guard._key(scratch)), share_materials=False)
    accepted = bool(snapshot and snapshot["can_finish"])
    phase = "STOP"
    if source:
        require(source.at <= at and source.binding == ticket["identity"], "STOP_BATCH")
        phase = "FINISH" if accepted else "VERIFY"
        if accepted:
            require(not previous["summary"]["stop_new_work"], "STOP_ALREADY_PAUSED")
            originals = _mirror_originals(source.directory, run)
        receipts.prepare(directory, scratch, snapshot, phase, source.at)
    elif ticket.get("identity"):
        state = read(Path(ticket["run_dir"]) / "run.json")
        receipts._bound(directory, scratch, state, at)
        save(run / "run.json", state, share_materials=False)
    # 提前终止不跑 BOUND/VERIFY 历史库补查，仅保存本轮已有状态。
    require(execution.save_report(directory, scratch, source.at if source else at,
                                  phase="FINISH" if accepted else "STOP", snapshot=snapshot), "STOP_REPORT")
    args = SimpleNamespace(fund_code=CODE, thread_id=ticket["thread_id"])
    payload = dict(hook_event_name="Stop", session_id=args.thread_id, turn_id=turn_id)
    output = io.StringIO()
    # 与正式入口一样计入检查耗时。回调答复只读回，不交给宿主触发续办。
    started = monotonic()
    with (run_lock(directory / "arm.lock"), redirect_stdout(output),
          patch.object(gate, "now", lambda: at + timedelta(seconds=monotonic() - started))):
        require(read(path) == scratch, "STOP_TICKET_CHANGED")
        gate._hook(args, directory, path, scratch, payload, at, True, True, "enforce")
    decision = json.loads(output.getvalue())
    status = read(directory / "last-stop-check.json")
    stats = read(directory / "last-hook-response.json")
    final = read(path)
    report = read(execution.report_path(directory, final))
    info = status.get("guard") or {}
    require(status["thread_id"] == args.thread_id and status["turn_id"] == turn_id
            and stats["status"] == status["status"] and stats["report"] == "SAVED"
            and report["phase"] == "STOP" and report["stop_invocation_id"] == status["invocation_id"]
            == stats["invocation_id"] and report["guard"] == info and info.get("meter") == "OBSERVED"
            and info["total_tokens"] == native["total_tokens"] and info["events"] == native["events"],
            "STOP_NATIVE_READBACK")
    require(status["accepted"] is accepted and (report["stop_status"] == "ACCEPTED") is accepted,
            "STOP_DECISION")
    if accepted:
        receipts._check_originals(source.directory, originals)
        require(status["status"] == "ACCEPTED" and status["receipt_phase"] == phase and decision == {}
                and final["enabled"] is False and final["accepted_at"] == status["checked_at"], "STOP_FINISH")
    else:
        require(not final.get("accepted_at") and status.get("receipt_phase") != "FINISH", "STOP_EARLY")
    return dict(stop=status["status"], accepted=accepted, receipt_phase=status.get("receipt_phase"),
                finish="FINISH" if accepted else "NOT_REACHED", meter=info["meter"], events=info["events"],
                token_total=info["total_tokens"], stop_new_work=info["stop_new_work"], new_work_status=info["status"],
                reserve_tokens=info.get("reserve_tokens"), elapsed_ms=stats["elapsed_ms"], report=stats["report"],
                continuation_requested=decision.get("decision") == "block", read_back=True, mode="enforce")


def verify_desktop_stop(root, work, *, thread_id, turn_id, at, records, confirmed, failure=None):
    """同一临时会话调用正式 Stop 逻辑。提前失败也核对实耗，不补造 FINISH 或派发。"""
    from app.services import fund_daily_guard as guard
    from app.services.fund_008888_auto_index import QUOTE_POLICY
    from app.services.fund_daily_token_meter import measure
    from app.services.fund_daily_usage import KEYS

    day = str(at.date())
    scratch = PROJECT / ".test-tmp"
    home = work / "home"
    local = work / "03-python/.local-runs"
    original = local / "daily-recovery/funds" / CODE
    path = original / "armed.json"
    batch = root / "batch"
    require(root == folder(day, root.name) and work.parent == scratch and work.name.startswith("d" + day[-2:])
            and scratch.drive.upper() == "D:" and thread_id and turn_id and at <= now()
            and all(p.resolve() == p for p in (work, home, path, work / ".trial-root", work / "usage.json",
                                                batch / "objects", batch / "versions", *(batch / n for n in _CONTROLS)))
            and (work / ".trial-root").read_text("utf8") == "008888 isolated", "STOP_DESKTOP")
    usage = json.loads((work / "usage.json").read_text("utf8"))
    require(usage["thread_id"] == thread_id and usage["records"] == records and records
            and records[-1]["cumulative"] == confirmed > 0, "STOP_USAGE")
    stamp = dict(formal=False, simulation=True, published=False, execution_approved=False,
                 actual_desktop_hook=False, simulated_ticket=True, continuation_sent=False,
                 failure=failure, replay_at=at.isoformat(), checked_at=now().isoformat())
    if not path.exists():
        require(failure, "STOP_NO_TICKET")
        return dict(**stamp, stop="NOT_ARMED", accepted=False, read_back=False, finish="NOT_REACHED",
                    meter="SESSION_ONLY", token_total=confirmed, events=len(records))
    ticket = read(path)
    run = local / single_run_name(at, CODE)
    require(ticket["day"] == day and ticket["fund_code"] == CODE and ticket["thread_id"] == thread_id
            and ticket["enabled"] is True and ticket["stop_protocol"] == receipts.PROTOCOL
            and guard.mode(ticket) == "enforce" and ticket["token_reserve"] == guard.WAIT_POLICY
            and ticket["run_dir"] == str(run) and (run / "run.json").resolve() == run / "run.json"
            and not ticket.get("independent_rerun"), "STOP_TICKET")
    native = measure(ticket, at, home=home)
    require(native["status"] == "OBSERVED" and native["children"] == 0 and native["events"] == len(records)
            and native["total_tokens"] == confirmed
            and all(native[key] == sum(r["usage"][key] for r in records) for key in KEYS), "STOP_METER")
    source = snapshot = None
    with (isolated_directory(batch / "objects"),
          patch.dict(os.environ, CODEX_HOME=str(home), CODEX_THREAD_ID=thread_id),
          TemporaryDirectory(dir=scratch, prefix="sh-") as tmp):
        if failure and (root / "validation.json").is_file():
            failed = _load(root, "validation.json")
            require(failed["passed"] is False and failed["formal"] is False, "STOP_FAILURE")
            rejected = any(reason.startswith(_BUSINESS_BLOCKERS) for reason in failed["blockers"])
        else:
            rejected = False
        if not failure or rejected:
            version = receipts._inputs(batch, CODE)
            _, source, snapshot, finished = _source(root, now())
            require(snapshot["can_finish"] is (not failure) and finished <= at
                    and source.state.get("quote_policy") == QUOTE_POLICY, "STOP_SCOPE")
        elif (root / "prepared.json").is_file() and ticket.get("identity"):
            _, _, state = binding(root)
            require(state == read(run / "run.json") and state.get("quote_policy") == QUOTE_POLICY, "STOP_SCOPE")
        if not failure:
            require(len(records) == 5 and confirmed < guard.LIMIT, "STOP_BUDGET")
            response = _load(root, "model-response.json")
            require(response["session_hash"] == digest(thread_id) and response["review_index"] == 3
                    and all(response["usage"][k] == records[2]["usage"][k] for k in KEYS), "STOP_REVIEW_SESSION")
        result = _desktop_hook(Path(tmp), original, ticket, turn_id, at, native, source, snapshot)
        if source:
            require(receipts._inputs(batch, CODE) == version, "STOP_CHANGED")
        require(read(path) == ticket, "STOP_TICKET_CHANGED")
    return dict(**stamp, **result)
