"""在演练目录只读复验。原任务只用于确定账户、批次、窗口和证据来源，不重启派发。"""

import json
import re
from datetime import datetime
from pathlib import Path

from sqlalchemy.exc import SQLAlchemyError

from app.services.direction_1d_protocol import digest
from app.services.fund_008888_daily_scope import CODE, INDICES
from app.services.fund_008888_quotes import TARGET
from app.services.fund_daily_analysis import PERIODS, before_adoption, readback_analysis
from app.services.fund_daily_commander import business_result, identity
from app.services.fund_daily_profiles import VERIFIED_SOURCE_RESULTS
from app.services.fund_daily_quality import check_ledger, quality_code, rating_breakdown
from app.services.fund_daily_quality_readback import _check_release, _release_id, quality_passed, release_binding
from app.services.fund_daily_topics import TOPICS
from app.services.fund_exposure_common import PROJECT, read
from app.services.fund_f03_preparation import scope_of

_INVALID = (ValueError, TypeError, KeyError, IndexError, AttributeError, ArithmeticError, RuntimeError, SQLAlchemyError)


def _require(ok, reason):
    if not ok:
        raise ValueError(reason)


def _read(directory, name):
    path = directory / name
    _require(path.resolve() == path and path.is_relative_to(directory), "ISOLATION_PATH")
    return read(path)


def _binding(directory, state, packet, review, stage):
    from app.services.fund_008888_round_trial import _original_for, _validate, retained_evidence
    from app.services.fund_daily_scope import single_run_name

    scope = scope_of(state)
    cutoff = datetime.fromisoformat(scope.cutoff)
    _require(quality_code(state) == CODE and directory == directory.resolve()
             and directory == PROJECT / ".local-runs" / single_run_name(cutoff, CODE)
             and _read(directory, "run.json") == state, "ORIGINAL_SCOPE_CHANGED")
    model, rating = packet["model"], packet["rating"]
    base = {k: v for k, v in model.items() if k != "batch_key"}
    _require(model["fund_code"] == CODE and model["cutoff"] == scope.cutoff
             and set(model["targets"]) == set(PERIODS)
             and model["targets"]["T1"]["target"] == state["window"]["target_nav_date"]
             and packet["sources"]["original"] == packet["original"]
             and rating["sources"]["scope"] == digest(scope.keys())
             and model["batch_key"] == digest([base, packet["sources"], rating["sources"]])
             and packet["model_hash"] == digest(model) and review["input_hash"] == digest(packet)
             and review["outcome"] == _validate(model, review["result"]), "REVIEW_BINDING")
    _require(packet["initialization"]["positive"] is True and packet["timing"]["within_30_minutes"] is True
             and 0 <= packet["timing"]["through_supplement_seconds"] < 1800, "COLLECTION_WINDOW")
    day = cutoff.date().isoformat()
    _require(_original_for(day) == packet["original"], "ORIGINAL_CHANGED")
    if stage is None:
        return scope, cutoff, None
    _require(stage == stage.resolve() and stage.parent == PROJECT.parent
             and stage == retained_evidence(packet, day=day), "ISOLATION_PATH")
    staged = _read(stage, "run.json")
    _require(identity(staged) == identity(state) and scope_of(staged).keys() == scope.keys()
             and _read(stage, "fund-profiles.json") == _read(directory, "fund-profiles.json")
             and _read(stage, "supplement-catalog.json") == _read(directory, "supplement-catalog.json"),
             "STAGED_SCOPE_CHANGED")
    return scope, cutoff, staged


def _periods(review, model):
    from app.services.fund_008888_rehearsal_model import sources

    analysis = review.get("analysis") or {}
    refs = sources(model)
    items = {r["horizon"]: r for r in review["result"]["periods"]}
    _require(len(review["result"]["periods"]) == 4 and set(items) == set(PERIODS), "REVIEW_HORIZONS")
    incomplete, unresolved, flip = [], [], []
    for horizon in PERIODS:
        row = analysis.get(horizon) or {}
        topics = row.get("topics") or {}
        if (set(topics) != TOPICS[CODE].keys()
                or any(not isinstance(v, str) or not v.strip() for v in topics.values())
                or not all(isinstance(row.get(k), str) and row[k].strip() for k in ("support_ref", "counter_ref"))
                or row["support_ref"] not in refs or row["counter_ref"] not in refs
                or refs[row["support_ref"]] == refs[row["counter_ref"]]
                or row.get("gap_kind") not in {"EVIDENCE_GAP", "FUTURE_RISK"}
                or row.get("gap_effect") not in {"NONE", "LOWER", "REVERSES", "UNKNOWN"}):
            incomplete.append(horizon)
        elif row["gap_kind"] == "EVIDENCE_GAP" and row["gap_effect"] in {"REVERSES", "UNKNOWN"}:
            flip.append(horizon)
        if items[horizon]["direction"] not in {"UP", "DOWN"}:
            unresolved.append(horizon)
    return dict(incomplete=incomplete, unresolved=unresolved, flip_risk=flip,
                directions={h: items[h]["direction"] for h in PERIODS})


def _quotes(state, rows, symbols, directory):
    from app.services.fund_008888_auto_index import verify
    from app.services.fund_daily_supplements import task_key

    expected = {"CLOSE:" + s for s in (*INDICES, TARGET, *symbols)}
    market = [r for r in rows if r["field"].startswith("CLOSE:")]
    _require(len(expected) == len(market) == 14 and {r["field"] for r in market} == expected
             and all(r["fund_code"] == CODE for r in market), "QUOTE_SCOPE")
    local = [r for r in market if r["status"] in VERIFIED_SOURCE_RESULTS]
    # 离线重算不带正式索引。只对回原轮同一交易日、同一证券、同一原件的已验凭据，
    # 不能沿用另一批的结果，也不能用今天重新取得的行情代替原轮核验。
    original = _read(directory, f"supplement-funds/{CODE}.json")
    binding = identity(state)
    _require(original["fund_code"] == CODE and all(original[k] == binding[k] for k in ("day", "job_id", "window")),
             "QUOTE_BATCH_CHANGED")
    source = {task_key(r): r for r in original["items"]}
    _require(len(source) == len(original["items"]), "QUOTE_DUPLICATE")
    indexed = []
    for row in local:
        prior = source.get(task_key(row))
        if not prior or not prior.get("evidence_index_ref") or prior["status"] not in VERIFIED_SOURCE_RESULTS:
            continue
        _require(prior["evidence_sha256"] == row["evidence_sha256"] and prior["evidence_sha256"],
                 "QUOTE_VERSION_CHANGED")
        indexed.append(prior)
    if indexed:
        # 只读已有批次的授权、用途、有效期和版本。不调用 enroll，也不借其他日的签收补齐。
        verify(state, indexed)
    return dict(expected=len(market), local=len(local), verified=len(indexed),
                missing=sorted(expected - {r["field"] for r in indexed}))


def _rating(stage, scope, cutoff, packet):
    from app.services.fund_008888_round_rating import _calculate
    from app.services.fund_ready_account import AccountReaders

    computed = _calculate(scope, cutoff, AccountReaders(stage).rating_options(scope))
    _require(dict(computed, read_back=True) == packet["rating"]
             and packet["model"]["rating"]["score"] == computed["score"]
             and computed["formal"] is False and computed["published"] is False, "RATING_REPLAY_CHANGED")
    return dict(kind=computed["kind"], score=computed["score"], pending=computed["pending"])


def _ledger(stage, state, packet, cutoff, rows, symbols):
    from app.services.fund_008888_auto_receipts import summary
    from app.services.fund_daily_handoff import receipt_id
    from app.services.fund_ready_account import AccountReaders

    # 正式月评签收复核原评分来源；这份历史评分不能用来填本轮业务评分。
    prior = AccountReaders(stage).references(scope_of(state)).get("rating")
    _require(prior and prior["read_back"] is True, "RATING_REFERENCE_MISSING")
    checks = check_ledger(stage, state, CODE, cutoff, {"ratings": {"readback": [prior["value"]]}},
                          company_symbols=symbols)
    receipt = packet["initialization"]["auto_review"]
    _require(receipt["checks_passed"] is True and receipt["published"] is False
             and checks["local_receipts"] == summary(rows) == receipt["counts"]
             and receipt["fields"] == {r["field"]: r["status"] for r in rows}
             and checks["critical_pending"] == receipt["critical_pending"], "STAGED_RECEIPTS_CHANGED")
    # 以实际材料计算交接摘要。离线交接不伪造 dispatch、accept 或工单编号。
    handoff = dict(identity=identity(state), fund_code=CODE, items=rows)
    restored = _read(stage, f"supplement-funds/{CODE}.json")
    _require(restored["items"] == rows and all(restored[k] == identity(state)[k] for k in ("job_id", "window", "day"))
             and restored["fund_code"] == CODE, "HANDOFF_CHANGED")
    return checks, receipt_id(handoff)


def _strict_review(outputs, state, cutoff, ledger, review, *, evidence=None):
    """只从本次演练的严格审阅目录重建可发布包。没有逐期输入和引用时不生成占位记录。"""
    from app.services.fund_f03_impact import readback
    from app.services.prediction_review_v2_publication import prepare_trial_release

    trials = list((outputs / "analysis" / CODE).glob("*/trial/manifest.json"))
    _require(len(trials) == 1 and trials[0] == trials[0].resolve(), "STRICT_REVIEW_REQUIRED")
    trial = trials[0].parent
    _require(evidence is not None and trial.is_relative_to(PROJECT / ".local-runs")
             and trial.parent.parent == outputs / "analysis" / CODE, "STRICT_REVIEW_PATH")
    prepared = prepare_trial_release(trial)
    archive = prepared["archive"]
    # 原件允许只读复用，逐期判断和评估结果必须由这一次产生，不能指回旧目录。
    started = datetime.fromisoformat(_read(outputs, "input.json")["started_at"])
    captured = datetime.fromisoformat(archive["manifest"]["captured_at"])
    _require(started <= captured <= datetime.fromisoformat(archive["summary"]["checked_at"])
             and all(captured <= datetime.fromisoformat(c["analysis"]["evaluated_at"])
                     for c in archive["cases"]), "STRICT_REVIEW_TIME")
    for item in archive["summary"]["results"]:
        path = Path(item["result_path"])
        _require(path == path.resolve() and path.parent == trial / "results" / CODE / item["horizon"]
                 and item["horizon"] in PERIODS, "STRICT_REVIEW_PATH")
    _require(set(prepared["views"]) == {CODE} and digest(archive) == prepared["contentHash"]
             and archive["owner_audit"]["owner_hash"] == identity(state)["owner_hash"], "STRICT_ARCHIVE_CHANGED")
    before_adoption(evidence, state, prepared)
    frozen = json.loads(archive["source_packets"][CODE]["canonical_json"])
    data, cases = frozen["data"], archive["cases"]
    _require(data["batch_id"] == identity(state)["job_id"]
             and data["f03_research"]["binding"] == digest(scope_of(state).keys()), "STRICT_BATCH_CHANGED")
    _check_release(state, CODE, cutoff, frozen, cases)
    analysis = readback_analysis(data, cases, ledger)
    _require({h: v["decision"] for h, v in analysis["periods"].items()} ==
             {r["horizon"]: r["direction"] for r in review["result"]["periods"]}, "STRICT_DIRECTION_CHANGED")
    analysis["f03"] = readback(data, cases, job_id=data["batch_id"])
    return prepared, analysis


def _verify(stage, state, cutoff, prepared, analysis, business, ledger, rating_trial=None, review=None):
    """复验隔离发布的真实读回。仅预览、缺报告、旧编号和未验证的交易条件均不通过。"""
    from app.services.fund_f03_impact import verify_execution, verify_rating
    from app.services.prediction_review_v2_publication import public_view

    delivered = business_result(business, state, CODE)
    _require(all(delivered[k] for k in ("receipt_bound", "reviews_saved", "rating_delivered",
                                       "predictions_delivered", "advice_delivered")), "BUSINESS_INCOMPLETE")
    release_id = _release_id(business["periods"], CODE)
    live = _read(stage, "commander-live-check.json")
    quality = live["daily_quality"]
    _require(live["commander_identity"] == identity(state) and live["holdings_results_verified"] is True
             and live["original_storage"]["status"] == "PASSED" and quality["ledger"] == ledger
             and quality["release"]["release_id"] == release_id, "VERIFY_READBACK")
    rating_row, = business["ratings"]["readback"]
    rating = rating_breakdown(CODE, rating_row, day=cutoff.date())
    if rating_trial is not None:
        _require(rating["kind"] == rating_trial["kind"] and rating_row["score"] == rating_trial["score"],
                 "RATING_READBACK_CHANGED")
    verify_rating(rating, analysis["f03"])
    verify_execution(business["advice"]["f03_execution"], digest(scope_of(state).keys()), CODE, cutoff,
                     analysis["f03"])
    advice, = live["advice_readback"]
    item, = business["advice"]["items"]
    if review is not None:
        _require(item["decision"] == review["result"]["advice"]["decision"], "ADVICE_DECISION_CHANGED")
    _require(advice["report_id"] == item["report_id"] and advice["fund_code"] == CODE
             and advice["company_release_id"] == release_id and datetime.fromisoformat(advice["company_source_cutoff"])
             == cutoff and all(advice.get(k) is True for k in ("read_back", "inputs_current", "advice_body_current",
                                                               "announcement_evidence_current")), "ADVICE_READBACK")
    release = quality["release"]
    at = datetime.fromisoformat(release["binding"]["adopted_at"])
    view = public_view(prepared["views"][CODE], at, clock=at)
    _require(release["analysis"] == analysis and quality["rating"] == rating
             and release["binding"] == release_binding(state, business, release_id, view, at, analysis)
             and quality_passed(state, quality), "QUALITY_READBACK")
    return live


def _finish(stage, state, live):
    from app.services.fund_daily_stop_receipt import TTL

    # run.json 是入场时已封存的只读输入。演练不能为验收把它由 READY 改成 CLOSED。
    # 重验本次隔离目录的实际结束事件、最终快照与独立核查，不读取历史任务的结束状态。
    control = _read(stage, "commander.json")
    snapshot = _read(stage, "commander-next.json")
    verified, ended = (datetime.fromisoformat(data["checked_at"]) for data in (live, snapshot))
    _require(control["identity"] == snapshot["identity"] == identity(state)
             and control["status"] == snapshot["status"] == "SUCCEEDED"
             and not any(control.get(k) for k in ("work_orders", "pending_receipts", "assignments"))
             and control["events"][-1]["action"] == "FINISH" and snapshot["can_finish"] is True
             and snapshot["live_verified"] is True and snapshot["daily_quality"] == live["daily_quality"]
             and snapshot["original_storage"]["status"] == "PASSED" and len(snapshot["funds"]) == 1
             and snapshot["funds"][0]["fund_code"] == CODE and snapshot["funds"][0]["action"] == "COMPLETE"
             and live["commander_fingerprint"] and snapshot["verification_fingerprint"] == live["commander_fingerprint"]
             and snapshot["checked_at"] == control["events"][-1]["at"]
             and verified <= ended < datetime.fromisoformat(state["window"]["deadline_at"])
             and ended - verified <= TTL, "FINISH_READBACK")
    return True


def _original_release(release_id, prepared, state, cutoff):
    """历史对照只按这次发布的编号读取。今日最新发布即使方向一样，也不能替代原始归档。"""
    from sqlalchemy import text

    from app.db.session import get_engine
    from app.services.prediction_release_evidence import ReleaseEvidence
    from app.services.prediction_review_v2_publication import public_view

    with get_engine().connect() as connection:
        connection.execute(text("SET TRANSACTION READ ONLY"))
        stored = connection.execute(text("""
            SELECT release_id, archive, adopted_at, content_hash, views -> CAST(:code AS text) AS view
            FROM prediction_review_v2_release
            WHERE release_id = CAST(:release AS uuid) AND views ? :code
        """), {"code": CODE, "release": release_id}).mappings().first()
        _require(stored and str(stored["release_id"]) == release_id, "HISTORY_RELEASE_MISSING")
        archive = ReleaseEvidence(connection).read_archive(stored["archive"])
    original = prepared["archive"]
    _require(archive["publication_type"] == "STRICT_V2_TRIAL"
             and digest(archive) == stored["content_hash"]
             and archive["owner_audit"]["owner_hash"] == identity(state)["owner_hash"]
             and all(archive[k] == original[k] for k in ("source_packets", "cases", "manifest", "policy_hash"))
             and stored["view"] == prepared["views"][CODE], "HISTORY_RELEASE_CHANGED")
    packet = json.loads(archive["source_packets"][CODE]["canonical_json"])
    packet["published_view"] = public_view(stored["view"], stored["adopted_at"], clock=stored["adopted_at"])
    _check_release(state, CODE, cutoff, packet, archive["cases"])
    return packet["published_view"], stored["adopted_at"]


def _original_trial(directory, state, trial, business):
    """逐份重读旧轮冻结材料，结果仅说明该版本当时走到了哪一步。"""
    from app.services.daily_shared_freeze import verify_saved
    from app.services.fund_f03_impact import readback
    from app.services.prediction_review_v2_publication import prepare_trial_release
    from app.services.prediction_trial_v2 import checked_input

    scope = scope_of(state)
    cutoff = datetime.fromisoformat(scope.cutoff)
    binding = identity(state)
    steps = ("freeze", "review", "release", "verify", "finish")
    result = dict.fromkeys(steps, "NOT_REACHED")
    current = "freeze"
    try:
        _require(trial.resolve() == trial and trial.parent.parent == directory / "analysis" / CODE
                 and trial.name == "trial", "HISTORY_TRIAL_PATH")
        sources = trial.parent / "sources"
        frozen = _read(sources, "freeze-summary.json")
        _require(frozen["frozen_count"] == 1 and frozen["owner_hash"] == scope.owner_hash
                 and frozen["window"] == state["window"]
                 and len(frozen["funds"]) == 1 and frozen["funds"][0]["fund_code"] == CODE, "HISTORY_FREEZE_SCOPE")
        verify_saved(frozen, sources, code=CODE, owner_hash=scope.owner_hash)
        manifest = _read(trial, "manifest.json")
        entry, = manifest["selection"]
        _require(manifest["inventory"]["owner_hash"] == scope.owner_hash and entry["fund_code"] == CODE,
                 "HISTORY_OWNER")
        packet, data = checked_input(trial, entry)
        _require(set(packet["periods"]) == set(PERIODS) and data["fund_code"] == CODE
                 and data["batch_id"] == binding["job_id"] and data["f03_research"]["binding"] == digest(scope.keys())
                 and (data.get("planning_window") or data["window"]) == state["window"]
                 and datetime.fromisoformat(data["information_cutoff"]) == cutoff, "HISTORY_INPUT_SCOPE")
        result.update(freeze="CHECKED", input_hash=digest(packet))
        current = "review"
        # 只核对原批对该基金确认过的归属，不因今天持仓变化替换当日范围。
        if not (trial / "summaries").is_dir():
            return result
        prepared = prepare_trial_release(trial, holdings=dict(owner_hash=scope.owner_hash, scope=[CODE]))
        before_adoption(directory, state, prepared)
        archive = prepared["archive"]
        _require(set(prepared["views"]) == {CODE} and digest(archive) == prepared["contentHash"]
                 and json.loads(archive["source_packets"][CODE]["canonical_json"]) == {"packet": packet, "data": data},
                 "HISTORY_TRIAL_CHANGED")
        cases = archive["cases"]
        result.update(review="CHECKED", directions={c["case"]["horizon"]: c["case"]["decision"] for c in cases})
        if not business:
            return result
        current = "release"
        _require(business["identity"] == binding and business["fund_code"] == CODE
                 and not business.get("inputs_changed"), "HISTORY_BUSINESS_SCOPE")
        if not any(p.get("record_ids") for p in business["periods"]):
            return result
        release_id = _release_id(business["periods"], CODE)
        view, at = _original_release(release_id, prepared, state, cutoff)
        result.update(release="CHECKED", release_hash=digest(release_id))
        current = "verify"
        if not (directory / "commander-live-check.json").is_file():
            return result
        live = _read(directory, "commander-live-check.json")
        stored = live["daily_quality"]
        symbols = [r["security"] for r in _read(directory, "fund-profiles.json")[CODE]["market_portfolio"]["watch"]]
        ledger = check_ledger(directory, state, CODE, cutoff, business, company_symbols=symbols)
        analysis = readback_analysis(data, cases, ledger)
        analysis["f03"] = readback(data, cases, job_id=data["batch_id"])
        from app.services.fund_daily_advice import read_saved_advice

        # 仅从业务库读取原编号正文。今天的持仓适用性与当时的可执行性不是同一个结论。
        advice, = read_saved_advice(state["owner_user_id"], business["advice"], announcement_date=binding["day"])
        _require(advice["read_back"] is True and advice["company_release_id"] == release_id
                 and advice["fund_code"] == CODE and datetime.fromisoformat(advice["company_source_cutoff"]) == cutoff
                 and _verify(directory, state, cutoff, prepared, analysis, business, ledger) == live
                 and stored["release"]["binding"] == release_binding(state, business, release_id, view, at, analysis),
                 "HISTORY_VERIFY_CHANGED")
        result["verify"] = "CHECKED"
        current = "finish"
        if state.get("status") == "CLOSED" and state.get("commander_status") == "SUCCEEDED":
            _finish(directory, state, live)
            result["finish"] = "CHECKED"
    except (*_INVALID, FileNotFoundError) as exc:
        reason = str(exc) if isinstance(exc, ValueError) else ""
        result[current] = "UNVERIFIED"
        result["reason"] = reason if re.fullmatch(r"[A-Z][A-Z0-9_:,.]{2,120}", reason) else "HISTORY_" + current.upper()
    return result


def _comparison(directory, state):
    """没有冻结包就不新增对照结论。旧轮的任何状态都不计入本次演练。"""
    base = directory / "analysis" / CODE
    if not base.is_dir() or base.resolve() != base:
        return None
    trials = sorted(path.parent for path in base.glob("*/trial/manifest.json") if path.resolve() == path)
    if not trials:
        return None
    name = f"fund-business/{CODE}/business-status.json"
    try:
        business = _read(directory, name) if (directory / name).is_file() else None
    except (*_INVALID, FileNotFoundError):
        return dict(scope="ORIGINAL_BATCH_ONLY", counts_for_rehearsal=False, reason="HISTORY_BUSINESS_UNREADABLE")
    return dict(scope="ORIGINAL_BATCH_ONLY", counts_for_rehearsal=False,
                trials=[_original_trial(directory, state, trial, business) for trial in trials])


def assess(directory, state, packet, review, account, *, staged_directory=None):
    """不调用正式写入、签收或结束命令。独立检查继续，缺前置证据的下游步骤标作未到达。"""
    stages = ("binding", "account", "periods", "rating", "handoff", "quotes", "freeze", "release", "verify", "finish")
    checks, blockers = {}, []

    def record(name, reason=None, **facts):
        checks[name] = dict(status="BLOCKED" if reason else "PASSED", passed=not reason, **facts)
        if reason:
            checks[name]["reason"] = reason
            blockers.append(reason)

    def attempt(name, fn):
        try:
            return fn()
        except _INVALID as error:
            # 异常正文可能包含账户、原文或连接信息。只允许内部原因码。
            reason = str(error) if isinstance(error, ValueError) else ""
            if not re.fullmatch(r"[A-Z][A-Z_0-9]{2,80}(:[a-zA-Z0-9_,:.]{1,768})?", reason):
                reason = name.upper() + "_INVALID"
            record(name, reason)
        except FileNotFoundError:
            record(name, name.upper() + "_FILE_MISSING")
        return None

    def report():
        skipped = [name for name in stages if name not in checks]
        for name in skipped:
            checks[name] = dict(status="NOT_REACHED", passed=False)
        return dict(passed=not blockers and not skipped, blockers=blockers, checks=checks, not_reached=skipped,
                    formal=False, published=False, accepted=False, eligible_for_accuracy=False)

    directory = Path(directory)
    stage = Path(staged_directory) if staged_directory is not None else None
    bound = attempt("binding", lambda: _binding(directory, state, packet, review, stage))
    if not bound:
        return report()
    scope, cutoff, staged = bound
    record("binding", cutoff=scope.cutoff, batch_hash=digest(scope.keys()))
    if comparison := _comparison(directory, state):
        checks["binding"]["historical_comparison"] = comparison
    verified = isinstance(account, dict) and account.get("verified") is True and account.get("missing") == []
    record("account", None if verified else "ACCOUNT_CONDITIONS_REQUIRED",
           missing=account.get("missing", []) if isinstance(account, dict) else [])
    periods = attempt("periods", lambda: _periods(review, packet["model"]))
    if periods:
        issues = [f"{name.upper()}:{','.join(periods[name])}" for name in ("incomplete", "unresolved", "flip_risk")
                  if periods[name]]
        record("periods", issues[0] if issues else None, **periods)
        blockers.extend(issues[1:])
    if not staged:
        record("handoff", "STAGED_EVIDENCE_REQUIRED")
        return report()
    rating = attempt("rating", lambda: _rating(stage, scope, cutoff, packet))
    if rating:
        record("rating", **rating)
    bundle = attempt("handoff", lambda: (
        _read(stage, f"supplement-funds/{CODE}.json")["items"],
        [row["security"] for row in _read(stage, "fund-profiles.json")[CODE]["market_portfolio"]["watch"]]))
    if not bundle:
        return report()
    rows, symbols = bundle
    handoff = attempt("handoff", lambda: _ledger(stage, staged, packet, cutoff, rows, symbols))
    if handoff:
        ledger, fingerprint = handoff
        record("handoff", digest=fingerprint, counts=ledger["local_receipts"],
               critical_pending=ledger["critical_pending"], formal_dispatch=False)
    quotes = attempt("quotes", lambda: _quotes(state, rows, symbols, directory))
    if quotes:
        record("quotes", "QUOTE_AUTHORIZATION_REQUIRED" if quotes["missing"] else None, **quotes)
    if not handoff or not checks["quotes"]["passed"]:
        return report()
    if not checks["periods"]["passed"]:
        return report()
    from app.services.fund_008888_round_trial import folder

    # 原件暂存区在工作区根目录。严格审阅、发布和结束读回都限定在本次工程内的输出目录。
    outputs = folder(packet["trial"], cutoff.date().isoformat())
    frozen = attempt("freeze", lambda: _strict_review(outputs, staged, cutoff, ledger, review, evidence=stage))
    if not frozen:
        return report()
    prepared, analysis = frozen
    record("freeze", archive_hash=prepared["contentHash"])
    business = attempt("release", lambda: _read(outputs, f"fund-business/{CODE}/business-status.json"))
    if business is None:
        return report()
    release = attempt("release", lambda: _release_id(business["periods"], CODE))
    if not release:
        return report()
    record("release", release_hash=digest(release))
    if not verified or not rating:
        return report()
    live = attempt("verify", lambda: _verify(outputs, staged, cutoff, prepared, analysis, business, ledger, rating,
                                             review))
    if live:
        record("verify")
        if attempt("finish", lambda: _finish(outputs, staged, live)):
            record("finish")
    return report()
