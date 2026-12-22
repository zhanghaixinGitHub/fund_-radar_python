"""指定日的独立用量演练。原批次只读，模拟材料与正式发布完全分开。"""

import json
import re
from datetime import datetime
from hashlib import file_digest
from secrets import token_hex
from time import monotonic

from app.services.direction_1d_protocol import digest
from app.services.fund_008888_budget_trial import require, review_check
from app.services.fund_008888_daily_scope import FIRST
from app.services.fund_008888_round_prepare import DAY, PINNED_DAY, _original, cutoff_for, directory_for, evidence_path
from app.services.fund_008888_round_view import signals, targets
from app.services.fund_exposure_common import PROJECT, now, read
from app.services.prediction_trial_v2 import save_once
from app.services.simulation_recovery import check_storage

ROOT = PROJECT / ".local-runs"
SOURCE = ROOT / "daily-prediction-20261220-fund-008888"
GATE = ROOT / "daily-recovery/funds/008888"
HOME = ROOT / "daily-recovery/reports/2026-12-20/008888-round"
CLOCK_LIMIT = 1800


def folder(trial, day=DAY):
    cutoff_for(day)
    require(re.fullmatch(r"[a-z][a-z0-9-]{2,31}", trial), "TRIAL_ID")
    home = HOME if day == DAY else ROOT / "daily-recovery" / "reports" / day / "008888-round"
    path = home / trial
    require(path == path.resolve(), "TRIAL_PATH")
    return path


def _snapshot():
    """原门禁、用量、持仓范围和失败报告不得被演练改变。"""
    ticket = read(GATE / "armed.json")
    report = read(GATE / "reports/2026-12-20/execution-quality.json")
    audit = read(HOME.parent / "008888-fundamentals-validation.json")["original"]
    require(ticket["day"] >= report["day"] == str(FIRST.date())
            and ticket["fund_code"] == report["fund_code"] == "008888"
            and report["stop_status"] == "PAUSED_TOKEN_LIMIT" and report["guard"]["stop_new_work"] is True
            and digest(report) == audit["report_digest"], "ORIGINAL_REPORT")
    if ticket["day"] == report["day"]:
        stop = read(GATE / "last-stop-check.json")
        require(ticket["enabled"] is False and digest(stop) == audit["stop_digest"]
                and stop["guard"] == report["guard"], "ORIGINAL_TICKET")
    return digest([audit, report, read(SOURCE / "run.json"), read(SOURCE / "fund-profiles.json")])


def _original_for(day):
    # 20 日已保存的两份演练沿用旧摘要算法，21 日包含原月评、正式停票和 50 项原清单。
    return _snapshot() if day == DAY else _original(day)[2]


def _comparison(brief):
    facts = brief["fundamentals"]
    weights = facts.get("weight_pct", {})
    cash = {name: [annual, quarter] for name, annual, quarter in facts.get("cash", [])}
    metrics = brief["companies"].get("operations", {}).get("rows", [])
    rows = [[name, weights[name], *cash[name], profit, stock, due]
            for name, profit, _, _, stock, due in metrics if name in weights and name in cash]
    return dict(period=facts.get("period"), columns="公司、披露权重%、累计和单季经营净现金亿元、"
                "归母利润同比%、存货和应收较年初变化%", rows=rows)


def packet(prepared, window, *, day=DAY):
    cutoff = cutoff_for(day)
    rating = prepared["rating"]
    require(prepared["fund_code"] == rating["fund_code"] == "008888"
            and datetime.fromisoformat(prepared["cutoff"]) == cutoff and prepared["formal"] is False
            and rating["formal"] is rating["published"] is False and prepared["initialization"]["positive"] is True,
            "PREPARATION")
    require(prepared["account"]["positive"] is True and prepared["account"]["execution_approved"] is False,
            "POSITION")
    require(rating["read_back"] and rating["score"] is not None and len(rating["dimensions"]) == 5,
            "RATING_READBACK")
    local = prepared["local"]
    account = {**prepared["account"], "settlement": "执行前另核渠道和实际费用，不推测到账时间。"}
    if day != DAY:
        require(account.get("advice_only") is True, "POSITION")
        account["current_position_version_matches"] = prepared["initialization"]["current_position_version_matches"]
    numeric = {k: rating[k] for k in ("score", "as_of", "status", "weights", "dimensions", "gaps")}
    numeric["pending_count"] = len(rating["pending"])
    if proof := prepared["initialization"].get("formal_review"):
        require(proof["remaining"] == numeric["pending_count"] and proof["published"] is False, "RATING_INPUTS")
        numeric["evidence_review"] = {k: proof[k] for k in ("verified", "pending", "checked_dependencies")}
        if proof.get("applicability") is not None:
            numeric["evidence_review"]["applicability"] = proof["applicability"]
        numeric["review_scope"] = "仅本地月评补件验收。分红事件另核，不能把估算分当作完整正式评分。"
    model = dict(scope="ISOLATED_REPLAY", published=False, fund_code="008888", cutoff=cutoff.isoformat(),
                 targets=targets(cutoff, window), rating=numeric, account=account, nav_check=prepared["market"],
                 risk=local["nav"], fees=local["fees"], signals=signals(local), companies=_comparison(local),
                 sections_with_limits=prepared["gaps"], missing_same_batch=prepared["blocked_sections"],
                 limits="模拟。市场事实只用截点前已公开且已取得的证据。当前账户复核只用于建议。"
                        "未核当日更正，未拿到完整行业资金和逐单交付、验收、入账、回款。"
                        "资料缺口可翻转方向时保留未定。不得把企业现金流配给订单。")
    if receipt := prepared["initialization"].get("auto_review"):
        from app.services.fund_daily_focus import OUTPUT_LIMIT

        startup = prepared["initialization"]["startup"]
        sizes = startup["bytes"]
        require(startup["formal"] is False and startup["guard_fixture"] is True
                and startup["limit"] == OUTPUT_LIMIT and {"overview", "round", "checks"} <= sizes.keys()
                and all(0 < size <= OUTPUT_LIMIT for size in sizes.values())
                and startup["rating"] == numeric["score"] and startup["periods"] == model["targets"]
                and all(model["nav_check"][k] == v for k, v in startup["nav"].items()), "DAILY_FOCUS")
        require(receipt["checks_passed"] and receipt["published"] is False, "RECEIPT_REVIEW")
        note = ("本次对原件的独立核验。原轮未正式交接，待核与未执行项不算已证实。" if day <= PINNED_DAY
                else "本次为原件的独立核验，不代表正式交接。待核与未执行项不算已证实。")
        model["local_receipts"] = dict(counts=receipt["counts"], top10=receipt["breadth"], limits=note)
        if receipt.get("work"):
            from app.services.fund_008888_supplement_review import signals as verified_signals

            model["local_receipts"]["checks"] = verified_signals(receipt["work"])
    model["batch_key"] = digest([model, prepared["versions"], rating["sources"]])
    require(len(json.dumps(model, ensure_ascii=False, separators=(",", ":")).encode()) <= 12_288, "INPUT_TOO_LARGE")
    return model


def _evidence_binding(directory, record, day):
    """绑定启动时的隔离材料。原批及其他演练即使同日同资料，也不得相互串用。"""
    files = {}
    names = ("run.json", "fund-profiles.json", "supplement-catalog.json", "supplement-funds/008888.json",
             "worker-evidence/008888/observations/discovery.json", "simulation-market-refresh.json")
    for name in names:
        path = directory / name
        if day == DAY and not path.exists():
            continue  # 20 日在绑定前已停止，没有该日的完整目录。
        require(path.resolve() == path and path.is_file(), "ROUND_EVIDENCE_PATH")
        with path.open("rb") as stream:
            files[name] = file_digest(stream, "sha256").hexdigest()
    return dict(version=1, formal=False, trial=record["trial"], day=day, directory=directory.name,
                original=record["original"], model_hash=record["model_hash"], files=files)


def retained_evidence(record, *, day):
    """读回留存工作区，校验试跑编号、来源、模型输入及原始清单。"""
    directory = evidence_path(record["evidence_directory"])
    marker = directory / "round-isolation.json"
    require(marker.resolve() == marker and marker.is_file(), "ROUND_EVIDENCE_PATH")
    proof = _evidence_binding(directory, record, day)
    require(proof == read(marker) and digest(proof) == record["evidence_hash"], "ROUND_EVIDENCE_CHANGED")
    return directory


def start(trial, *, day=DAY, keep_evidence=False):
    from app.services import fund_008888_round_prepare, fund_008888_round_rating

    begin = now()
    clock = monotonic()
    destination = folder(trial, day)
    require(not destination.exists(), "DUPLICATE_RUN")
    check_storage()
    before = _original_for(day)
    evidence = evidence_path(".trial-008888-round-" + token_hex(6)) if keep_evidence else None
    prepared = fund_008888_round_prepare.prepare(review=fund_008888_round_rating.review, day=day,
                                                **({"evidence_directory": evidence} if evidence else {}))
    timing = prepared["timing"]
    require(timing["within_30_minutes"] is True and 0 <= timing["through_supplement_seconds"] < CLOCK_LIMIT,
            "SUPPLEMENT_TIME")
    model = packet(prepared, read(directory_for(day) / "run.json")["window"], day=day)
    require(before == _original_for(day), "REAL_STATE_CHANGED")
    elapsed = round(monotonic() - clock, 3)
    require(elapsed < CLOCK_LIMIT, "PREPARE_TIMEOUT")
    record = dict(trial=trial, started_at=begin.isoformat(), ready_at=now().isoformat(), original=before,
                  prepared_seconds=elapsed, timing=timing, initialization=prepared["initialization"],
                  sources=prepared["versions"], rating=prepared["rating"], model=model, model_hash=digest(model))
    check_storage()
    if evidence:
        proof = _evidence_binding(evidence, record, day)
        save_once(evidence / "round-isolation.json", proof)
        record.update(evidence_directory=evidence.name, evidence_hash=digest(proof))
        retained_evidence(record, day=day)
    save_once(destination / "input.json", record)
    require(read(destination / "input.json") == record, "INPUT_READBACK")
    return model


def _validate(model, result):
    require(set(result) == {"periods", "advice", "batch_key"}, "REVIEW_KEYS")
    require(all(set(item) == {"horizon", "direction", "confidence", "support", "against",
                               "reason", "flip", "gap", "persistence"}
                and isinstance(item["persistence"], str) and item["persistence"].strip()
                for item in result["periods"]), "REVIEW_DURATION")
    require(set(result["advice"]) == {"decision", "new_funds", "reason", "missing", "reassessment_conditions"},
            "ADVICE_KEYS")
    outcome = review_check(model, result)
    require(not outcome["review_issues"], "ADVICE_WORDING")
    return outcome


def _matches_day(record, day):
    if "evidence_directory" in record or "evidence_hash" in record:
        retained_evidence(record, day=day)
    return day == DAY or (record["model"]["cutoff"] == cutoff_for(day).isoformat()
                         and record["sources"]["original"] == record["original"])


def finish(trial, result, *, day=DAY):
    destination = folder(trial, day)
    record = read(destination / "input.json")
    model = record["model"]
    require(record["trial"] == trial and _matches_day(record, day) and digest(model) == record["model_hash"]
            and record["original"] == _original_for(day),
            "ORIGINAL_OR_INPUT_CHANGED")
    require(0 <= (now() - datetime.fromisoformat(record["started_at"])).total_seconds() < 7200, "REVIEW_TIMEOUT")
    outcome = _validate(model, result)
    data = dict(input_hash=digest(record), reviewed_at=now().isoformat(), result=result, outcome=outcome)
    check_storage()
    save_once(destination / "review.json", data)
    return verify(trial, day=day)


def verify(trial, *, day=DAY):
    destination = folder(trial, day)
    record = read(destination / "input.json")
    data = read(destination / "review.json")
    model, result = record["model"], data["result"]
    require(record["trial"] == trial and _matches_day(record, day)
            and digest(model) == record["model_hash"] and data["input_hash"] == digest(record)
            and model["rating"]["score"] == record["rating"]["score"] and record["rating"]["read_back"] is True
            and data["outcome"] == _validate(model, result) and record["original"] == _original_for(day), "READBACK")
    return dict(trial=trial, original_unchanged=True, read_back=True, score=model["rating"]["score"],
                periods={item["horizon"]: item["direction"] for item in result["periods"]},
                decision=result["advice"]["decision"], new_funds=result["advice"]["new_funds"],
                **data["outcome"])
