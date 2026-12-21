"""只读重放 008888 原批次。后来的清单规则只决定观察范围，不倒签补件或覆盖首收。"""

from collections import Counter
from datetime import datetime, timedelta
from hashlib import sha256
from pathlib import Path

from app.services import fund_ready_sources_receipts as prices
from app.services.direction_1d_protocol import ZONE, digest
from app.services.fund_008888_daily_scope import CODE, HISTORICAL, INDICES
from app.services.fund_008888_quotes import _roster
from app.services.fund_daily_checklist_dates import public_by_cutoff
from app.services.fund_daily_commander import identity
from app.services.fund_daily_evidence import validate_supplement_sources
from app.services.fund_daily_handoff import receipt_id
from app.services.fund_daily_profiles import VERIFIED_SOURCE_RESULTS
from app.services.fund_daily_refresh import validate_reuse
from app.services.fund_daily_scope import single_run_name
from app.services.fund_exposure_common import PROJECT, read
from app.services.fund_f03_preparation import scope_of
from app.services.material_file_access import original_bytes

INDEX = "980017.SZ"
FIELD = "CLOSE:" + INDEX


def _require(ok, reason):
    if not ok:
        raise ValueError("COLLECTION_REPLAY_" + reason)


def _time(value):
    at = datetime.fromisoformat(value)
    _require(at.tzinfo is not None, "TIMEZONE")
    return at.astimezone(ZONE)


def _index(rows):
    result = {r["field"]: r for r in rows}
    _require(len(result) == len(rows) and all(r["fund_code"] == CODE for r in rows), "FIELD")
    return result


def _scope(directory, binding, cutoff, report):
    catalog = read(directory / "supplement-catalog.json")
    original, new, old = report["original"], report["replay"], report["historical_observation_only"]
    _require(report["status"] == "SCOPE_REPLAY_PASSED" and report["fund_code"] == CODE
             and report["share_class"] == "C" and original["directory"] == directory.name
             and _time(original["cutoff"]) == cutoff
             and all(catalog[k] == binding[k] for k in ("job_id", "window")), "SCOPE")
    # 用当夜信息截点重读两只基金已公开的原始披露，不从事后的清单反推当夜持仓。
    roster = _roster(cutoff)
    _require(digest(roster) == new["frozen_roster_version"] and old["source_and_company_list_sha256"] == HISTORICAL
             and digest(old["symbols"]) == old["symbols_sha256"], "DISCLOSURES")
    all_tasks = _index(catalog["tasks"])
    required = set(INDICES) | set(roster["symbols"])
    closes = {k[6:] for k in all_tasks if k.startswith("CLOSE:")}
    _require(len(required) == 14 and required == new["close_required_dates"].keys()
             and closes - required == set(old["symbols"]) and len(closes - required) == 65
             and len(all_tasks) == original["items"] == 115 and "analysis_breadth" in all_tasks, "ROSTER")
    tasks = {k: v for k, v in all_tasks.items() if not k.startswith("CLOSE:") or k[6:] in required}
    _require(len(tasks) == new["items"] == 50 and all(
        tasks["CLOSE:" + symbol]["required_date"] == date
        and _time(tasks["CLOSE:" + symbol]["information_cutoff"]) == cutoff
        for symbol, date in new["close_required_dates"].items()
    ), "REQUIRED_DATES")
    return all_tasks, tasks


def _versions(directory, name):
    path = directory / name / f"{CODE}.json"
    yield read(path)
    for file in (path.parent / "versions").glob("*.json"):
        entry = read(file)
        _require(file.stem == digest(entry) and entry["source_file"] == path.name, "ARCHIVE")
        yield entry["value"]


def _item_digest(rows):
    return digest([{k: v for k, v in row.items() if k != "refresh_plan"} for row in rows])


def _history(directory, binding, tasks, armed, deadline):
    """以工作号、逐项证据摘要、合并时间和签收时间联接回执与台账，绝不使用文件修改时间。"""
    control = read(directory / "commander.json")
    _require(control["identity"] == binding, "CONTROL")
    ledgers = {}
    for ledger in _versions(directory, "supplement-funds"):
        _require(ledger["fund_code"] == CODE and all(ledger[k] == binding[k] for k in ("day", "job_id", "window")),
                 "LEDGER")
        ledgers[_item_digest(ledger["items"])] = digest(ledger)
    workers = {receipt_id(r): r for r in _versions(directory, "worker-receipts")}
    history = []
    events = control["events"]
    for i, event in enumerate(events):
        if event["action"] != "ACCEPT" or not event.get("receipt_id"):
            continue
        token = event["receipt_id"]
        receipt, saved = workers[token], control["accepted_receipts"][token]
        order = receipt["dispatch"]
        sequence, assignment = order["sequence"], order["assignment_id"]
        _require(type(sequence) is int and 1 <= sequence <= i, "SEQUENCE")
        start = events[sequence - 1]
        merges = [e for e in events[sequence:i] if e["action"] == "MERGE" and e.get("receipt_id") == token]
        _require(len(merges) == 1 and event["at"] == saved["accepted_at"] and saved["worker"] == order["worker"]
                 and receipt["identity"] == binding and receipt["fund_code"] == CODE and receipt["reviewed_by"]
                 and start["action"] == "DISPATCH" and order["run_dir"] == str(directory)
                 and start["at"] == order["dispatched_at"] and all(start[k] == v for k, v in order.items())
                 and all(e["fund_code"] == CODE and e["assignment_id"] == assignment for e in (start, merges[0], event))
                 and saved["assignment_id"] == assignment, "HANDOFF")
        merged, accepted = _time(merges[0]["at"]), _time(event["at"])
        _require(armed <= _time(start["at"]) <= merged <= accepted <= _time(order["deadline_at"]) <= deadline,
                 "HANDOFF_TIME")
        rows, version = _index(receipt["items"]), _item_digest(receipt["items"])
        _require(version in ledgers and rows.keys() == tasks.keys() and all(
            rows[k].get("required_date") == task.get("required_date") for k, task in tasks.items()
        ), "RECEIPT_LEDGER")
        history.append(dict(accepted=accepted, merged=merged, rows=rows, receipt=token, ledger=ledgers[version]))
    _require(history and len(history) == len(control["accepted_receipts"])
             and all(a["accepted"] < b["accepted"] for a, b in zip(history, history[1:], strict=False)), "ORDER")
    return history


def _item(directory, task, snapshot, armed, cutoff):
    field = task["field"]
    row = snapshot["rows"][field] if snapshot else {}
    status = row.get("status", "NOT_ATTEMPTED")
    result = dict(field=field, required_date=task.get("required_date"), state="missing", receipt_status=status,
                  available_at=None, evidence_sha256=None, reason=status)
    if status not in {*VERIFIED_SOURCE_RESULTS, "MISMATCH", "REVIEW_REQUIRED"}:
        return result
    try:
        attempted = _time(row["attempted_at"])
        _require(armed <= attempted <= snapshot["merged"] and row.get("observations"), "ATTEMPT_TIME")
        proof = (PROJECT / row["evidence_ref"]).resolve()
        _require(proof.is_relative_to(PROJECT.parent) and proof != directory / "supplement-funds" / f"{CODE}.json",
                 "PROOF_PATH")
        raw = original_bytes(proof)
        _require(sha256(raw).hexdigest() == row["evidence_sha256"], "PROOF_HASH")
        if status in VERIFIED_SOURCE_RESULTS:
            instant = _time(task["information_cutoff"]) if task.get("information_cutoff") else None
            _require(instant is None or (instant <= cutoff and row.get("public_sources") and all(
                public_by_cutoff(s, instant) and (not s.get("received_at") or _time(s["received_at"]) <= attempted)
                for s in row["public_sources"]
            )), "CUTOFF")
            _require(proof != directory / "worker-evidence" / CODE / "observations/discovery.json"
                     and not proof.is_relative_to(directory.parent / "daily-directory-samples"), "DIRECTORY_ONLY")
            validate_supplement_sources(row, CODE, instant, proof, raw)
            validate_reuse(directory, task, row, cutoff)
        return dict(result, state="verified" if status in VERIFIED_SOURCE_RESULTS else "pending",
                    available_at=snapshot["accepted"].isoformat(), evidence_sha256=row["evidence_sha256"])
    except (KeyError, TypeError, ValueError, FileNotFoundError) as exc:
        return dict(result, reason=str(exc) if str(exc).startswith("COLLECTION_REPLAY_") else "PROOF_NOT_VERIFIED")


def _precision(directory, reports, first, task, cutoff, as_of):
    """审计记录只提供旧回执位置。重新读取两份原件，单独比较当时规则和当前规则。"""
    row = first["rows"][FIELD]
    path = directory / "worker-evidence" / CODE / "derived/index-difference.json"
    _require(Path(row["evidence_ref"]) == path and sha256(original_bytes(path)).hexdigest() == row["evidence_sha256"],
             "PRECISION_PROOF")
    proof = read(path)
    _require(proof["status"] == row["status"] == "MISMATCH" and proof["provider"] == prices.URL
             and _time(proof["checked"]) <= first["merged"] <= as_of, "PRECISION_BINDING")
    pointers = read(reports / "008888-first-run-audit.json")
    initial = prices.receipt(pointers["close"]["receipts"][INDEX])
    trigger = proof["values"][1]["received_at"]
    recheck = prices.receipt(next(v["receipt"] for v in pointers["precision"] if v["at"] == trigger))
    for saved, version in zip((initial, recheck), proof["values"], strict=True):
        _require(all(saved[k] == version[k] for k in ("received_at", "sha256"))
                 and all(saved[k] == v for k, v in prices.request(INDEX, task["required_date"]).items())
                 and Path(version["file"]) == prices.path_for(saved["sha256"])
                 and saved["file"] == f"raw/{saved['sha256']}.json" and _time(saved["expires_at"]) > as_of,
                 "PRICE_VERSION")
    _require(_time(initial["received_at"]) <= cutoff < _time(recheck["received_at"]) <= _time(proof["checked"]),
             "PRICE_TIME")
    try:
        prices.same_response(initial, recheck, binding=dict(fund_code=CODE, cutoff=cutoff.isoformat()))
    except prices.Unavailable as exc:
        _require(str(exc) == "VERSION_CHANGED", "ORIGINAL_RULE")
    else:
        raise ValueError("COLLECTION_REPLAY_ORIGINAL_RULE")
    # 只切换比较器版本。交易日、收盘数值和信息截点始终取原批次。
    rule = dict(fund_code=CODE, cutoff=prices.PRECISION_FROM.isoformat())
    comparison = prices.same_response(initial, recheck, binding=rule)
    _require(comparison and comparison["selected"] == initial["sha256"], "FIRST_VALUE")
    return dict(status="MATCH", method=comparison["method"], fields=comparison["fields"],
                first_received_at=initial["received_at"], rechecked_at=recheck["received_at"],
                first_sha256=initial["sha256"], recheck_sha256=recheck["sha256"],
                selected_sha256=comparison["selected"], historical_rule="VERSION_CHANGED")


def _counts(items):
    def count(rows):
        totals = Counter(r["state"] for r in rows)
        return {k: totals[k] for k in ("verified", "pending", "missing")}

    return dict(counts=count(items), close_counts=count(r for r in items if r["field"].startswith("CLOSE:")))


def replay(directory, *, minutes=30):
    """从首次开票起取指定分钟内已签收的最后一版，None 仅用于全轮对照。"""
    directory = Path(directory).resolve()
    _require(directory.parent == PROJECT / ".local-runs" and (minutes is None or type(minutes) is int and minutes >= 0),
             "PARAMETERS")
    state = read(directory / "run.json")
    scope, binding = scope_of(state), identity(state)
    cutoff = _time(scope.cutoff)
    _require(scope.fund_code == CODE and directory.name == single_run_name(cutoff, CODE), "BATCH")
    root = directory.parent / "daily-recovery"
    reports = root / "reports" / binding["day"]
    quality = read(root / "funds" / CODE / "reports" / binding["day"] / "execution-quality.json")
    armed, deadline = _time(quality["armed_at"]), _time(quality["deadline_at"])
    latest = min(armed + timedelta(minutes=120), _time(binding["window"]["deadline_at"]))
    _require(quality["binding_hash"] == digest(binding) and quality["fund_code"] == CODE
             and quality["day"] == binding["day"] and _time(quality["planned_at"]) == cutoff
             and cutoff <= armed < deadline <= latest
             and quality["dispatch_audit"]["current"]["thread_matched"] is True, "ARM")
    as_of = deadline if minutes is None else min(armed + timedelta(minutes=minutes), deadline)
    report = read(reports / "008888-scope-replay.json")
    all_tasks, tasks = _scope(directory, binding, cutoff, report)
    history = _history(directory, binding, all_tasks, armed, deadline)
    _require(history[-1]["ledger"] == report["original"]["ledger_digest"], "HISTORY_VERSION")
    selected = next((v for v in reversed(history) if v["accepted"] <= as_of), None)
    items = [_item(directory, task, selected, armed, cutoff) for task in tasks.values()]
    final = items if selected is history[-1] else [_item(directory, task, history[-1], armed, cutoff)
                                                   for task in tasks.values()]
    current = _counts(items)
    current["precision"] = {"status": "NOT_AVAILABLE"}
    if selected and any(r["field"] == FIELD and r["state"] == "pending" and r["reason"] == "MISMATCH" for r in items):
        try:
            current["precision"] = _precision(directory, reports, history[0], tasks[FIELD], cutoff, as_of)
        except (ValueError, KeyError, TypeError, StopIteration, FileNotFoundError):
            current["precision"] = {"status": "UNVERIFIED"}
        else:
            for key in ("counts", "close_counts"):
                current[key]["verified"] += 1
                current[key]["pending"] -= 1
    changes = [a["field"] for a, b in zip(items, final, strict=True) if a["state"] != b["state"]]
    complete = dict(**_counts(final), accepted_at=history[-1]["accepted"].isoformat(), changed_fields=changes)
    sizes = dict(total=len(tasks), close=14, other=36, historical_excluded=len(all_tasks) - len(tasks))
    return dict(fund_code=CODE, cutoff=cutoff.isoformat(), armed_at=armed.isoformat(), as_of=as_of.isoformat(),
                minutes=minutes, read_only=True, accepted=False, scope=sizes,
                accepted_at=selected["accepted"].isoformat() if selected else None,
                receipt_id=selected["receipt"] if selected else None, items=items, **_counts(items),
                current_rules=current, full_history=complete)
