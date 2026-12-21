"""R05。业务锁内生成短期回执。Stop 只核绑定、文件版本与已经读回的业务结果。"""

from datetime import datetime, timedelta
from hashlib import file_digest
from pathlib import Path
from time import monotonic

from app.services.direction_1d_protocol import digest
from app.services.fund_daily_budget import runtime_deadline
from app.services.fund_daily_commander import identity
from app.services.fund_daily_execution import report_path
from app.services.fund_daily_quality import quality_code
from app.services.fund_daily_scope import single_run_name
from app.services.fund_daily_stop_gate import block, evaluate_stop, pause_for_time, single_scope_matches
from app.services.fund_exposure_common import ROOT, read, save
from app.services.material_file_access import physical_path

PROTOCOL = "R05_V1"
TTL = timedelta(minutes=5)
PHASES = {"DISPATCH", "MERGE", "ACCEPT", "RELEASE", "CHECKPOINT", "VERIFY", "FINISH"}


def deadline(ticket):
    end = ((ticket.get("identity") or {}).get("window") or {}).get("deadline_at")
    return min(runtime_deadline(ticket), datetime.fromisoformat(end)) if end else runtime_deadline(ticket)


def binding(ticket):
    return digest([PROTOCOL, ticket["fund_code"], ticket["thread_id"], ticket["day"], ticket["armed_at"],
                   ticket["run_dir"], ticket["identity"], deadline(ticket).isoformat()])


def receipt_path(gate, ticket):
    return report_path(gate, ticket).with_name("stop-ready.json")


def _require(condition, reason):
    if not condition:
        raise ValueError("R05_" + reason)


def _stamp(path):
    try:
        info = physical_path(path).stat()
    except FileNotFoundError:
        return None
    return [info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns]


def _inputs(directory, code):
    names = ["run.json", "commander.json", "commander-next.json", "commander-live-check.json",
             "supplement-catalog.json",
             "supplement-execution.json", "supplement-tasks.json", "source-rechecks.json", "fund-profiles.json",
             "simulation-market-refresh.json", f"supplement-funds/{code}.json",
             f"fund-business/{code}/business-status.json"]
    # 小型控制文件按完整字节核版，避免同长度替换后恢复旧时间戳产生误判。
    versions = {}
    for name in names:
        path = directory / name
        stamp = _stamp(path)
        content = None
        if stamp and stamp[2] <= 2 * 1024 * 1024:
            with physical_path(path).open("rb") as stream:
                content = file_digest(stream, "sha256").hexdigest()
        versions[name] = [stamp, content]
    return digest(versions)


def _originals(directory):
    # 在收尾核原件时列出已核文件和上级目录。结束回调只比较属性，不遍历或解析原件。
    from app.services.fund_daily_originals import RECEIPTS, SOURCE_ROOTS, _legacy_evidence

    paths = set()
    for name in (*SOURCE_ROOTS, RECEIPTS, "worker-receipts"):
        folder = directory / name
        paths.add(folder)
        actual = physical_path(folder)
        if actual.is_dir():
            def fail(error):
                raise error

            for parent, subdirs, files in actual.walk(on_error=fail):
                subdirs[:] = [d for d in subdirs if d not in {"tmp", "versions", "__pycache__"}]
                parent = folder / parent.relative_to(actual)
                paths.add(parent)
                paths.update(parent / filename for filename in files)
    paths.update(_legacy_evidence(directory))
    for actual in physical_path(directory / RECEIPTS).glob("*.json"):
        path = directory / RECEIPTS / actual.name
        receipt = read(path)
        paths.add(ROOT / "original-downloads" / path.stem[:2] / path.name)
        paths.add(ROOT / receipt["file"])
    versions = []
    for path in sorted(paths):
        base = directory if path.is_relative_to(directory) else ROOT
        _require(path.resolve().is_relative_to(base.resolve()), "ORIGINAL_PATH")
        versions.append([int(base == ROOT), path.relative_to(base).as_posix(), _stamp(path)])
    return versions


def _check_originals(directory, versions):
    start = monotonic()
    for shared, name, stamp in versions:
        _require(monotonic() - start < 5, "ORIGINAL_CHECK_TIMEOUT")
        base = ROOT if shared else directory
        path = base / name
        _require(not Path(name).is_absolute() and ".." not in Path(name).parts and
                 path.is_relative_to(base) and _stamp(path) == stamp, "ORIGINAL_CHANGED")


def _bound(gate, ticket, state, at):
    _require(ticket.get("enabled") is True and ticket.get("stop_protocol") == PROTOCOL, "TICKET")
    code = ticket["fund_code"]
    directory = Path(ticket["run_dir"])
    _require(gate.name == code and directory.resolve() == directory and directory.parent == gate.resolve().parents[2]
             and (ticket.get("independent_rerun") or directory.name == single_run_name(at, code)), "DIRECTORY")
    _require(ticket["identity"] == identity(state) and single_scope_matches(state, code)
             and ticket["day"] == state["checked_at"][:10] == at.date().isoformat(), "IDENTITY")
    _require(datetime.fromisoformat(ticket["armed_at"]) <= at < deadline(ticket), "TIME")
    return code


def prepare(gate, ticket, snapshot, phase, at):
    """只能从本轮总指挥命令写出。未通过的快照也可指导续办，但绝不能授权结束。"""
    directory = Path(ticket["run_dir"])
    state = read(directory / "run.json")
    code = _bound(gate, ticket, state, at)
    _require(phase in PHASES and quality_code(state) == code and snapshot.get("identity") == ticket["identity"],
             "SNAPSHOT")
    version = _inputs(directory, code)
    # 不重复保存原文、全文审阅、完整报告或专项清单。专项结果在回调时从同版业务回执读取。
    fields = ("identity", "status", "can_finish", "live_verified", "verification_fingerprint",
              "counts", "next_action", "announcement_check", "advice_body_verified")
    short = {k: snapshot[k] for k in fields if k in snapshot}
    short["funds"] = [{**row, "remaining": [
        {k: item[k] for k in ("field", "required_date", "outcome", "receipt_status", "next_source", "retry_at",
                              "status", "reason", "source_id") if k in item}
        for item in row.get("remaining", [])]} for row in snapshot["funds"]]
    storage = snapshot.get("original_storage") or {}
    short["original_storage"] = {k: storage[k] for k in ("status", "counts") if k in storage}
    final = phase == "FINISH" and snapshot.get("can_finish") is True
    originals = _originals(directory) if final else []
    _require(version == _inputs(directory, code), "CHANGED_DURING_SEAL")
    ready = {"protocol": PROTOCOL, "binding": binding(ticket), "phase": phase, "prepared_at": at.isoformat(),
             "versions": version, "originals": originals, "snapshot": short}
    path = receipt_path(gate, ticket)
    save(path, ready, replace=True, share_materials=False)
    _require(read(path) == ready, "WRITE")
    return {"phase": phase, "prepared_at": ready["prepared_at"], "version": digest(ready)}


def prepare_for_active(directory, snapshot, action, at):
    from app.services.fund_daily_budget import GATE_ROOT

    codes = snapshot.get("identity", {}).get("scope", [])
    if (len(codes) != 1 or action.upper() not in PHASES
            or (snapshot.get("handoff") or {}).get("status") == "ALREADY_ACCEPTED"):
        return
    from app.services.fund_daily_quality import CODES

    if codes[0] not in CODES:
        return
    gate = GATE_ROOT / "funds" / codes[0]
    path = gate / "armed.json"
    if not path.is_file():
        return
    ticket = read(path)
    if (ticket.get("stop_protocol") == PROTOCOL and ticket.get("identity") and ticket.get("enabled")
            and ticket.get("run_dir") == str(directory)):
        existing = receipt_path(gate, ticket)
        if action in {"accept", "merge"} and existing.is_file():
            old = read(existing)
            if old.get("binding") == binding(ticket) and old.get("versions") == _inputs(directory, codes[0]):
                return
        prepare(gate, ticket, snapshot, action.upper(), at)


def _verify_finish(ticket, state, control, live, ready, at):
    snapshot = ready["snapshot"]
    events = control.get("events") or []
    _require(ready["phase"] == "FINISH" and state.get("status") == "CLOSED" and
             state.get("commander_status") == control.get("status") == "SUCCEEDED" and
             control.get("identity") == ticket["identity"] and not control.get("assignments")
             and not control.get("pending_receipts") and not control.get("work_orders")
             and events and events[-1].get("action") == "FINISH", "NO_FINISH")
    verified = datetime.fromisoformat(live["checked_at"])
    finished = datetime.fromisoformat(events[-1]["at"])
    _require(datetime.fromisoformat(ticket["armed_at"]) <= verified <= finished
             <= datetime.fromisoformat(ready["prepared_at"]) <= at and at - verified <= TTL, "VERIFY_AGE")
    _require(live.get("commander_identity") == ticket["identity"] and live.get("holdings_results_verified") is True
             and live.get("commander_fingerprint")
             and live["commander_fingerprint"] == snapshot["verification_fingerprint"]
             and live.get("original_storage", {}).get("status") == "PASSED"
             and snapshot["original_storage"].get("status") == "PASSED"
             and len(snapshot["funds"]) == 1 and snapshot["funds"][0].get("fund_code") == ticket["fund_code"]
             and snapshot["funds"][0].get("action") == "COMPLETE" and ready["originals"], "VERIFY")
    latest = read(Path(ticket["run_dir"]) / "commander-next.json")
    _require(latest.get("identity") == ticket["identity"] and latest.get("checked_at") == events[-1]["at"]
             and latest.get("status") == "SUCCEEDED" and latest.get("can_finish") is True
             and latest.get("live_verified") is True and latest.get("daily_quality") == live.get("daily_quality")
             and latest.get("verification_fingerprint") == live["commander_fingerprint"], "FINISH_READBACK")
    _check_originals(Path(ticket["run_dir"]), ready["originals"])


def evaluate_ready(gate, payload, ticket, at, report_snapshot):
    """回调不调用 Commander.snapshot，不下载、解压、扫描历史或执行数据库查询。"""
    if at.date().isoformat() != ticket["day"] or at >= deadline(ticket):
        if at.date().isoformat() == ticket["day"] and at >= runtime_deadline(ticket) == deadline(ticket):
            return pause_for_time(ticket, at)
        return evaluate_stop(payload, ticket, at, snapshot={}, state={}, control={})
    directory = Path(ticket["run_dir"])
    marker = read(gate / "active-session.json")
    _require(all(marker.get(k) == ticket[k] for k in ("thread_id", "fund_code", "day", "enabled", "armed_at"))
             and datetime.fromisoformat(marker["deadline_at"]) == deadline(ticket), "MARKER")
    state = read(directory / "run.json")
    code = _bound(gate, ticket, state, at)
    if state.get("status") == "NO_POSITIVE_POSITION" and state["scope"] == []:
        return evaluate_stop(payload, ticket, at, state=state, snapshot={}, control={})
    ready = read(receipt_path(gate, ticket))
    _require(ready.get("protocol") == PROTOCOL and ready["binding"] == binding(ticket)
             and ready["phase"] in PHASES and quality_code(state) == code, "BINDING")
    prepared = datetime.fromisoformat(ready["prepared_at"])
    _require(datetime.fromisoformat(ticket["armed_at"]) <= prepared <= at and at - prepared <= TTL, "AGE")
    _require(ready["versions"] == _inputs(directory, code), "VERSION")
    snapshot = ready["snapshot"]
    _require(snapshot["identity"] == ticket["identity"], "SNAPSHOT")
    control_path = directory / "commander.json"
    control = read(control_path) if control_path.is_file() else {}
    live_path = directory / "commander-live-check.json"
    live = read(live_path) if live_path.is_file() else {}
    if (live.get("commander_identity") == ticket["identity"] and
            live.get("commander_fingerprint") == snapshot.get("verification_fingerprint")):
        snapshot["daily_quality"] = live.get("daily_quality")
    if ready["phase"] == "FINISH" and snapshot.get("can_finish"):
        _verify_finish(ticket, state, control, live, ready, at)
    else:
        snapshot["can_finish"] = False
    decision, record = evaluate_stop(payload, ticket, at, snapshot=snapshot, state=state, control=control,
                                     report_snapshot=report_snapshot)
    _require(ready["versions"] == _inputs(directory, code), "CHANGED_DURING_STOP")
    record["receipt_phase"] = ready["phase"]
    record["receipt_at"] = ready["prepared_at"]
    return decision, record


def missing_receipt(error, ticket, previous, mode):
    reason = str(error) if isinstance(error, ValueError) and str(error).startswith("R05_") else type(error).__name__
    key = digest([binding(ticket), "RECHECK"])
    record = {"accepted": False, "status": "BLOCKED_RECEIPT", "receipt_error": reason, "recheck_key": key}
    if mode == "enforce" and previous.get("recheck_key") == key:
        record["status"] = "PAUSED_NO_PROGRESS"
        return {"continue": False, "stopReason": "未能取得有效的本轮验收回执，停止重复核查，仍未通过。"}, record
    return block("本轮核查回执缺失、过期或版本不符，未通过。仅在原目录和时限内执行 "
                 "fund_daily_commander --action verify，满足条件后再 finish。不得重置计时。"), record
