"""本次新建的独立演练。步骤从当前批次读回，中断不能重置时间或重复请求模型。"""

import json
import re
from datetime import datetime, timedelta
from uuid import uuid4

from app.services import daily_shared_inputs as shared
from app.services import fund_008888_rehearsal_model as model
from app.services import fund_008888_sandbox_recovery as recovery
from app.services import fund_008888_sandbox_review as review
from app.services import fund_008888_sandbox_sources as sources
from app.services import fund_008888_sandbox_terms as terms
from app.services.direction_1d_protocol import digest
from app.services.fund_008888_sandbox_freeze import freeze
from app.services.fund_008888_sandbox_identity import CODE, bound, folder, require
from app.services.fund_daily_budget import FUND_RUNTIME_MINUTES
from app.services.fund_daily_guard import LIMIT, SUPPLEMENT_MINUTES
from app.services.fund_exposure_common import now, read, save
from app.services.fund_f03_preparation import scope_of
from app.services.prediction_window_v2 import window
from app.services.simulation_recovery import check_storage

ADVICE_RULE = (
    "\n建议中的 CONFIRMED 专指本期对应市场或经营利空已由原文确认，不能表示已经阅读或存在利好。"
    "资料为 LIMITED、证据不足或没有确认利空时填 NOT_CONFIRMED。"
    "只用 evidence 中列出的短编号作 ref 和 follow_ref，逐项复核。文字精炼，避免复述原文。"
)


def _record(path, value):
    require(path == path.resolve(), "RECORD_LINK")
    if not path.exists():
        check_storage()
        save(path, value, share_materials=False)
    require(read(path) == value, "RECORD_CHANGED")


def _load(root, name):
    path = recovery.artifact(root, name)
    require(path.resolve() == path, "LINK")
    return read(path)


def start(name):
    from app.services.fund_008888_sandbox_prepare import prepare

    instant, job = now(), str(uuid4())
    day = instant.date().isoformat()
    root = folder(day, name)
    require(instant >= instant.replace(hour=0, minute=30, second=0, microsecond=0), "BEFORE_CUTOFF")
    check_storage()
    root.mkdir(parents=True, exist_ok=False)
    receipt = dict(trial=name, day=day, job_id=job, started_at=instant.isoformat(), formal=False, prompt_version=4,
                   window=window(instant), fund_code=CODE)
    _record(root / "start.json", receipt)
    try:
        prepared = prepare(root / "batch", day=day, job_id=job, guard=lambda: guard(receipt, supplement=True))
    except (ValueError, KeyError, TypeError, RuntimeError) as error:
        _problem(root, receipt, error)
        raise
    _record(root / "prepared.json", prepared)
    return root


def deadline(receipt, *, supplement=False):
    minutes = SUPPLEMENT_MINUTES if supplement else FUND_RUNTIME_MINUTES[CODE]
    return min(datetime.fromisoformat(receipt["started_at"]) + timedelta(minutes=minutes),
               datetime.fromisoformat(receipt["window"]["deadline_at"]))


def guard(receipt, *, supplement=False):
    require(datetime.fromisoformat(receipt["started_at"]) <= now() < deadline(receipt, supplement=supplement),
            "SUPPLEMENT_CLOSED" if supplement else "TIMEOUT")


def binding(root, *, closed=False):
    receipt = _load(root, "start.json")
    prepared = _load(root, "prepared.json")
    original = prepared["state"]
    expected = dict(original, status="CLOSED", commander_status="SUCCEEDED") if closed else original
    state = bound(root / "batch", expected)
    scope = scope_of(state)
    started = datetime.fromisoformat(receipt["started_at"])
    require(root == folder(receipt["day"], receipt["trial"]) and receipt["fund_code"] == CODE
            and receipt["formal"] is False and scope.batch_id == receipt["job_id"]
            and receipt["day"] == scope.cutoff[:10] == started.date().isoformat()
            and state["window"] == receipt["window"] == window(started)
            and started <= datetime.fromisoformat(state["created_at"]) <= datetime.fromisoformat(state["checked_at"])
            and prepared["formal"] is False and prepared["versions"]["batch"] == digest(original)
            and digest(prepared["local"]) == prepared["versions"]["evidence"]
            and prepared["timing"]["within_30_minutes"] and prepared["initialization"]["positive"] is True,
            "START_BINDING")
    return receipt, prepared, state


def strict(root, *, create, closed=False):
    from app.services import fund_008888_daily_business as business
    from app.services.fund_008888_auto_index import QUOTE_POLICY

    require(not closed or not create, "CLOSED")
    receipt, prepared, state = binding(root, closed=closed)
    batch = root / "batch"

    def check():
        if create:
            guard(receipt)

    check()

    def isolated_packet():
        report = sources.verify(batch, state)
        require(report == prepared["sources"] and report["verified"] and report["total"] == report["checked"] == 14,
                "QUOTE_READBACK")
        return freeze(batch, state, create=create, guard=check)

    with shared.isolated_directory(batch / "objects"):
        if state.get("quote_policy") == QUOTE_POLICY:
            original = business.fund.supplement_input(batch, CODE)
            trial, packet, data, context = business._freeze(
                batch, None, state, original, check, isolated_packet=isolated_packet)
        else:
            require(not create, "PRICE_ARCHIVE_DISABLED")
            trial, packet, data = isolated_packet()
            context = review.review_input(batch, prepared, packet, data)
        if state.get("quote_policy") != QUOTE_POLICY and receipt.get("prompt_version") in (2, 3, 4):
            # 关闭后按已核对的当前状态读订单和账龄，准备回执及其摘要仍保留原值。
            context["comparisons"] = review.comparisons(batch, dict(prepared, state=state), context)
            path = root / "review-input.json"
            if receipt["prompt_version"] == 4:
                context["comparisons"]["five_day"] = review.five_day(batch, prepared, context)
                context["input_layout"] = "TABLE_V1"
            elif receipt["prompt_version"] == 3 and (not path.exists() or
                    _load(root, path.name)["context"].get("input_layout") == "TABLE_V1"):
                context["input_layout"] = "TABLE_V1"
            if not path.exists() or "disclosure_scope" in _load(root, path.name)["context"]:
                material = read(data["materials_path"])
                context["disclosure_scope"] = review.current_scope(batch, prepared, context, material)
            if not path.exists() or "target_prices" in _load(root, path.name)["context"]:
                from app.services.fund_008888_sandbox_target import verify as target_prices

                context["target_prices"] = target_prices(state, prepared)
    # 早期试验在准备时只冻结基础问题，附加的建议规则由 model-start 单独绑定。新批次全程使用同一摘要。
    version = receipt.get("prompt_version", 1)
    require(version in (1, 2, 3, 4), "PROMPT_VERSION")
    question = review.prompt(context) + (ADVICE_RULE if version >= 2 else "")
    request = dict(context=context, request_hash=digest(question),
                   schema_hash=digest(review.schema(context, compact=version >= 3)),
                   start_hash=digest(receipt), prepare_hash=digest(prepared), packet_hash=digest(packet))
    if create:
        _record(root / "review-input.json", request)
    require(_load(root, "review-input.json") == request, "CONTEXT_CHANGED")
    return trial, packet, data, context


def _current_position(batch, state):
    """持仓在长审阅期间可能更新。失效时在付出审阅成本或写交付结果前拦下。"""
    from app.services.fund_ready_account import AccountReaders

    current = AccountReaders(batch).positions(scope_of(state))
    require(current["positive"] and current["business_version"] ==
            state["scheduled_market_refresh"]["maintenance"]["position"], "HOLDING_CHANGED")


def _model_answer(root, receipt, context, *, create):
    path = root / "model-response.json"
    failure = root / "model-failure.json"
    require(not failure.exists(), "MODEL_STOP")
    question = review.prompt(context) + ADVICE_RULE
    version = receipt.get("prompt_version", 1)
    if version in (2, 3, 4):
        frozen = _load(root, "review-input.json")
        require(frozen["request_hash"] == digest(question), "REQUEST_CHANGED")
        if version >= 3:
            require(frozen["schema_hash"] == digest(review.schema(context, compact=True)), "SCHEMA_CHANGED")
    if not path.exists():
        require(create, "MODEL_MISSING")
        guard(receipt)
        marker = root / "model-start.json"
        require(not marker.exists(), "MODEL_STARTED")
        if version >= 3:
            _current_position(root / "batch", bound(root / "batch"))
            guard(receipt)
        _record(marker, dict(started_at=now().isoformat(), request=digest(question), trial=root.name))
        result = model.run_model(context, question, review.schema(context, compact=version >= 3),
                                 timeout=(deadline(receipt) - now()).total_seconds(),
                                 on_failure=lambda proof: _record(failure, proof))
        _record(path, result)
    result = _load(root, "model-response.json")
    marker = _load(root, "model-start.json")
    if result.get("provider") == "codex_app_server" or marker.get("provider") == "codex_app_server":
        from app.services.fund_008888_desktop_business import verify_response

        require(version == 4 and frozen["context"] == context, "DESKTOP_CONTEXT")
        verify_response(root, receipt, context, marker, result)
        return result
    require(result["provider"] == "codex_exec" and result["requested_model"] == model.MODEL
            and result["reasoning_effort"] == model.EFFORT and result["model_hash"] == digest(context)
            and result["request_digest"] == marker["request"] == digest(question) and marker["trial"] == root.name
            and datetime.fromisoformat(receipt["started_at"]) <= datetime.fromisoformat(marker["started_at"])
            <= datetime.fromisoformat(result["started_at"]) <= datetime.fromisoformat(result["ended_at"])
            <= now() and result["usage"] == model._meter(result["usage"]), "MODEL_BINDING")
    require(result["usage"]["total_tokens"] < LIMIT and not result["usage"]["stop_new_work"], "TOKEN_STOP")
    return result


def analyze(root):
    receipt, _, _ = binding(root)
    trial, packet, _, context = strict(root, create=True)
    response = _model_answer(root, receipt, context, create=True)
    return trial, packet, context, response


def _report(root, *, create):
    from app.services import fund_008888_sandbox_packet as adapter
    from app.services import fund_008888_sandbox_release as delivery
    from app.services.material_file_access import physical_path

    batch = root / "batch"
    path = recovery.artifact(root, "delivery.json")
    if path.exists():
        create = False
    expected = None if create else _load(root, path.name)
    closed = bool(expected and expected["passed"])
    receipt, prepared, state = binding(root, closed=closed)
    resume = recovery.prior(root, receipt, prepared, expected)
    if create and not resume:
        guard(receipt)
        terms.collect(batch, state, guard=lambda: guard(receipt, supplement=True))
        terms.collect_help(batch, state, guard=lambda: guard(receipt, supplement=True))
    account = dict(prepared["account"], terms=terms.verify(batch, state))
    public = terms.public_review(batch, state)
    fresh = create and not resume
    trial, packet, data, context = strict(root, create=fresh, closed=closed)
    response = _model_answer(root, receipt, context, create=fresh)
    answer = response["answer"]
    if create:
        guard(receipt)
        if receipt.get("prompt_version", 1) >= 3:
            _current_position(batch, state)
        if not resume:
            with shared.isolated_directory(batch / "objects"):
                from app.services.fund_008888_daily_business import _review_file

                _review_file(trial, packet, data, context, answer, lambda: guard(receipt))
                adapter.evaluate(trial, packet, context, response)
        else:
            reviews = trial / "reviews.json"
            require(reviews.resolve() == reviews and json.loads(physical_path(reviews).read_text(encoding="utf8"))
                    == adapter.assemble(packet, context, answer), "REVIEW_CHANGED")
        guard(receipt)
        expected = delivery.execute(batch, state, trial, account=account, advice=answer["advice"],
                                    guard=lambda: guard(receipt), resume=resume)
        _record(path, expected)
    reviews = trial / "reviews.json"
    require(reviews.resolve() == reviews, "REVIEW_LINK")
    stored = json.loads(physical_path(reviews).read_text(encoding="utf8"))
    require(stored == adapter.assemble(packet, context, answer),
            "REVIEW_CHANGED")
    if not expected.get("binding_hash"):
        require(not expected["passed"] and expected["blockers"], "DELIVERY_INCOMPLETE")
        raise ValueError(expected["blockers"][0])
    check = delivery.verify(batch, prepared["state"], trial, expected=expected,
                            account=account, advice=answer["advice"])
    require(check["read_back"] and check == dict(expected, read_back=True),
            "RECHECK_" + ",".join(check["blockers"]))
    report = dict(fund_code=CODE, trial=root.name, day=receipt["day"], job_id=receipt["job_id"],
                  started_at=receipt["started_at"], cutoff=prepared["cutoff"], formal=False, orders=0, published=False,
                  execution_approved=False, passed=check["passed"], read_back=check["read_back"],
                  prepared_hash=digest(prepared), terms_hash=digest([account["terms"], public]),
                  verification_hash=digest(check),
                  model_hash=digest(response), model=response["requested_model"], effort=response["reasoning_effort"],
                  usage=response["usage"], model_seconds=response["seconds"],
                  source_count=prepared["sources"]["checked"],
                  periods={h: v["decision"] for h, v in answer["periods"].items()},
                  stages={k: v["status"] for k, v in check["steps"].items()}, blockers=check["blockers"])
    return report


def finish(root, *, create):
    record = recovery.artifact(root, "validation.json")
    if not create and not record.exists():
        return unfinished(root)
    try:
        result = _report(root, create=create and not record.exists())
    except (ValueError, KeyError, TypeError, RuntimeError) as error:
        if create and not record.exists():
            receipt = _load(root, "start.json")
            if root == folder(receipt["day"], receipt["trial"]) and receipt["formal"] is False:
                _problem(root, receipt, error)
        raise
    if create and not record.exists():
        receipt = _load(root, "start.json")
        guard(receipt)
        _record(record, dict(result, finished_at=now().isoformat()))
    saved = dict(_load(root, record.name))
    finished = datetime.fromisoformat(saved.pop("finished_at"))
    require(saved == result and datetime.fromisoformat(_load(root, "model-response.json")["ended_at"])
            <= finished < deadline(_load(root, "start.json")) and finished <= now(), "FINAL_RECEIPT")
    return dict(result, finished_at=finished.isoformat())


def unfinished(root):
    """无最终回执时只说明停在何处。不能用文件存在或失败回执代替正式验收。"""
    receipt = _load(root, "start.json")
    require(receipt["formal"] is False and receipt["fund_code"] == CODE
            and folder(receipt["day"], receipt["trial"]) == root, "START_BINDING")
    report = dict(fund_code=CODE, day=receipt["day"], trial=root.name, formal=False, passed=False,
                  read_back=False, started_at=receipt["started_at"], blockers=[])
    for path in sorted(root.glob("blocked-*.json")):
        item = _load(root, path.name)
        require(item["start_hash"] == digest(receipt) and item["passed"] is False
                and path.stem == "blocked-" + digest(item)[:12], "BLOCKED_RECEIPT")
        report["blockers"].append(item["error"])
    stages = [("prepared", "资料准备或行情复核"), ("review-input", "四期资料冻结"),
              ("model-start", "模型调用前"), ("model-response", "模型答复或计量"),
              ("delivery", "逐期审阅和隔离交付"), ("validation", "结束复核")]
    for name, stage in stages:
        if not (root / (name + ".json")).is_file():
            report["stopped_at"] = stage
            break
    if (root / "model-failure.json").exists():
        failure = _load(root, "model-failure.json")
        request = _load(root, "review-input.json")
        require(failure["model_hash"] == digest(request["context"]) and failure["stop_new_work"]
                and request["start_hash"] == digest(receipt), "MODEL_FAILURE")
        report["blockers"].append(failure["error"])
        report.update(stop_new_work=True, usage=failure.get("usage"),
                      unexpected_events=failure.get("unexpected", []))
    if (root / "delivery.json").exists():
        delivery = _load(root, "delivery.json")
        report["stages"] = {k: v["status"] for k, v in delivery["steps"].items()}
        report["blockers"].extend(delivery["blockers"])
    report["blockers"] = list(dict.fromkeys(report["blockers"]))
    if not report["blockers"]:
        report["blockers"].append("FRESH_NO_FINAL_RECEIPT")
    return report


def _problem(root, receipt, error):
    steps = ("start", "prepared", "review-input", "model-start", "model-response", "delivery")
    present = [step for step in steps if (root / (step + ".json")).is_file()]
    problem = dict(formal=False, passed=False, start_hash=digest(receipt), recorded=present, error=safe_error(error))
    _record(root / ("blocked-" + digest(problem)[:12] + ".json"), problem)


def safe_error(error):
    code = str(error) if isinstance(error, ValueError) else ""
    return code if re.fullmatch("[A-Z][A-Z_0-9:.,]{2,90}", code) else type(error).__name__
