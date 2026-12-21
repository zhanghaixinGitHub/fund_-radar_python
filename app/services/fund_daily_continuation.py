"""单基金 Stop 续办判断。只缩小下一步，不授予验收，也不把模型自述当成进展。"""

import re
from datetime import datetime
from functools import cache
from pathlib import Path

from app.services.direction_1d_protocol import ZONE, digest
from app.services.fund_daily_budget import runtime_deadline
from app.services.fund_daily_guard import CLOSED_REASON, CLOSEOUT_ACTIONS, closeout_action, supplement_status
from app.services.fund_daily_handoff import active_order, receipt_id
from app.services.fund_daily_profiles import VERIFIED_SOURCE_RESULTS
from app.services.fund_daily_quality import CODES
from app.services.fund_daily_r05_sources import identifier, source_checks, source_steps, timestamp
from app.services.fund_exposure_common import read
from app.services.prediction_daily_guidance import FUND_SCHEDULE_START

_STEPS = {
    "COLLECT_WORKER": "先核对原派工和已写回的回执。若已交回，核实后按原目录 merge、accept，禁止重复派工。",
    "VERIFY_RETURN": "复核已写回的原回执，核对同批证据后执行 accept，不能重复取件。",
    "REPAIR_RECEIPTS": "核对本轮目录清单和逐项回执，修复缺失或错绑的回执。",
    "DISPATCH": "核对原清单，只派发尚未执行的工作，保留原责任方和期限。",
    "RUN_FUND_BUSINESS": "用本轮已核资料执行 fund_daily_fund，保存并读回缺少的结果。",
    "RETURN_BUSINESS_GAPS": "按本轮缺项核对评分、预测及建议的保存与读回，保留无法核实的缺口。",
    "RETURN_TO_WORKER": "核对待办中的失败原因和合格备用来源，只补有依据可执行的缺项。",
    "REVIEWED_NO_DIRECTION": "核对尚未定向的周期和可能翻转判断的已发生事实，无法核实则保留缺口。",
    "REVIEW_ORIGINAL_STORAGE": "在原目录用 fund_daily_originals --action audit 核对原件和共用回执。",
    "VERIFY_FINAL": "复核本轮质量问题，修正后执行 fund_daily_commander --action verify。",
    "FINISH": "已具备收尾条件，按原目录执行 fund_daily_commander --action finish 并核实回执。",
}
_RESULT_FIELDS = ("receipt_bound", "rating_delivered", "predictions_delivered", "advice_delivered",
                  "reviews_saved", "rating_complete", "predictions_complete", "advice_complete")


def _ledger(ticket):
    code, binding = ticket["fund_code"], ticket["identity"]
    path = Path(ticket["run_dir"]) / "supplement-funds" / f"{code}.json"
    if not path.is_file():
        return {}
    ledger = read(path)
    if (ledger.get("fund_code") != code or ledger.get("job_id") != binding["job_id"]
            or ledger.get("day") != ticket["day"] or ledger.get("window") != binding["window"]):
        return {}
    return ledger


def _tasks(ticket):
    path = Path(ticket["run_dir"]) / "supplement-catalog.json"
    if not path.is_file():
        return {}
    catalog = read(path)
    if any(catalog.get(k) != ticket["identity"][k] for k in ("job_id", "window")):
        raise ValueError("COMMANDER_CATALOG_CHANGED")
    rows = [r for r in catalog["tasks"] if r.get("fund_code") == ticket["fund_code"]]
    tasks = {(r["field"], r.get("required_date")): r for r in rows}
    if len(tasks) != len(rows):
        raise ValueError("COMMANDER_CATALOG_DUPLICATE")
    return tasks


def _pending_results(ticket, row, indexed):
    """只筛选取件候选。下游结果仍留在原清单和进展对照中，不能用调度判断签收。"""
    if ticket["fund_code"] != "008888" or not any(item.get("auto_receipt") for item in indexed.values()):
        return set()
    from app.services.fund_008888_auto_account import BUSINESS
    from app.services.fund_008888_auto_receipts import FIRST, MARKER, VERSION
    from app.services.fund_daily_commander import identity

    directory = Path(ticket["run_dir"])
    if ticket["day"] < FIRST or not (directory / "run.json").is_file():
        return set()
    state = read(directory / "run.json")
    if (state.get(MARKER) or {}).get("version") != VERSION or identity(state) != ticket["identity"]:
        return set()
    # 三项都依赖本轮正式建议。到期核对另看本轮历史或一日结果，不能按有无建议推断。
    deferred = set() if row.get("receipt_bound") and row.get("advice_delivered") else set(BUSINESS)
    if not any(state.get(key) and (directory / filename).is_file() for key, filename in (
        ("prediction_outcomes", "prediction-outcomes.json"), ("one_day_outcomes", "one-day-outcomes.json"),
    )):
        deferred.add("outcome_nav")
    return {key for key, item in indexed.items() if key[0] in deferred and item.get("status") == "NOT_ATTEMPTED"}


def _verified_key(item):
    """回执外壳含抓取时间和请求编号。优先认已核事实版本、原文或业务版本。"""
    evidence = item.get("evidence_sha256")
    if item.get("status") not in VERIFIED_SOURCE_RESULTS or not re.fullmatch(r"[0-9a-f]{64}", evidence or ""):
        return None
    versions = {digest([c["source"], c["fact_version"]]) for c in source_checks(item)
                if c.get("reason") == "VERIFIED" and c.get("fact_version")}
    observations = item.get("observations") or {}
    for key in ("account_version", "weight_version", "funding_version", "fact_version"):
        if version := observations.get(key):
            versions.add(digest([key, version]))
    rating = observations.get("rating_ref")
    if isinstance(rating, dict) and re.fullmatch(r"[0-9a-f]{64}", rating.get("sha256") or ""):
        versions.add(digest(["rating_ref", rating["sha256"]]))
    if fact := (item.get("evidence_index_ref") or {}).get("fact_version_id"):
        versions.add(digest(["fact_version_id", fact]))
    for source in item.get("public_sources") or []:
        # 同一行情正文可能由不同请求封装，优先取正文摘要。
        for key in ("body_hash", "raw_sha256"):
            if re.fullmatch(r"[0-9a-f]{64}", source.get(key) or ""):
                versions.add(source[key])
                break
    return digest(sorted(versions)) if versions else evidence


def _materials_key(row, code, items):
    pending = {(r["field"], r.get("required_date")) for r in row.get("remaining") or []}
    verified = set()
    for item in items:
        key = (item["field"], item.get("required_date"))
        if item.get("fund_code") == code and key not in pending and (version := _verified_key(item)):
            verified.add(digest([key, version]))
    return digest([code, sorted(map(digest, pending)), sorted(verified)])


def progress_key(snapshot, code, items):
    """纯函数。仅比较同基金的实际缺口、已核实证据和业务结果，不能用作验收。"""
    rows = [r for r in snapshot.get("funds") or [] if r.get("fund_code") == code]
    if len(rows) != 1:
        raise ValueError("COMMANDER_FUND_ROW_MISMATCH")
    row = rows[0]
    return _progress(snapshot, row, _materials_key(row, code, items))


def business_progress(ticket, snapshot):
    """按当前票据读取同批台账，供派工前与验收回调作同口径比较。"""
    return progress_key(snapshot, ticket["fund_code"], _ledger(ticket).get("items", []))


def closeout_for_ticket(ticket, row, items=None):
    """短回执可能省略计数。只回查本基金同批台账，不能要求所有资料都齐全。"""
    action = closeout_action(row)
    if action != "WAITING" or row.get("receipt_bound"):
        return action
    if items is None:
        items = _ledger(ticket).get("items", [])
    pending = {(r["field"], r.get("required_date")) for r in row.get("remaining") or []}
    usable = any(r.get("fund_code") == ticket["fund_code"]
                 and (r["field"], r.get("required_date")) not in pending and _verified_key(r) for r in items)
    return closeout_action(row, verified=usable)


def _progress(snapshot, row, materials):
    quality = snapshot.get("daily_quality") or {}
    announcement = snapshot.get("announcement_check") or {}
    storage = snapshot.get("original_storage") or {}
    facts = {
        "materials": materials,
        "business": [key for key in _RESULT_FIELDS if row.get(key) is True],
        "horizons": sorted(set(row.get("missing_horizons") or [])),
        "readback": [k for k in ("live_verified", "advice_body_verified") if snapshot.get(k) is True],
        "announcement": sorted(k for k, v in announcement.items() if v is True),
        "quality": sorted({issue for issue in quality.get("issues", []) if identifier(issue)}),
        "completed": [k for k in ("refresh", "rating", "ledger", "release") if quality.get(k)],
        "periods": sorted(set((quality.get("release") or {}).get("periods", []))),
        "storage": [storage.get("status"), sorted({r["issue"] for r in storage.get("issues", [])
                                                   if identifier(r.get("issue"))})],
    }
    return digest(facts)


def busy_lock(ticket):
    """只试探原锁的第一个字节。锁文件长期存在，不能用存在或修改时间推断工作仍在进行。"""
    import msvcrt

    directory = Path(ticket["run_dir"])
    for name, path in (
        ("COMMANDER", directory / "commander-control.lock"),
        ("FUND", directory / "fund-business" / ticket["fund_code"] / "execution.lock"),
        ("SHARED", directory.parent / "daily-prediction.lock"),
    ):
        if not path.is_file():
            continue
        with path.open("rb") as handle:
            try:
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            except OSError as exc:
                if isinstance(exc, PermissionError) or exc.errno == 36:
                    return name
                raise
            msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
    return None


def _handoff(ticket, row, at, load_ledger):
    """只识别同批、同一份完整清单的新交回候选。原件核验与正式接收仍由 merge 完成。"""
    code, binding = ticket["fund_code"], ticket["identity"]
    directory = Path(ticket["run_dir"])
    path = directory / "commander.json"
    control = read(path) if path.is_file() else {}
    if control and control.get("identity") != binding:
        raise ValueError("COMMANDER_RUN_IDENTITY_CHANGED")
    worker = control.get("assignments", {}).get(code)
    if worker != row.get("worker") and control:
        raise ValueError("COMMANDER_ASSIGNMENT_CHANGED")
    event = next((e for e in reversed(control.get("events", []))
                  if e.get("fund_code") == code and e.get("action") in {"DISPATCH", "ACCEPT", "RELEASE"}), {})
    start = datetime.fromisoformat(ticket["armed_at"])
    context = {}
    if worker:
        if event.get("action") != "DISPATCH" or event.get("worker") != worker:
            raise ValueError("COMMANDER_DISPATCH_CHANGED")
        start = max(start, datetime.fromisoformat(event["at"]))
        if start > at:
            raise ValueError("COMMANDER_DISPATCH_IN_FUTURE")
        context.update(worker=worker, dispatched_at=event["at"],
                       assignment_id=digest([binding, ticket["run_dir"], worker, event["at"]]))
    order = control.get("work_orders", {}).get(code)
    merged = control.get("pending_receipts", {}).get(code)
    if order:
        order = active_order(directory, control, code, at)
        context["assignment_id"] = order["assignment_id"]
    if merged:
        ledger = load_ledger()
        if (not order or merged["assignment_id"] != order["assignment_id"] or digest(ledger) != merged["ledger_sha256"]
                or merged["receipt_id"] in control.get("accepted_receipts", {})):
            raise ValueError("COMMANDER_HANDOFF_LEDGER_CHANGED")
        return {**context, "handoff": "AWAITING_ACCEPT", "receipt_id": merged["receipt_id"]}
    path = directory / "worker-receipts" / f"{code}.json"
    if not path.is_file():
        return context
    if not path.resolve().is_relative_to(directory.resolve()):
        return {**context, "handoff": "OUTSIDE_RUN"}
    receipt = read(path)
    if receipt.get("identity") != binding or receipt.get("fund_code") != code:
        return {**context, "handoff": "WRONG_BATCH"}
    token = receipt_id(receipt)
    if token in control.get("accepted_receipts", {}):
        return {**context, "handoff": "ALREADY_ACCEPTED"}
    if receipt.get("dispatch") != order:
        return {**context, "handoff": "WRONG_DISPATCH"}
    ledger = load_ledger()
    if not ledger:
        return {**context, "handoff": "WRONG_LEDGER"}

    def items(data):
        return {(r["fund_code"], r["field"], r.get("required_date")): r for r in data["items"]}

    old, new = items(ledger), items(receipt)
    if (not old or old.keys() != new.keys() or len(new) != len(receipt["items"])
            or len(old) != len(ledger["items"]) or any(k[0] != code for k in new)):
        return {**context, "handoff": "INCOMPLETE"}
    changes = []
    for key, item in new.items():
        if item.get("status") == "NOT_ATTEMPTED":
            if old[key].get("status") != "NOT_ATTEMPTED":
                return {**context, "handoff": "STALE"}
            continue
        fields = ("status", "evidence_sha256")
        if all(item.get(k) == old[key].get(k) for k in fields):
            continue
        tried_at = timestamp(item.get("attempted_at"))
        if not tried_at or not start <= tried_at <= at:
            return {**context, "handoff": "OUTSIDE_TIME"}
        if not re.fullmatch("[0-9a-f]{64}", item.get("evidence_sha256") or ""):
            return {**context, "handoff": "INCOMPLETE"}
        # 接收要核对完整回执。模型是否需要再次核查只看新证据和实质状态。
        # 相同原因的失败网页即使字节或检查次数变化，也不是新的核查路径。
        version = _verified_key(item)
        if version and version == _verified_key(old[key]):
            continue
        # 新编号和失败说明都不能触发多轮 merge。首次失败交回仍可登记原状态。
        if not version and item["status"] == old[key].get("status"):
            continue
        changes.append(digest([key, version or item["status"]]))
    if changes:
        context.update(handoff="REVIEW_REQUIRED", receipt_id=token,
                       handoff_progress=digest(sorted(changes)))
    else:
        context["handoff"] = "NO_NEW_ITEMS"
    return context


def _binding_key(ticket):
    return digest([ticket["fund_code"], ticket["identity"], ticket["thread_id"],
                   ticket["armed_at"], ticket["run_dir"]])


def segment_summary(ticket, previous, mode):
    """最终验收会覆盖上一次决定。只保留同轮同模式的计数，不重复上次续办指令。"""
    prior = previous.get("continuation") or {}
    if mode not in {"observe", "enforce"} or prior.get("mode") != mode:
        return {}
    if previous.get("thread_id") != ticket["thread_id"] or prior.get("binding") != _binding_key(ticket):
        return {}
    counts = prior.get("counts") or {}
    keys = ("CONTINUE", "WAIT", "NO_PROGRESS")
    if not all(type(counts.get(k)) is int and counts[k] >= 0 for k in keys):
        return {}
    return {"mode": mode, "counts": {k: counts[k] for k in keys}}


def plan(ticket, snapshot, previous, at, *, locked=False):
    """只能在原验收已拒绝之后调用。没有完整的同批绑定时沿用现有阻断。"""
    binding, code = ticket.get("identity"), ticket.get("fund_code")
    rows = snapshot.get("funds") or []
    if (not binding or code not in CODES or snapshot.get("identity") != binding or len(rows) != 1
            or rows[0].get("fund_code") != code or binding.get("scope") != [code]
            or not binding.get("job_id") or not binding.get("window", {}).get("deadline_at")):
        return None
    opened = datetime.fromisoformat(binding["window"].get("window_open_at") or ticket["armed_at"])
    if opened.tzinfo is None or opened.astimezone(ZONE).date() < FUND_SCHEDULE_START:
        return None
    cutoff = min(runtime_deadline(ticket), datetime.fromisoformat(binding["window"]["deadline_at"]))
    if at >= cutoff or at < datetime.fromisoformat(ticket["armed_at"]):
        return None
    row = rows[0]
    action = snapshot.get("next_action")
    if action == "CONTINUE":
        action = row.get("action")
    if action not in _STEPS and action != "WAITING":
        return None
    pending = row.get("remaining") or []
    key = _binding_key(ticket)
    old = previous.get("continuation") or {}
    if old.get("binding") != key:
        old = {}
    tried = set(old.get("tried", []))
    floors = dict(old.get("retry_floors") or {})
    info = {"binding": key, "progress": old.get("progress"), "deadline_at": cutoff.isoformat(), "action": action,
            "tried": sorted(tried), "retry_floors": floors, **supplement_status(ticket, at)}
    if old.get("pending_attempt"):
        info["pending_attempt"] = old["pending_attempt"]
    if lock := snapshot.get("busy_lock") or (not locked and busy_lock(ticket)):
        return {**info, "decision": "WAIT", "busy_lock": lock, "next_step": "WAIT_LOCK", "trigger": "LOCK_RELEASE",
                "reason": "已有写入正在执行，等待原锁释放再核对，保留原票据和截止时间。"}
    @cache
    def load_ledger():
        return _ledger(ticket)

    if row.get("worker") or action in {"COLLECT_WORKER", "RETURN_TO_WORKER", "DISPATCH", "VERIFY_RETURN", "WAITING"}:
        info.update(_handoff(ticket, row, at, load_ledger))
        if info.get("receipt_id"):
            action = info["action"] = ("VERIFY_RETURN" if info["handoff"] == "AWAITING_ACCEPT"
                                       else "COLLECT_WORKER")
        elif info.get("worker") and info["worker"] != ticket["thread_id"]:
            # 派工记录不能证明外部窗口仍在运行，也不能证明它已经退出。等待交回或明确释放。
            return {**info, "decision": "WAIT", "awaiting_worker": True, "next_step": "WAIT_WORKER",
                    "trigger": "RECEIPT_OR_RELEASE",
                    "reason": "原责任方尚无新的同批交回，待其返回或核实退出后按原规则释放，不重复派发。"}
    ledger = load_ledger()
    indexed = {(r["field"], r.get("required_date")): r for r in ledger.get("items", []) if r.get("fund_code") == code}
    materials = _materials_key(row, code, indexed.values())
    info["progress"] = _progress(snapshot, row, materials)
    attempt = info.get("pending_attempt") or {}
    unanswered = (attempt.get("progress") == info["progress"]
                  and any(r["field"] == attempt.get("field") and r.get("required_date") == attempt.get("required_date")
                          and r.get("receipt_status") == "NOT_ATTEMPTED" for r in pending))
    if not unanswered:
        info.pop("pending_attempt", None)

    def offer(step, path):
        # 单一来源路径不随其他字段的进展重置，A → B → A 也只提示一次。
        work_id = digest([key, path])
        if work_id not in tried:
            return {**info, **step, "decision": "CONTINUE", "work_id": work_id, "tried": sorted(tried | {work_id})}
        return None

    if info.get("receipt_id"):
        reason = (_STEPS["VERIFY_RETURN"] if action == "VERIFY_RETURN" else
                  "先核对 worker-receipts 中同批新回执与原件，核准后执行 merge 并读回接收结果，禁止重派。")
        # 已 merge 的回执必须允许补 accept。结果不变时不按新工单编号重复提醒。
        handoff = info.get("handoff_progress") or materials
        if item := offer({"next_step": "HANDOFF", "reason": reason}, [action, handoff]):
            return item
    elif action == "COLLECT_WORKER" and info.get("handoff"):
        return {**info, "decision": "NO_PROGRESS", "next_step": "STOP", "trigger": "CORRECT_RECEIPT",
                "reason": "交回资料已接收、迟到、错绑或不完整，保留现场并等待原责任方核对。"}
    elif info.get("supplement_closed") and action in CLOSEOUT_ACTIONS:
        # 已封存的检查点可能生成于补件到期之前。到期后不能再按旧快照提示取数。
        action = closeout_for_ticket(ticket, {**row, "action": action}, indexed.values())
        step = {"RUN_FUND_BUSINESS": "prepare", "RETURN_BUSINESS_GAPS": "publish"}.get(action)
        if step and step not in previous.get("closeout_steps", []):
            reason = ("只用现有证据执行一次 fund_daily_fund，准备评分、四周期预测和建议并读回。"
                      if step == "prepare" else
                      "仅凭真实审阅和评估用 fund_daily_fund --publish-prepared 发布并读回，禁止补取。")
            if candidate := offer({"next_step": action, "action": action, "trigger": "SUPPLEMENT_DEADLINE",
                                   "reason": CLOSED_REASON + reason}, ["CLOSEOUT", step]):
                return candidate
        return {**info, "decision": "NO_PROGRESS", "next_step": "STOP", "trigger": "SUPPLEMENT_DEADLINE",
                "reason": CLOSED_REASON + "没有尚可执行的业务步骤。"}
    elif action in {"RETURN_TO_WORKER", "DISPATCH", "WAITING"}:
        if action == "WAITING" and (not pending or any(r.get("outcome") != "WAITING" for r in pending)):
            return None
        tasks, waits, review = _tasks(ticket), [], []
        candidate = None
        pending_results = _pending_results(ticket, row, indexed)
        deferred = False
        source_end = timestamp(info.get("supplement_deadline_at")) or cutoff
        for item in pending:
            item_key = (item["field"], item.get("required_date"))
            if item_key in pending_results and item.get("receipt_status") == "NOT_ATTEMPTED":
                deferred = True
                continue
            task, entry = tasks.get(item_key, {}), indexed.get(item_key, {})
            steps, wait = source_steps(item, entry, task, at, min(cutoff, source_end), floors)
            if wait and wait.get("trigger") == "SOURCE_RETRY":
                retry_id = digest([key, [item_key, "RETRY_SOURCE", wait["source_id"]]])
                if retry_id in tried:
                    wait.pop("retry_at", None)
                    wait["retry_exhausted"] = True
            for step in steps:
                if candidate or (unanswered and step["next_step"] == "TRY_SOURCE"):
                    continue
                path = [item_key, step["next_step"], step.get("origin_id") or step.get("source_id")]
                if action == "DISPATCH":
                    step["reason"] = "先在原目录登记派工和责任方。" + step["reason"]
                candidate = offer(step, path)
            if wait:
                waits.append(wait)
            elif (not steps and item.get("outcome") == "CONTINUE" and identifier(item["field"])
                  and item.get("receipt_status") != "NOT_ATTEMPTED"):
                review.append(item_key)
        # 先记住所有来源的时间下限，不能因另一项先就绪就丢失退避时间。
        if candidate:
            # 一条也没实际执行时不能仅靠换字段遍历整张表。中途等锁也不清除此标记。
            if candidate["next_step"] == "TRY_SOURCE":
                candidate["pending_attempt"] = {k: candidate[k] for k in ("progress", "field", "required_date")}
            return candidate
        if review and not unanswered:
            field, day = review[0]
            step = {"next_step": action, "field": field, "required_date": day,
                    "reason": f"只核 {field}。" + _STEPS[action]}
            if deferred:
                step["reason"] = f"只按原派工流程核 {field} 的新增证据，保留已有回执。未生成的业务结果暂不取件。"
            if candidate := offer(step, ["REVIEW_MATERIALS", materials]):
                return candidate
        if deferred and not review and not unanswered:
            # 只剩待生成结果与受限资料时，沿用原业务入口。派工和回调共用同一进展标记。
            step = closeout_for_ticket(ticket, row, indexed.values())
            if step in {"RUN_FUND_BUSINESS", "RETURN_BUSINESS_GAPS"}:
                if candidate := offer({"action": step, "next_step": step, "reason": _STEPS[step]},
                                      [step, info["progress"]]):
                    return candidate
        if waits and (not review and not unanswered or any(w.get("retry_at") for w in waits)):
            earliest = min((w for w in waits if w.get("retry_at")), key=lambda w: timestamp(w["retry_at"]),
                           default=waits[0])
            return {**info, **earliest, "decision": "WAIT"}
        if action == "WAITING":
            return {**info, "decision": "WAIT", "next_step": "WAIT_SOURCE", "trigger": "NEW_EVIDENCE",
                    "reason": "原清单仅剩待公布、暂时失败或受限项。"}
        if not pending:
            if candidate := offer({"next_step": action, "reason": _STEPS[action]}, [action, info["progress"]]):
                return candidate
    else:
        path = [action, info["progress"]]
        if item := offer({"next_step": action, "reason": _STEPS[action]}, path):
            return item
    return {**info, "decision": "NO_PROGRESS", "next_step": "STOP", "trigger": "NEW_EVIDENCE",
            "reason": "同批缺口、已核证据和结果没有实质变化，原路径已提示。"}


def apply_plan(ticket, snapshot, previous, at, decision, record, mode, *, locked=False):
    """观察模式保留原返回值。启用后只允许暂停未通过的工作，不能改写成功或到期结果。"""
    if (mode not in {"observe", "enforce"} or record.get("status") != "BLOCKED_INCOMPLETE"
            or record.get("accepted") is not False or decision.get("decision") != "block"):
        return decision, record
    # 观察期间没有派发新指令，切换后不能把建议过的路径误作已派发。
    if (previous.get("continuation") or {}).get("mode") != mode:
        previous = {"closeout_steps": previous.get("closeout_steps", [])}
    info = plan(ticket, snapshot, previous, at, locked=locked)
    if not info:
        return decision, record
    old = previous.get("continuation") or {}
    counts = old.get("counts", {}) if old.get("binding") == info["binding"] else {}
    info["counts"] = {key: counts.get(key, 0) + int(info["decision"] == key)
                      for key in ("CONTINUE", "WAIT", "NO_PROGRESS")}
    record = {**record, "continuation": {**info, "mode": mode}}
    if mode == "observe":
        return decision, record
    if info["decision"] == "CONTINUE":
        day = info.get("required_date")
        date_note = f"目标日 {day}。" if isinstance(day, str) and re.fullmatch(r"\d{4}-\d{2}-\d{2}", day) else ""
        boundary = ""
        if info.get("supplement_deadline_at"):
            boundary = ("补件已结束，禁止新增取数。" if info["supplement_closed"]
                        else f"补件最晚 {info['supplement_deadline_at']}，到时只收尾。")
        reason = (f"{ticket['fund_code']} 未通过。{info['reason']}{date_note}{boundary}原目录 {ticket['run_dir']}。"
                  f"截止 {info['deadline_at']}，仍须完整 verify、finish 和最终验收。")
        return {"decision": "block", "reason": reason}, record
    if info.get("busy_lock") or info.get("awaiting_worker"):
        # 关闭 enabled 会导致在途写入在下一次预算核对时被误杀。
        return {"continue": False, "stopReason": info["reason"]}, {**record, "status": "WAITING_IN_FLIGHT"}
    status = "PAUSED_WAITING" if info["decision"] == "WAIT" else "PAUSED_NO_PROGRESS"
    trigger = f"最早复查时间 {info['retry_at']}。" if info.get("retry_at") else "有新的证据、回执或可行来源后再复核。"
    if info.get("supplement_closed"):
        trigger = "本轮不得再取件。"
    reason = (f"{ticket['fund_code']} 仍未通过。{info['reason']}停止自动续办，保留原待办。"
              f"{trigger}原截止时间 {info['deadline_at']}。")
    return {"continue": False, "stopReason": reason, "systemMessage": reason}, {**record, "status": status}
