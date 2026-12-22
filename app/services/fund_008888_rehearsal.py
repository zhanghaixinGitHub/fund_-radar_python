"""008888 的独立日间演练。正式原件只读，各次演练的资料、模型审阅和结论分别封存。"""

from datetime import datetime
from secrets import token_hex

from app.services import fund_008888_rehearsal_model as reviewer
from app.services import fund_008888_round_trial as trial
from app.services.direction_1d_protocol import digest
from app.services.fund_008888_account import CONFIRMED_PLATFORM
from app.services.fund_008888_daily_scope import CODE
from app.services.fund_008888_rehearsal_acceptance import assess
from app.services.fund_008888_rehearsal_account import inspect_account, reference_terms
from app.services.fund_008888_round_prepare import _original, directory_for
from app.services.fund_daily_analysis import PERIODS
from app.services.fund_daily_budget import FUND_RUNTIME_MINUTES
from app.services.fund_daily_guard import LIMIT, SUPPLEMENT_MINUTES, WARN
from app.services.fund_exposure_common import now, read
from app.services.fund_f03_preparation import scope_of
from app.services.prediction_trial_v2 import save_once
from app.services.simulation_recovery import check_storage

CHANNEL = CONFIRMED_PLATFORM  # 只供核查当前建议，不能倒填旧轮。
MAX_SECONDS = FUND_RUNTIME_MINUTES[CODE] * 60
GOAL_SECONDS = 1800
STEPS = ("binding", "account", "periods", "rating", "handoff", "quotes", "freeze", "release", "verify", "finish")


def _require(ok, code):
    if not ok:
        raise ValueError("REHEARSAL_" + code)


def _frozen_source(directory, state, scope, plan, data):
    """只接受同一计划的四份原始冻结输入。不得复用以往的观点、发布或结束状态。"""
    from app.services.daily_shared_freeze import verify_saved

    base = directory / "analysis" / CODE
    _require(base.resolve() == base, "SOURCE_PATH")
    candidates = []
    for path in base.glob("*/sources/freeze-summary.json"):
        _require(path.resolve() == path, "SOURCE_PATH")
        frozen = read(path)
        if frozen.get("frozen_count") != 1 or frozen.get("window") != state["window"]:
            continue
        row, = frozen["funds"]
        if not row.get("evidence_manifest") or row.get("fund_code") != CODE:
            continue
        _require(frozen["owner_hash"] == scope.owner_hash and set(row["packet_hashes"]) == set(PERIODS),
                 "SOURCE_BINDING")
        verify_saved(frozen, path.parent, code=CODE, owner_hash=scope.owner_hash)
        _, _, restored = plan.replay(frozen)
        _require(restored["f03_research"] == data and restored["batch_id"] == scope.batch_id, "SOURCE_PLAN")
        candidates.append(dict(version=path.parent.parent.name, summary=digest(frozen), data=digest(restored)))
    _require(len(candidates) <= 1, "AMBIGUOUS_SOURCE")
    return candidates[0] if candidates else None


def _strict_input(root, day, proof, *, create):
    """由真实原件准备本次独立审阅输入。原批目录只读，严格包仍受工程目录限制。"""
    from app.services.prediction_trial_v2 import checked_input, current_holdings, prepare_trial

    directory = directory_for(day)
    scope = scope_of(read(directory / "run.json"))
    base = directory / "analysis" / CODE
    sources = base / proof["version"] / "sources"
    _require(sources.resolve() == sources and sources.parent.parent == base, "SOURCE_PATH")
    frozen = read(_artifact(sources, "freeze-summary.json"))
    selection = _artifact(sources, "selection.json")
    _require(digest(frozen) == proof["summary"] and frozen["selection_path"] == str(selection), "SOURCE_CHANGED")
    output = root / "analysis" / CODE / proof["summary"] / "trial"
    _require(output == output.resolve() and output.is_relative_to(root), "OUTPUT_PATH")
    if create:
        _require(not output.exists(), "DUPLICATE_REVIEW")
        holdings = current_holdings()
        _require(holdings["owner_hash"] == scope.owner_hash and CODE in holdings["scope"], "CURRENT_POSITION")
        profile, = [row for row in holdings["profiles"] if row["fund_code"] == CODE]
        check_storage()
        prepare_trial(output, selection, holdings=dict(owner_hash=scope.owner_hash, scope=[CODE], profiles=[profile]))
    manifest = read(_artifact(output, "manifest.json"))
    entry, = manifest["selection"]
    _require(entry["fund_code"] == CODE and manifest["inventory"]["owner_hash"] == scope.owner_hash
             and manifest["production_publication"] is False, "SOURCE_SCOPE")
    packet, data = checked_input(output, entry)
    _require(digest(data) == proof["data"] and packet["source_ready"] is True
             and packet["source_path"] == str(sources / "funds" / CODE / "T1/input.json")
             and set(packet["periods"]) == set(PERIODS), "STRICT_INPUT")
    return digest(manifest)


def _plan(directory, state):
    """走正式的预测原件选择及取信规则。在只读事务中检查，不申请授权、不写入冻结或发布。"""
    from app.services.fund_f03_impact import evaluate
    from app.services.fund_ready_account import _session
    from app.services.fund_ready_research import current_rows, research_plan
    from app.services.fund_ready_sources import ReadySources

    def no_request():
        raise ValueError("REHEARSAL_NETWORK_DISABLED")

    scope = scope_of(state)
    rows = current_rows(directory, scope, state["window"])
    quotes = [r for task, r in rows if task["field"].startswith("CLOSE:")]
    with _session() as session:
        store = ReadySources(session.connection(), budget=no_request, clock=now).store
        plan = research_plan(directory, scope, state["window"], store)
        if plan is None:
            return dict(ready=False, reason="NO_CURRENT_VERIFIED_RECEIPTS", expected=len(quotes), verified=0)
        data, records = plan.build()
        frozen = _frozen_source(directory, state, scope, plan, data)
    result = evaluate(CODE, datetime.fromisoformat(scope.cutoff), data["facts"], data["items"])
    _require(digest(result) == data["analysis_hash"], "RESEARCH_CHANGED")
    verified = sum((r.get("evidence_index_ref") or {}).get("receipt_id") in records for r in quotes)
    missing = {h: result["outputs"][h]["blocked"] for h in PERIODS if not result["outputs"][h]["eligible"]}
    ready = verified == len(quotes) == 14 and not missing and frozen is not None
    reason = "RESEARCH_EVIDENCE_INCOMPLETE" if missing or verified != 14 else "NO_FROZEN_INPUT"
    return dict(ready=ready, reason=None if ready else reason, expected=len(quotes),
                verified=verified, blockers=missing, version=data["analysis_hash"], frozen=frozen)


def precheck(day):
    """白天优先查无需再次调用模型就能确认的阻断。通过也只代表具备这些前提。"""
    _require(day >= "2026-12-21", "UNBOUND_DAY")
    directory = directory_for(day)
    state, _, source = _original(day)
    account = inspect_account(directory, state, channel=CHANNEL)
    plan = _plan(directory, state)
    _require(_original(day)[2] == source, "ORIGINAL_CHANGED")
    ready = bool(plan["ready"] and account["verified"])
    reasons = []
    if not plan["ready"]:
        reasons.append(f"同批预测行情凭据核实 {plan['verified']}/{plan['expected']} 份。"
                       + ("另有周期证据不足。" if plan.get("blockers") else ""))
        if plan.get("reason") == "NO_FROZEN_INPUT":
            reasons.append("未找到同批、同版本的四期冻结原件。不能借用历史结论。")
    reasons.extend(account["gaps"].values())
    return dict(status="PRECONDITIONS_MET" if ready else "BLOCKED", prerequisites_met=ready, passed=False,
                day=day, fund_code=CODE, original=source, formal=False, published=False, accepted=False,
                model_calls=0, orders=0, read_only=True, prediction=plan, platform=CHANNEL,
                account_verified=account["verified"], missing=sorted(account["gaps"]), reasons=reasons)


def _artifact(root, name):
    path = root / name
    _require(path == path.resolve() and path.parent == root, "PATH")
    return path


def _save(root, name, data):
    check_storage()
    path = _artifact(root, name)
    save_once(path, data)
    _require(read(path) == data, "READBACK")


def _bound(day, name):
    root = trial.folder(name, day)
    packet = read(_artifact(root, "input.json"))
    _require(packet["trial"] == name and packet["original"] == trial._original_for(day)
             and packet["model_hash"] == digest(packet["model"]) and packet["model"]["fund_code"] == CODE
             and packet["model"]["cutoff"] == trial.cutoff_for(day).isoformat(), "INPUT")
    return root, packet, trial.retained_evidence(packet, day=day)


def _review(packet, response, stage):
    model = packet["model"]
    basis = response.get("topic_basis")
    if basis is not None:
        # 存档会按键名排序。按发送时的原清单顺序重建提示词，不能重排后重算，也不能放宽摘要检查。
        original_basis = reviewer.basis_for(stage)
        _require(basis == original_basis, "TOPIC_VERSION")
        basis = original_basis
    reference = response.get("advice_reference")
    if reference is not None:
        original_terms = reference_terms(stage, model["cutoff"])
        _require(reference == original_terms, "TERMS_CHANGED")
        reference = original_terms
    _require(response["model_hash"] == digest(model) and response["channel"] == CHANNEL
             and response["request_digest"] == digest(reviewer.prompt_for(model, CHANNEL, basis, reference))
             and response["requested_model"] == reviewer.MODEL and response["reasoning_effort"] == reviewer.EFFORT
             and response["provider"] == "codex_exec", "MODEL_BINDING")
    meter = response["usage"]
    total = meter["total_tokens"]
    _require(all(type(meter[k]) is int for k in ("input_tokens", "cached_input_tokens",
                                                 "output_tokens", "total_tokens"))
             and meter["input_tokens"] >= meter["cached_input_tokens"] >= 0 and meter["output_tokens"] > 0
             and total == meter["input_tokens"] + meter["output_tokens"]
             and meter["stop_new_work"] is (total >= LIMIT) and meter["warning"] is (total >= WARN), "METER")
    _require(datetime.fromisoformat(packet["ready_at"]) <= datetime.fromisoformat(response["started_at"])
             <= datetime.fromisoformat(response["ended_at"]) <= now(), "REVIEW_TIME")
    result, analysis = reviewer.validate(model, response["answer"], basis)
    return result, analysis


def _footprint(root, evidence):
    """只计两处隔离文件的实存字节。拒绝链接，既不清点全盘，也不衡量其他进程的写入。"""
    files = size = 0
    for base in (root, evidence):
        for path in base.rglob("*"):
            _require(path.resolve() == path and path.is_relative_to(base), "PATH")
            if path.is_file() and path != root / "validation.json":
                size += path.stat().st_size
                files += 1
            _require(files <= 4000, "SIZE_LIMIT")
    return dict(files=files, bytes=size, excludes="只计演练保留文件，不含验收记录、进程缓存和正式项目全天净增。")


def _conclusion(business, usage, elapsed, through_supplement):
    checks = business["checks"]
    _require(set(checks) == set(STEPS) and all(
        checks[name]["status"] in {"PASSED", "BLOCKED", "NOT_REACHED"}
        and checks[name]["passed"] is (checks[name]["status"] == "PASSED") for name in STEPS), "CHECKS")
    blockers = list(business["blockers"])
    if through_supplement < 0 or through_supplement >= SUPPLEMENT_MINUTES * 60:
        blockers.append("SUPPLEMENT_TIMEOUT")
    if not 0 <= elapsed < MAX_SECONDS:
        blockers.append("RUNTIME_LIMIT")
    if elapsed > GOAL_SECONDS:
        blockers.append("NORMAL_DAY_TIME")
    if usage["total_tokens"] >= LIMIT:
        blockers.append("TOKEN_LIMIT")
    if not blockers and (not business["passed"] or not all(v["passed"] for v in checks.values())):
        blockers.append("UNVERIFIED_STEP")
    return dict(status="BLOCKED" if blockers else "ISOLATED_PASSED", passed=not blockers,
                blockers=blockers, not_reached=[k for k in STEPS if not checks[k]["passed"]
                                               and checks[k]["status"] == "NOT_REACHED"])


def _evaluate(day, name, *, create):
    root, packet, stage = _bound(day, name)
    response = read(_artifact(root, "model-response.json"))
    result, analysis = _review(packet, response, stage)
    if create and not _artifact(root, "review.json").exists():
        trial.finish(name, result, day=day)
    checked = trial.verify(name, day=day)
    review = read(_artifact(root, "review.json"))
    _require(review["result"] == result and checked["original_unchanged"] is True, "ANSWER_CHANGED")
    directory = directory_for(day)
    state = read(directory / "run.json")
    account = inspect_account(directory, state, channel=CHANNEL)
    if response.get("advice_reference"):
        account["advice_reference"] = response["advice_reference"]
    business = assess(directory, state, packet, dict(review, analysis=analysis), account, staged_directory=stage)
    if prior := response.get("precheck"):
        _require(prior["original"] == packet["original"] and prior["day"] == day
                 and prior["fund_code"] == CODE and prior["read_only"] is True, "PRECHECK_CHANGED")
        if not prior["prerequisites_met"]:
            business["blockers"].append("PRECHECK_BLOCKED")
            business["passed"] = False
        if proof := prior["prediction"].get("frozen"):
            _require(_strict_input(root, day, proof, create=False) == response["strict_input"], "STRICT_CHANGED")
    # 本地 14 份行情齐全也不能替代正式预测入口。具备当批回执时，另核其余证据与各期阻断。
    if business["checks"]["quotes"]["passed"]:
        plan = _plan(directory, state)
        business["checks"]["quotes"]["research"] = plan
        if not plan["ready"]:
            business["checks"]["quotes"].update(status="BLOCKED", passed=False, reason=plan["reason"])
            business["blockers"].append(plan["reason"])
            business["passed"] = False
    _require(trial._original_for(day) == packet["original"] and trial.retained_evidence(packet, day=day) == stage,
             "ORIGINAL_CHANGED")
    binding = dict(input=digest(packet), response=digest(response), review=digest(review),
                   account=digest({k: v for k, v in account.items() if k != "checked_at"}),
                   evidence=packet["evidence_hash"], original=packet["original"], business=digest(business))
    if not create:
        saved = read(_artifact(root, "validation.json"))
        _require(saved["binding"] == binding and saved["checks"] == business["checks"]
                 and saved["usage"] == response["usage"] and saved["day"] == day and saved["trial"] == name
                 and saved["formal"] is saved["published"] is saved["accepted"] is False and saved["orders"] == 0
                 and saved["fund_code"] == CODE and saved["original_unchanged"] is True
                 and saved["evidence_directory"] == stage.name and saved["cutoff"] == packet["model"]["cutoff"]
                 and saved["started_at"] == packet["started_at"] and saved["timings"] == packet["timing"]
                 and saved["model_seconds"] == response["seconds"]
                 and saved["requested_model"] == response["requested_model"]
                 and saved["reasoning_effort"] == response["reasoning_effort"]
                 and saved["account"] == {**account, "checked_at": saved["account"]["checked_at"]}, "STALE")
        end = datetime.fromisoformat(saved["ended_at"])
    else:
        end = now()
    start = datetime.fromisoformat(packet["started_at"])
    _require(start <= datetime.fromisoformat(response["ended_at"]) <= datetime.fromisoformat(review["reviewed_at"])
             <= end <= now(), "TIME_ORDER")
    elapsed = round((end - start).total_seconds(), 3)
    decision = _conclusion(business, response["usage"], elapsed, packet["timing"]["through_supplement_seconds"])
    _require(not decision["passed"] or bool(response.get("topic_basis")), "FULL_TOPICS_REQUIRED")
    if not create:
        _require(all(saved[k] == v for k, v in decision.items()) and saved["elapsed_seconds"] == elapsed
                 and saved["review"] == checked and saved["analysis"] == analysis, "DECISION_CHANGED")
        return saved
    report = dict(**decision, trial=name, day=day, fund_code=CODE, stage=7, formal=False, published=False,
                  accepted=False, orders=0, original_unchanged=True, cutoff=packet["model"]["cutoff"],
                  started_at=packet["started_at"], ended_at=end.isoformat(), elapsed_seconds=elapsed,
                  timings=packet["timing"], model_seconds=response["seconds"], usage=response["usage"],
                  requested_model=response["requested_model"], reasoning_effort=response["reasoning_effort"],
                  binding=binding, checks=business["checks"], account=account, analysis=analysis, review=checked,
                  retained_files=_footprint(root, stage), evidence_directory=stage.name,
                  limits=["只代表该批资料的隔离结果，不产生正式发布、订单、准确率或定时任务验收。",
                          "用量为本次独立模型调用实测，含缓存。开发、预取和真实调度不在此数内。"])
    _save(root, "validation.json", report)
    return report


def run(day, name=None, *, review_blocked=False):
    """先查凭据。只有明确要求诊断缺证影响时，才在缺证时花费模型用量。"""
    name = name or ("day-" + now().strftime("%H%M%S") + "-" + token_hex(3))
    _require(day >= "2026-12-21", "UNBOUND_DAY")
    _require(not trial.folder(name, day).exists(), "DUPLICATE_RUN")
    prerequisites = precheck(day)
    if not prerequisites["prerequisites_met"] and not review_blocked:
        return prerequisites
    trial.start(name, day=day, keep_evidence=True)
    root, packet, stage = _bound(day, name)
    _require(prerequisites["original"] == packet["original"], "ORIGINAL_CHANGED")
    proof = prerequisites.get("prediction", {}).get("frozen")
    strict = _strict_input(root, day, proof, create=True) if proof else None
    remaining = MAX_SECONDS - (now() - datetime.fromisoformat(packet["started_at"])).total_seconds()
    _require(remaining > 0, "RUNTIME_LIMIT")

    def failed(receipt):
        _save(root, "model-failure.json", dict(receipt, day=day, trial=name, original=packet["original"]))

    response = reviewer.invoke(packet["model"], timeout=remaining, channel=CHANNEL, basis=reviewer.basis_for(stage),
                               reference=reference_terms(stage, packet["model"]["cutoff"]), on_failure=failed)
    response["precheck"] = prerequisites
    if strict:
        response["strict_input"] = strict
    _save(root, "model-response.json", response)
    return _evaluate(day, name, create=True)


def verify(day, name):
    """只核已有交回。复用原时间，不再次调用模型，不把缺失的结果补成成功。"""
    path = _artifact(trial.folder(name, day), "model-failure.json")
    if path.exists():
        root, packet, stage = _bound(day, name)
        failure = read(path)
        _require(failure["trial"] == name and failure["day"] == day and failure["original"] == packet["original"]
                 and failure["model_hash"] == packet["model_hash"] and failure["stop_new_work"] is True
                 and failure["formal"] is failure["published"] is failure["passed"] is False
                 and failure["status"] == "BLOCKED" and failure["orders"] == 0
                 and not any(_artifact(root, f).exists() for f in ("model-response.json", "validation.json")),
                 "FAILURE_BINDING")
        meter = failure["usage"]
        _require(failure["usage_verified"] is (meter is not None)
                 and (meter is None or reviewer._meter(meter) == meter), "METER")
        if failure.get("advice_reference"):
            _require(failure["advice_reference"] == reference_terms(stage, packet["model"]["cutoff"]), "TERMS_CHANGED")
        return dict(status="BLOCKED", day=day, trial=name, passed=False, published=False, formal=False, orders=0,
                    model_failure=True, usage=meter, usage_verified=meter is not None, stop_new_work=True,
                    model_calls=0, record=str(path), error=failure["error"])
    return _evaluate(day, name, create=False)


def complete_saved(day, name):
    """模型已交回、验收被中断时仅接着读回。未发起过或已收尾的批次不能借此新建演练。"""
    root, packet, _ = _bound(day, name)
    _require(_artifact(root, "model-response.json").is_file()
             and not _artifact(root, "model-failure.json").exists()
             and not _artifact(root, "validation.json").exists(), "NOT_PENDING")
    _require(0 <= (now() - datetime.fromisoformat(packet["started_at"])).total_seconds()
             < MAX_SECONDS, "RUNTIME_LIMIT")
    return _evaluate(day, name, create=True)


def brief(report):
    if "prerequisites_met" in report or report.get("model_failure"):
        return report
    keys = ("day", "trial", "status", "passed", "formal", "published", "orders", "elapsed_seconds",
            "usage", "blockers", "not_reached")
    messages = {"PRECHECK_BLOCKED": "演练开始前已确认缺证，本次只诊断缺口影响。",
                "ACCOUNT_CONDITIONS_REQUIRED": "支付宝渠道的申赎、限额、到账或费率凭据尚未核齐。",
                "QUOTE_AUTHORIZATION_REQUIRED": "本地收盘价与本轮预测所需的查变凭据分开核验，本轮凭据不足。",
                "UNRESOLVED": "未定方向", "FLIP_RISK": "已有事实缺口可能改变方向"}
    periods = dict(zip(PERIODS, ("一日", "五日", "二十日", "半年"), strict=True))
    reasons = []
    for reason in report["blockers"]:
        key, _, detail = reason.partition(":")
        reason_text = messages.get(key, key)
        if detail:
            reason_text += "（" + "、".join(periods.get(k, k) for k in detail.split(",")) + "）"
        reasons.append(reason_text)
    return {**{k: report[k] for k in keys}, "reasons": reasons,
            "record": str(trial.folder(report["trial"], report["day"]) / "validation.json")}
