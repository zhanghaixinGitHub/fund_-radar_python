"""F04 只读核对三只任务。区分配置、首轮执行、业务完成和真实结束，不会补跑或授予验收。"""

import json
from datetime import date, datetime
from pathlib import Path

from app.services.direction_1d_protocol import ZONE, digest
from app.services.fund_008888_schedule import PENDING
from app.services.fund_daily_budget import GATE_ROOT, runtime_deadline
from app.services.fund_daily_commander import identity
from app.services.fund_daily_execution import _final_status, report_path
from app.services.fund_daily_quality import CODES, HORIZONS, quality_code
from app.services.fund_daily_quality_readback import DirectionUnavailable, _release_id, quality_passed
from app.services.fund_daily_run_audit import GRACE, TARGET, audit_runs, plan, schedule_matches
from app.services.fund_daily_scope import single_run_name
from app.services.fund_daily_stop_gate import single_scope_matches
from app.services.fund_daily_usage import totals
from app.services.prediction_daily_guidance import FUND_SCHEDULE_START, scheduled_information_cutoff

LIMIT = 2 * 1024 * 1024
INVALID = (ValueError, KeyError, AttributeError, TypeError, IndexError, OverflowError)


def _check(condition, reason):
    if not condition:
        raise ValueError(reason)


def _stamp(value):
    result = datetime.fromisoformat(value)
    _check(result.tzinfo is not None, "TIMEZONE")
    return result.astimezone(ZONE)


def _read(path):
    """只收现有带摘要的小回执，不解析外部链接、共享正文及业务原件。存储故障直接上抛。"""
    _check(path.resolve() == path, "LOCATION")
    if not path.is_file():
        return {}
    _check(0 < path.stat().st_size <= LIMIT, "SIZE")
    value = json.loads(path.read_bytes())
    _check(set(value) == {"hash", "payload"} and digest(value["payload"]) == value["hash"], "CHECKSUM")
    item = value["payload"]
    _check(isinstance(item, dict) and not item.get("storage_format"), "FORMAT")
    return item


def _usage(root, day, ticket, at):
    path = root / "reports" / str(day) / "resource-usage.json"
    data = _read(path)
    if not data:
        return None
    checked = _stamp(data["checked_at"])
    usage = data["usage"]
    code, thread = ticket["fund_code"], ticket["thread_id"]
    _check(usage["day"] == str(day) and _stamp(ticket["armed_at"]) <= checked <= at, "USAGE_DATE")
    rows = {k: r for k, r in usage["threads"].items() if r["root"] == thread}
    _check(thread in rows and all(
        r["role"] == ("scheduled" if k == thread else "child") and r["thread"] == k and r["code"] == code
        and r["day"] == str(day) and r["identified"] for k, r in rows.items()), "USAGE_SCOPE")
    issues = usage["issues"] or any(row.get("issues") or row.get("pending") for row in rows.values())
    result = totals(rows.values())
    _check(all(type(v) is int and v >= 0 for v in result.values())
           and result["total_tokens"] == result["input_tokens"] + result["output_tokens"], "USAGE_VALUES")
    return dict(as_of=checked.isoformat(), report=str(path), children=len(rows) - 1,
                partial=bool(issues), **result)


def _report(gate, ticket, at):
    path = report_path(gate, ticket)
    report = _read(path)
    if not report:
        return {}, None
    key = digest([ticket[k] for k in ("fund_code", "day", "thread_id", "run_dir", "armed_at")])
    _check(report["key"] == key and report["fund_code"] == ticket["fund_code"] and report["day"] == ticket["day"]
           and report["armed_at"] == ticket["armed_at"] and report["binding_hash"] == digest(ticket["identity"])
           and report["planned_at"] == plan(date.fromisoformat(ticket["day"]), ticket["fund_code"]).isoformat()
           and _stamp(ticket["armed_at"]) <= _stamp(report["checked_at"]) <= at, "REPORT")
    md = path.with_suffix(".md")
    return report, str(md) if md.is_file() and md.resolve() == md else None


def _trace(row, ticket, saved, at, home, inspect):
    """无真实同会话记录时保留未知。重读只在确有需要且调用者开启时进行。"""
    day = date.fromisoformat(ticket["day"])
    source = saved.get("dispatch_audit") or {}
    current = source.get("current")
    if inspect:
        # 收尾报告可能在首轮模型切换或中止前已生成。显式核查时重读同一会话，不能仅凭早期 MATCH 放行。
        refreshed = audit_runs(at, ticket=ticket, home=home, start_day=day, end_day=day)
        latest = refreshed.get("current")
        if current and current.get("model_check") == "DIFFERENT" and (latest or {}).get("model_check") != "DIFFERENT":
            row["issues"].append("MODEL_TRACE_CONFLICT")
        source, current = refreshed, latest
    if not current:
        row["issues"].append("TRACE_UNAVAILABLE")
        return
    _check(current["day"] == row["day"] and current["fund_code"] == row["fund_code"]
           and current["planned_at"] == row["planned_at"] and _stamp(source["checked_at"]) <= at, "TRACE")
    if not current.get("thread_matched"):
        row["issues"].append("THREAD_UNCONFIRMED")
        return
    if current.get("turn_aborted"):
        row["issues"].append("TURN_ABORTED")
    _check(current["dispatch_count"] == row["dispatch_count"] == 1
           and current["dispatched_at"] == row["first_dispatch_at"], "DISPATCH")
    started = current.get("task_started_at")
    models = current.get("models") or []
    if started:
        _check(_stamp(current["dispatched_at"]) <= _stamp(started) <= _stamp(ticket["armed_at"]), "START_ORDER")
        row["started_at"] = started
        delay = int((_stamp(started) - _stamp(row["planned_at"])).total_seconds())
        row["start_delay_seconds"] = delay
        if delay >= GRACE.total_seconds():
            row["issues"].append("START_DELAY")
    else:
        row["issues"].append("START_UNKNOWN")
    _check(all(_stamp(started) <= _stamp(m["at"]) <= _stamp(source["checked_at"]) for m in models), "MODEL_TIME")
    changed = any(m["model"] != TARGET[0] or (m["effort"] and m["effort"] != TARGET[1]) for m in models)
    unknown = not models or current.get("partial") or any(not m["effort"] for m in models)
    row["model_check"] = "DIFFERENT" if changed else "UNKNOWN" if unknown else "MATCH"
    row["actual_models"] = [{k: m[k] for k in ("at", "model", "effort")} for m in models[:8]]
    if row["model_check"] != "MATCH":
        row["issues"].append("MODEL_" + row["model_check"])


def _stop(row, gate, ticket, at):
    record = _read(gate / "last-stop-check.json")
    hook = _read(gate / "last-hook-invocation.json")
    if not record or not hook:
        row["issues"].append("STOP_PENDING")
        return {}
    received, checked = _stamp(hook["received_at"]), _stamp(record["checked_at"])
    delayed = received != checked
    _check(hook["event_name"] == "Stop" and hook["applicable"] is True and hook["ticket_enabled"] is True
           and hook["session_id"] == hook["expected_thread_id"] == hook["ticket_thread_id"]
           == record["thread_id"] == ticket["thread_id"] and hook["turn_id"] == record["turn_id"] and hook["turn_id"]
           and _stamp(ticket["armed_at"]) <= received <= checked <= at
           and (not delayed or (ticket.get("stop_protocol") == "R05_V1" and hook.get("invocation_id")
                                 and (checked - received).total_seconds() < 60)), "STOP_BINDING")
    if (date.fromisoformat(ticket["day"]) >= FUND_SCHEDULE_START
            or hook.get("invocation_id") or record.get("invocation_id")):
        _check(hook.get("invocation_id") and hook["invocation_id"] == record.get("invocation_id"), "INVOCATION")
    result = _final_status(ticket, record)
    if delayed or (ticket.get("stop_protocol") == "R05_V1" and result in {"ACCEPTED", "SKIPPED_NO_POSITIVE_POSITION"}):
        # Python 已准备好返回与外层钩子已验明同次决定分开核对。缺任一回执不得计入正式样本。
        response = _read(gate / "last-hook-response.json")
        wrapper = gate / "last-hook-wrapper.json"
        _check(wrapper.resolve() == wrapper, "LOCATION")
        outer = json.loads(wrapper.read_text("utf-8")) if wrapper.is_file() and wrapper.stat().st_size < LIMIT else {}
        _check(response and response.get("invocation_id") == hook["invocation_id"] == outer.get("invocation_id")
               and response.get("status") == result and outer.get("fund_code") == ticket["fund_code"]
               and outer.get("stage") == "RESPONSE_VALIDATED", "STOP_WRAPPER_UNCONFIRMED")
        _check(all(type(r.get("elapsed_ms")) is int and 0 <= r["elapsed_ms"] < 60_000 for r in (response, outer)),
               "STOP_WRAPPER_TIMEOUT")
        if delayed:
            # 快速钩子在超时边界会重新读时钟。必须由同一外层调用的耗时包住两个时点。
            _check(outer.get("completed_at") and
                   (_stamp(outer["completed_at"]) - received).total_seconds() * 1000 <= outer["elapsed_ms"] + 1,
                   "STOP_WRAPPER_TIME")
            if result.startswith("PAUSED_"):
                _check(ticket.get("paused_at") == record["checked_at"] and record.get("accepted") is False,
                       "PAUSE_TIME")
        if outer.get("completed_at"):
            _check(_stamp(record["checked_at"]) <= _stamp(outer["completed_at"]) <= at, "STOP_WRAPPER_TIME")
        row.update(wrapper_completed_at=outer.get("completed_at"), response_report=response.get("report"))
    row.update(last_stop_check_at=record["checked_at"], stop_status=result)
    if result in {"ACCEPTED", "SKIPPED_NO_POSITIVE_POSITION"}:
        row["ended_at"] = record["checked_at"]
    elif result.startswith("PAUSED_") and not ticket["enabled"] and ticket.get("pause_status") == result:
        row["ended_at"] = record["checked_at"]
    else:
        row["issues"].append("STOP_UNCONFIRMED")
    return record


def _adopted(directory, ticket, release_id):
    """只认原轮实际导入的四期发布，不能读今天的最新发布或用文件修改时间代替。"""
    binding, code = ticket["identity"], ticket["fund_code"]
    fields = ("owner_hash", "fund_code", "horizon", "window", "policy_hash",
              "materials_input_hash", "materials_hash", "nav_input_hash")
    found = {}
    for period in sorted(HORIZONS):
        base = directory / "funds" / code / period / "v2"
        _check(base.resolve() == base, "LOCATION")
        for i, folder in enumerate(base.glob("*")):
            _check(i < 32, "IMPORT_LIMIT")
            path = folder / "v2-import-receipt.json"
            proof = _read(path)
            if not proof or proof.get("releaseId") != release_id:
                continue
            request = _read(folder / "analysis-request.json")
            summary = proof["summary"]
            _check(digest({k: request[k] for k in fields}) == folder.name
                   and request["owner_hash"] == binding["owner_hash"] and request["window"] == binding["window"]
                   and request["fund_code"] == code and request["horizon"] == period
                   and proof["policyHash"] == request["policy_hash"] and proof["status"] == "ADOPTED"
                   and proof["version"] == "COMPREHENSIVE_REVIEW_V2" and proof["contentHash"]
                   and summary["funds"] == 1 and summary["records"] == 4, "IMPORT_BINDING")
            adopted = _stamp(proof["adoptedAt"])
            if not proof["reused"]:
                _check(_stamp(ticket["armed_at"]) <= _stamp(request["requested_at"]) <= adopted, "IMPORT_TIME")
            found[(adopted, proof["contentHash"], proof["policyHash"])] = path
    _check(len(found) <= 1, "IMPORT_CONFLICT")
    if found:
        (when, _, _), path = next(iter(found.items()))
        return dict(binding_hash=digest(binding), release_id=release_id, adopted_at=when.isoformat(), receipt=str(path))


def _business(row, directory, ticket, state, record, report, release, at):
    code, binding = ticket["fund_code"], ticket["identity"]
    start = _stamp(ticket["armed_at"])
    deadline = min(runtime_deadline(ticket), _stamp(binding["window"]["deadline_at"]))
    row["deadline_at"] = deadline.isoformat()
    control = _read(directory / "commander.json")
    live = _read(directory / "commander-live-check.json")
    latest = _read(directory / "commander-next.json")
    business = _read(directory / "fund-business" / code / "business-status.json")
    for obj, key in ((control, "identity"), (live, "commander_identity"), (latest, "identity"), (business, "identity")):
        _check(not obj or obj.get(key) == binding, "BATCH")
    if business:
        _check(business["fund_code"] == code, "FUND")
        try:
            row["release_id"] = _release_id(business["periods"], code)
        except DirectionUnavailable as exc:
            row["issues"].append("DAILY_RELEASE_DIRECTION_UNAVAILABLE")
            row.update(reviewed_release_id=exc.release_id, missing_directions=exc.horizons)
        except ValueError as exc:
            row["issues"].append("DAILY_RELEASE_MIXED" if str(exc) == "DAILY_RELEASE_MIXED"
                                 else "FOUR_PERIODS_UNVERIFIED")
    if live:
        verify = _stamp(live["checked_at"])
        _check(start <= verify <= at, "VERIFY_TIME")
        row.update(verified_at=live["checked_at"], verify_passed=live.get("holdings_results_verified") is True)
    events = control.get("events") or []
    if events and events[-1].get("action") == "FINISH":
        finish = _stamp(events[-1]["at"])
        _check(start <= finish <= at, "FINISH_TIME")
        row.update(finished_at=events[-1]["at"], business_seconds=int((finish - start).total_seconds()))
    # 即使审阅后暂不判定，也可核原发布时刻。验收仍只认有完整方向的 release_id。
    observed_id = row["release_id"] or row.get("reviewed_release_id")
    if observed_id:
        local = _adopted(directory, ticket, observed_id)
        if local:
            if release:
                _check(local["release_id"] == release["release_id"] and local["binding_hash"] == release["binding_hash"]
                       and _stamp(local["adopted_at"]) == _stamp(release["adopted_at"]), "PUBLICATION_CONFLICT")
            release = local
            row["publication_receipt"] = local["receipt"]
    if release:
        _check(release["binding_hash"] == row["binding_hash"] and release["release_id"]
               and release["release_id"] == observed_id and start <= _stamp(release["adopted_at"]) <= at,
               "PUBLICATION")
        row["published_at" if row["release_id"] else "reviewed_published_at"] = release["adopted_at"]
    elif observed_id:
        row["issues"].append("PUBLICATION_TIME_UNVERIFIED")
    if not row["verified_at"] or not row["verify_passed"]:
        row["issues"].append("VERIFY_INCOMPLETE")
    if not row["finished_at"]:
        row["issues"].append("FINISH_INCOMPLETE")
    if row["stop_status"] != "ACCEPTED":
        return
    _check(row["verify_passed"] and row["finished_at"] and row["release_id"]
           and control["status"] == state["commander_status"] == latest["status"] == "SUCCEEDED"
           and state["status"] == "CLOSED" and latest["live_verified"] is True and latest["can_finish"] is True
           and latest["verification_fingerprint"] == live["commander_fingerprint"]
           and latest["verification_fingerprint"]
           and verify <= finish == _stamp(latest["checked_at"]) <= _stamp(row["ended_at"]) and finish < deadline
           and (not release or _stamp(row["published_at"]) <= verify), "FINISH_CHAIN")
    row["stop_delay_seconds"] = int((_stamp(row["ended_at"]) - finish).total_seconds())
    if not quality_code(state):
        row["status"] = "LEGACY_ACCEPTED"
        return
    quality = live.get("daily_quality")
    _check(quality and quality == record.get("daily_quality") == latest.get("daily_quality")
           and quality_passed(state, quality) and quality["release"]["release_id"] == row["release_id"], "QUALITY")
    row["analysis_hash"] = digest(quality["release"]["analysis"])
    _check(report and row["report"] and report["phase"] == "STOP" and report["stop_status"] == "ACCEPTED"
           and report["release_id"] == row["release_id"] and report["special_checks"] is True
           and report["live_verified"] is True and _stamp(report["checked_at"]) >= _stamp(row["ended_at"]), "REPORT")
    if ticket.get("stop_protocol") == "R05_V1":
        _check(report.get("stop_invocation_id") == record["invocation_id"]
               and report.get("stop_checked_at") == row["ended_at"] and row.get("response_report") == "SAVED"
               and row.get("wrapper_completed_at") and _stamp(row["ended_at"]) < deadline,
               "STOP_REPORT_UNCONFIRMED")
    scheduled = row.get("scheduler_states") or []
    success = (release and row["model_check"] == "MATCH" and row["started_at"]
               and not {"TURN_ABORTED", "MODEL_TRACE_CONFLICT"}.intersection(row["issues"])
               and not {"FAILED", "ERROR", "CANCELLED", "CANCELED"}.intersection(scheduled))
    row["status"] = "CONFIRMED" if success else "INCOMPLETE"


def _audit(row, root, at, home, inspect, release):
    code, day = row["fund_code"], row["day"]
    gate = root / "funds" / code
    ticket = _read(gate / "armed.json")
    if not ticket or ticket["day"] != day:
        if row["dispatch_count"] and row.get("calendar_block") != "VERIFIED":
            row["issues"].append("ARM_UNCONFIRMED")
        return
    _check(ticket["fund_code"] == code and ticket["thread_id"] and _stamp(ticket["armed_at"]) <= at
           and str(_stamp(ticket["armed_at"]).date()) == day, "ARM")
    pause = ticket.get("pause_status") or ""
    row.update(armed_at=ticket["armed_at"], status=pause if pause.startswith("PAUSED_") else "INCOMPLETE",
               independent_rerun=bool(ticket.get("independent_rerun")))
    if ticket.get("paused_at"):
        _check(_stamp(ticket["armed_at"]) <= _stamp(ticket["paused_at"]) <= at, "PAUSE_TIME")
        row["paused_at"] = ticket["paused_at"]
    if not ticket.get("identity"):
        row["issues"].append("NOT_BOUND")
        return
    directory = Path(ticket["run_dir"])
    _check(directory.is_absolute() and directory.resolve() == directory and directory.parent == root.parent
           and (ticket.get("independent_rerun") or directory.name == single_run_name(date.fromisoformat(day), code)),
           "DIRECTORY")
    state = _read(directory / "run.json")
    _check(single_scope_matches(state, code) and identity(state) == ticket["identity"]
           and ticket["identity"]["day"] == day
           and scheduled_information_cutoff(state["window"], code).isoformat() == row["planned_at"], "BINDING")
    row["binding_hash"] = digest(ticket["identity"])
    report, row["report"] = _report(gate, ticket, at)
    _trace(row, ticket, report, at, home, inspect)
    try:
        row["usage"] = _usage(root, day, ticket, at)
    except INVALID:
        row["issues"].append("USAGE_UNVERIFIED")
    record = _stop(row, gate, ticket, at)
    if not state["scope"]:
        _check(row["stop_status"] == "SKIPPED_NO_POSITIVE_POSITION", "SKIP")
        row["status"] = "SKIPPED_NO_POSITIVE_POSITION"
        return
    _check(row["stop_status"] != "SKIPPED_NO_POSITIVE_POSITION", "SKIP")
    _business(row, directory, ticket, state, record, report, release, at)


def audit_day(day, *, at, root=GATE_ROOT, home=None, inspect_models=False, releases=None):
    """实际发布时刻只认另行核过的正式库记录。输出中不含账户、会话编号或会话内容。"""
    _check(type(day) is date and at.tzinfo is not None and day <= at.astimezone(ZONE).date(), "DAY")
    root = Path(root).resolve()
    schedule = audit_runs(at, home=home, start_day=day, end_day=day, gate_base=root / "funds")
    items = {}
    for planned in schedule["schedule"]:
        code = planned["fund_code"]
        config = schedule["config_now"].get(code, {})
        current = plan(at.astimezone(ZONE).date(), code)
        actual_rule = config.get("rrule")
        row = items[code] = dict(
            **planned, schedule_status=planned["status"], config_now=config,
            config_matches_target=(config.get("model"), config.get("effort")) == TARGET if config else None,
            schedule_matches_target=schedule_matches(code, current, actual_rule, current_config=True)
            if actual_rule else None,
            model_check="UNKNOWN", actual_models=[], started_at=None, armed_at=None, published_at=None,
            release_id=None, verified_at=None, verify_passed=None, finished_at=None, ended_at=None,
            stop_status=None, report=None, usage=None, issues=[],
        )
        if row["schedule_matches_target"] is False:
            row["issues"].append("CONFIG_SCHEDULE_CHANGED")
        if row["config_matches_target"] is False:
            row["issues"].append("CONFIG_MODEL_CHANGED")
        if row.get("calendar_status") in PENDING:
            row["issues"].append(row["calendar_status"])
        try:
            _audit(row, root, at, home, inspect_models, (releases or {}).get(code))
        except INVALID as error:
            reason = str(error) if type(error) is ValueError and str(error).isidentifier() else "MALFORMED"
            row.update(status="UNCONFIRMED")
            row["issues"].append(reason)
        if row.get("calendar_status") in PENDING or row.get("calendar_status") == "NON_TRADING_DAY":
            if row["armed_at"] or row["dispatch_count"] and row.get("calendar_block") != "VERIFIED":
                row["issues"].append("CALENDAR_BLOCK_UNCONFIRMED")
                if row["status"] in {"CONFIRMED", "LEGACY_ACCEPTED"}:
                    row["status"] = "UNCONFIRMED"
    _check(set(items) == CODES, "SCHEDULE")
    return dict(day=str(day), checked_at=at.astimezone(ZONE).isoformat(), items=items,
                legacy=day < FUND_SCHEDULE_START, warnings=schedule["warnings"], evidence_eligible=False)
