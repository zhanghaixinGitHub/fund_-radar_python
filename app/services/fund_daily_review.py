"""每日入口直接衔接严格资料冻结、准备、实际审阅核验和发布凭据。"""

from pathlib import Path

from app.services.direction_1d_protocol import digest
from app.services.fund_exposure_common import now, read, save
from app.services.fund_materials_store import versioned_save


def _comparison(shadow, research, frozen, trial, enabled):
    """精简包本身不能容纳或不能安全展示时保留完整入口。业务和原件错误继续抛出。"""
    from app.services.fund_f04_brief import _check_trial

    reason = "F04_DISABLED"
    if enabled:
        try:
            return shadow.prepare(research, frozen, trial=trial)
        except ValueError as exc:
            reason = str(exc)
            if reason not in {"F04_EXPANSION_REQUIRED", "F04_PRIVATE_OUTPUT", "F04_UNSAFE_TEXT",
                              "F04_BATCH_CHANGED", "F04_PROFILE_TIME"}:
                raise
    # 对照关闭、超限或同批补件后仍重验本轮原件与四份正式输入，禁止用回切跳过证据检查。
    if not shadow.in_scope(research.plan):
        return {"status": "NO_POSITIVE_HOLDING"}
    _, restored, _ = research.replay(frozen)
    _check_trial(trial, research.plan.scope, frozen, restored["packets"])
    return dict(status="FULL_ONLY", compared=dict(production_accepted=0, trial_checked=True,
                decision=dict(status="FULL_REQUIRED", active_input="FULL", switch_approved=False, blockers=[reason])))


def _save_once(path, value):
    if not path.is_file():
        try:
            save(path, value)
        except FileExistsError:
            pass  # 并发同版只读回已发布的唯一副本。
    if digest(read(path)) != digest(value):
        raise ValueError("F04_COMPARISON_READBACK")


def prepare_daily_review(directory, request_packet, *, research=None, shadow=None, on_frozen=None,
                         compare_input=True):
    """每基金每材料版本共用一份四周期审阅包；不自动编写经济结论。"""
    from app.commands.fund_prediction_v2_sources import freeze_sources
    from app.services.prediction_trial_v2 import evaluate_trial, prepare_trial, storage_check

    request = read(Path(request_packet["path"]))
    identity = {
        key: request[key]
        for key in ("owner_hash", "fund_code", "window", "policy_hash", "materials_input_hash", "materials_hash")
    }
    identity["nav_input_hash"] = request.get("nav_input_hash")
    if shadow is not None:
        if not research or research.plan.scope.owner_hash != request["owner_hash"] or (
                research.plan.scope.fund_code != request["fund_code"]):
            raise ValueError("F04_REQUEST_SCOPE")
        if not shadow.in_scope(research.plan):
            return {**request_packet, "preparation_status": "NO_POSITIVE_HOLDING"}
    if research is not None:
        identity["f03_input"] = research.identity()
    base = Path(directory) / "analysis" / request["fund_code"] / digest(identity)
    sources, trial = base / "sources", base / "trial"
    instant = now()
    guard = storage_check(instant.replace(hour=0, minute=0, second=0, microsecond=0).isoformat())
    if (sources / "freeze-summary.json").exists():
        frozen = read(sources / "freeze-summary.json")
        if (trial / "manifest.json").exists():
            from app.services.daily_shared_freeze import verify_saved

            verify_saved(frozen, sources.resolve(), code=request["fund_code"], owner_hash=request["owner_hash"])
        # 此目录由资料、净值和规则身份决定；同一输入的失败保留原原因。
        # 真正补齐后身份改变，自然使用新的sources目录，不能重写旧失败目录。
    elif research is not None:
        frozen = freeze_sources(sources, analysis_requests=[Path(request_packet["path"])],
                                evidence_plans={request["fund_code"]: research})
    else:
        frozen = freeze_sources(sources, analysis_requests=[Path(request_packet["path"])])
    if not frozen["frozen_count"]:
        return {**request_packet, "preparation_status": "WAITING_SOURCE_REPAIR", "source_summary": frozen}
    comparison = {}
    if (not shadow or on_frozen is not None) and research is not None:
        research.confirm(frozen)
        if on_frozen is not None:
            on_frozen()
    if not (trial / "manifest.json").exists():
        prepare_trial(trial, Path(frozen["selection_path"]))
    if shadow is not None:
        observed = _comparison(shadow, research, frozen, trial, compare_input)
        if observed["status"] == "NO_POSITIVE_HOLDING":
            return {**request_packet, "preparation_status": "NO_POSITIVE_HOLDING"}
        # 四期共用一份对照。向入口只传索引和切换结论，避免在各周期重复携带核对明细。
        summary = dict(observed["compared"])
        audit = summary.pop("equivalence", None)
        comparison["f04_comparison"] = summary
        if "packet" in observed:
            if digest(observed["packet"]) != observed["packet_hash"]:
                raise ValueError("F04_COMPARISON_READBACK")
            path = base / "comparison.json"
            _save_once(path, observed["packet"])
            summary.update(packet_hash=observed["packet_hash"], path=str(path.resolve()))
            if audit is not None:
                proof = base / "comparison-check.json"
                value = dict(version="T17_V2", packet_hash=observed["packet_hash"],
                             **observed["compared"])
                _save_once(proof, value)
                summary.update(check_path=str(proof.resolve()), check_hash=digest(value))
    reviews = trial / "reviews.json"
    evaluated = None
    if reviews.exists():
        # 仍逐项重验真实审阅，不因某次evaluate成功而跳过后来被改动的文件。
        evaluated = evaluate_trial(trial, reviews)
        versioned_save(Path(request_packet["review_path"]), {"trial_directory": str(trial.resolve())})
    versioned_save(base / "storage-check.json", guard)
    return {
        **request_packet,
        **comparison,
        "preparation_status": "EVALUATED" if evaluated else "READ_AND_JUDGE",
        "trial_directory": str(trial.resolve()),
        "prepared_input": str(trial / "inputs" / (request["fund_code"] + ".json")),
        "reviews_file": str(reviews),
        "evaluation": evaluated,
        "next_action": (
            "通过项目的fund_exposure_common.read读取prepared_input和所指向的资料，核对原文后撰写四周期reviews_file；"
            "继续原每日入口自动核验、发布、读回及生成建议。"
        ),
    }
