"""008888 新演练后半程。业务结果保存在本次隔离库，任何返回值均不代表线上派发或发布。"""

import re
import sqlite3
from datetime import datetime, timedelta
from pathlib import Path

from sqlalchemy.exc import SQLAlchemyError

from app.commands.fund_daily_commander import verify_announcement_readback, verify_readback
from app.services import daily_shared_inputs as shared
from app.services import fund_008888_sandbox_http as transport
from app.services import fund_008888_sandbox_release_advice as advice_service
from app.services import fund_008888_sandbox_release_store as release
from app.services.direction_1d_protocol import digest
from app.services.fund_008888_rehearsal_acceptance import _finish
from app.services.fund_008888_sandbox_identity import CODE, bound, require
from app.services.fund_008888_sandbox_prepare_deferred import verify as verify_deferred
from app.services.fund_008888_sandbox_release_runtime import render
from app.services.fund_daily_commander import Commander, business_result
from app.services.fund_daily_originals import audit_supplement_originals
from app.services.fund_daily_quality_readback import quality_passed, verify_quality
from app.services.fund_exposure_common import now, read, save
from app.services.fund_f03_preparation import scope_of
from app.services.fund_f04_release import _compare
from app.services.simulation_recovery import check_storage

STAGES = ("rating", "publication", "advice", "page", "business", "verify", "finish")
RECEIPTS = ("commander.json", "commander-next.json", "commander-live-check.json",
            "fund-business/008888/business-status.json", "isolated-advice.html")
ERRORS = (ValueError, TypeError, KeyError, IndexError, RuntimeError, AttributeError, FileNotFoundError,
          FileExistsError, ArithmeticError, sqlite3.Error, SQLAlchemyError)


def _local(batch, relative):
    path = batch / relative
    require(path.resolve() == path and path.is_relative_to(batch)
            and (not path.exists() or path.stat().st_nlink == 1), "DELIVERY_PATH")
    return path


def _receipt_hashes(batch):
    hashes = {}
    for name in RECEIPTS:
        path = _local(batch, name)
        if path.is_file():
            hashes[name] = digest(path.read_bytes().decode("utf8") if name.endswith(".html") else read(path))
    return hashes


class _IsolatedCommander(Commander):
    """只允许本次目录的验收与结束。演练没有定时派工票，受本次起点和原预测窗口双重限制。"""

    def __init__(self, batch, state, clock, guard):
        self.guard = guard
        bound(batch, state)
        super().__init__(batch, dict(state), clock())

    def _check_budget(self):
        self.guard()
        bound(self.directory, self.state)

    def change(self, action, **kwargs):
        require(action in {"accept", "finish"} and not self.control.get("assignments")
                and not self.control.get("work_orders") and not self.control.get("pending_receipts"), "DISPATCH")
        return super().change(action, **kwargs)


def _page(store, report, cutoff, clock):
    batch = store.batch
    first = render(batch, report, cutoff)
    path = _local(batch, "isolated-advice.html")
    with path.open("x", encoding="utf-8", newline="") as handle:
        handle.write(first)
    reopened, _ = advice_service.read_advice(store, clock)
    require(report == reopened, "REOPEN_REPORT")
    second = render(batch, reopened, cutoff)
    require(first == path.read_bytes().decode("utf8") == second, "REOPEN_PAGE")
    return dict(renderer="VUE_SSR", component="HoldingAdviceDetails.vue", renders=2, same_content=True,
                live_browser=False, html_hash=digest(second), companies=len(report["adviceBrief"]["companies"]))


def _verify(store, business, forecast, clock, guard, problems):
    batch, state = store.batch, store.state
    guard()
    _IsolatedCommander(batch, state, clock, guard).change("accept", code=CODE)
    command = _IsolatedCommander(batch, state, clock, guard)
    persisted = command.business(CODE)
    require(persisted == business, "BUSINESS_CHANGED")
    original = audit_supplement_originals(batch)
    report, execution = advice_service.read_advice(store, clock)
    item, = persisted["advice"]["items"]
    require(execution == persisted["advice"]["f03_execution"] and report["reportId"] == item["report_id"]
            and store.load("rating")["rating"] == report["ratingSnapshot"]
            and store.load("presentation") == forecast, "DELIVERY_BROKEN")

    def reader(code, expected_id):
        return release.read_release(store, code, expected_id, clock)

    quality = verify_quality(batch, state, persisted, [item], release_reader=reader)
    guard()
    problems.extend(quality["issues"])
    if original["status"] != "PASSED":
        problems.append("FRESH_ORIGINAL_STORAGE_" + original["status"])
    checks = quality_passed(state, quality)
    compare = None
    if checks:
        compare = _compare(state, persisted, report, forecast, quality, checked_at=clock())
    elif not quality["issues"]:
        problems.append("FRESH_QUALITY_RECEIPT")
    delivered = business_result(persisted, state, CODE)
    live = dict(checked_at=clock().isoformat(), issues=list(problems), daily_quality=quality,
                advice_readback=[item], sandbox_008888="FRESH_V1", formal=False)
    day = scope_of(state).cutoff[:10]
    if day >= "2026-12-24":
        transport.verify(store, store.load("advice")["reads"], clock)
        verify_announcement_readback(batch, state, [item], live, CODE, day, clock=clock)
        problems[:] = live["issues"]
        guard()
    verify_readback(command, live, [CODE], {CODE: delivered}, checks and not problems, original, quality=quality)
    live["status"] = "SUCCEEDED" if live["holdings_results_verified"] else "INCOMPLETE"
    path = _local(batch, "commander-live-check.json")
    save(path, live, share_materials=False)
    require(read(path) == live, "VERIFY_RECEIPT")
    snapshot = _IsolatedCommander(batch, state, clock, guard).snapshot(original_storage=original)
    return live, snapshot, compare


def _run(batch, state, trial_directory, account, rating, advice, clock, guard, result, resume=None):
    stages, problems = result["steps"], result["blockers"]

    def begin(name):
        stages[name] = dict(status="RUNNING")
        guard()
        bound(batch, state)

    def done(name, **details):
        stages[name] = dict(status="PASSED", **details)

    begin("rating")
    check_storage()
    for filename in (RECEIPTS if resume else (*RECEIPTS, "isolated-delivery.sqlite3")):
        require(not _local(batch, filename).exists(), "DELIVERY_EXISTS")
    for folder in (batch / "versions", batch.parent / "versions", batch / "objects"):
        require(folder == folder.resolve(), "DELIVERY_LINK")
    if resume:
        result["recovered_from"] = digest(resume)
    store = release.Storage(batch, state, expected=resume["store_hashes"] if resume else None)
    result["store_hashes"] = store.hashes
    rated = release.publish_rating(store, rating, clock)
    done("rating", rating_ref=rated["ratingRef"], score=rated.get("score"), month=rated["asOfDate"])
    begin("publication")
    release_id, periods, view, cases = release.publish(store, trial_directory, clock)
    done("publication", release_id=release_id, periods=periods, storage="ISOLATED_SQLITE", published_online=False)
    unavailable = [r["horizon"] for r in periods if not r["direction_available"]]
    if unavailable:
        problems.append("DAILY_RELEASE_DIRECTION_UNAVAILABLE:" + ",".join(unavailable))
    begin("advice")
    forecast = advice_service.forecast(batch, state, release_id, view, cases, advice)
    if resume:
        require(all(stages[k] == resume["steps"][k] for k in ("rating", "publication"))
                and set(store.hashes) == {"rating", "forecast", "presentation"}
                and store.load("presentation") == forecast, "RECOVERY_REPLAY")
        store.allow_advice = True
    else:
        forecast = store.insert("presentation", forecast)
    transport.publish_evidence(store, periods, clock, guard)
    report, execution = advice_service.advise(store, forecast, rated, account, clock)
    reference = store.load("advice")["reference_terms"]
    result["account"] = dict(status=execution["status"], missing=execution.get("missing", []),
                             reference_terms=bool(reference), execution_approved=False,
                             reference_missing=(reference or {}).get("missing", []))
    if execution["status"] not in {"VERIFIED", "ESTIMATED"}:
        problems.append("FRESH_ACCOUNT_PENDING:" + ",".join(execution.get("missing", ["advice_conditions"])))
    require(report["decision"] in {"HOLD", "REDUCE", "AVOID"} and report["adviceState"] in {"READY", "QUALIFIED"}
            and report["generationStatus"] == "SUCCEEDED", "ADVICE_UNAVAILABLE")
    done("advice", decision=report["decision"], advice_state=report["adviceState"], report_id=report["reportId"],
         reference_only=execution["status"] != "VERIFIED" or report["adviceState"] == "QUALIFIED",
         strategy=report["strategyVersion"], missing=report["missingOptionalFactors"],
         overlap=report["diagnosisSnapshot"]["observedOverlap"],
         conditions=report["reassessmentConditions"])
    begin("page")
    cutoff = datetime.fromisoformat(scope_of(state).cutoff)
    done("page", **_page(store, report, cutoff, clock))
    begin("business")
    business = advice_service.business(state, periods, rated, report, execution, release_id)
    path = _local(batch, "fund-business/008888/business-status.json")
    save(path, business, share_materials=False)
    require(read(path) == business, "BUSINESS_READBACK")
    delivered = business_result(read(path), state, CODE)
    deferred = verify_deferred(batch, state, report=report, business=business, forecast=forecast, page=stages["page"])
    done("business", deferred=deferred, **delivered)
    if not all(delivered[key] for key in ("receipt_bound", "reviews_saved", "rating_delivered",
                                           "predictions_delivered", "advice_delivered")):
        stages["business"]["status"] = "BLOCKED"
        problems.append("FRESH_BUSINESS_INCOMPLETE")
    begin("verify")
    live, snapshot, compare = _verify(store, business, forecast, clock, guard, problems)
    stages["verify"] = dict(status="PASSED" if snapshot["live_verified"] else "BLOCKED",
                            quality=live["daily_quality"]["passed"], issues=live["issues"],
                            originals=live["original_storage"]["status"], comparison=compare)
    if not snapshot["can_finish"] or problems:
        problems.append("FRESH_FINISH_" + snapshot["status"])
        return
    begin("finish")
    closed = _IsolatedCommander(batch, state, clock, guard).change("finish")
    require(closed["status"] == "SUCCEEDED" and read(batch / "run.json")["status"] == "CLOSED"
            and _finish(batch, state, live), "FINISH_READBACK")
    done("finish", commander=closed["status"], read_back=True)


def execute(batch, state, trial_directory, *, account=None, rating=None, advice=None, clock=now, guard=None,
            resume=None):
    """一次性执行。上游缺件、过期、错批或本次重复执行均不得挪用既有发布或给出通过。"""
    batch = Path(batch)
    result = dict(formal=False, published=False, execution_approved=False, passed=False,
                  steps={name: {"status": "NOT_REACHED"} for name in STAGES}, blockers=[])

    def check():
        if guard is not None:
            guard()
        started = datetime.fromisoformat(state["created_at"])
        deadline = min(started + timedelta(minutes=120), datetime.fromisoformat(state["window"]["deadline_at"]))
        require(started <= clock() < deadline, "DELIVERY_DEADLINE")

    try:
        bound(batch, state)
        check()
        require((batch / "objects").resolve() == batch / "objects", "DELIVERY_LINK")
        with shared.isolated_directory(batch / "objects"):
            if resume is not None:
                from app.services.fund_008888_sandbox_recovery import prior

                root = batch.parent
                require(resume == prior(root, read(root / "start.json"), read(root / "prepared.json"), None)
                        and not (root / "delivery-after-advice.json").exists(), "RECOVERY_SCOPE")
            _run(batch, state, trial_directory, account, rating, advice, clock, check, result, resume)
    except ERRORS as error:
        stage = next((key for key, item in result["steps"].items() if item["status"] == "RUNNING"), None)
        reason = str(error)
        if not re.fullmatch(r"[A-Z][A-Z0-9_]+(:[a-zA-Z0-9_,:.]+)?", reason):
            reason = "FRESH_" + (stage or "SCOPE").upper() + "_" + type(error).__name__.upper()
        if stage:
            result["steps"][stage] = dict(status="BLOCKED", issue=reason)
        result["blockers"].append(reason)
    result["blockers"] = list(dict.fromkeys(result["blockers"]))
    result["passed"] = not result["blockers"] and result["steps"]["finish"]["status"] == "PASSED"
    if "store_hashes" in result:
        result["receipt_hashes"] = _receipt_hashes(batch)
        result["binding_hash"] = digest([state, result])
    return result


def _recheck(batch, state, trial, expected, account, advice, clock):
    recorded = dict(expected)
    proof = recorded.pop("binding_hash")
    require(proof == digest([state, recorded]) and recorded["formal"] is False
            and recorded["published"] is False and recorded["execution_approved"] is False, "OUTCOME_CHANGED")
    current = bound(batch)
    if expected["passed"]:
        require(current == dict(state, status="CLOSED", commander_status="SUCCEEDED"), "CLOSED_BATCH_CHANGED")
    else:
        require(current == state and current["status"] != "CLOSED", "OPEN_BATCH_CHANGED")
    require(_receipt_hashes(batch) == expected["receipt_hashes"], "RECEIPTS_CHANGED")
    store = release.Storage(batch, current, expected=expected["store_hashes"])
    for kind in store.hashes:
        store.load(kind)
    stages = expected["steps"]
    finished = {k for k in STAGES if stages[k]["status"] == "PASSED"}
    require(expected["passed"] is (len(finished) == len(STAGES) and not expected["blockers"]), "PASS_CHANGED")
    if "rating" not in finished:
        return
    rating = release.publish_rating(store, None, clock)
    require(rating["ratingRef"] == stages["rating"]["rating_ref"]
            and rating.get("score") == stages["rating"]["score"],
            "RATING_CHANGED")
    if "publication" not in finished:
        return
    identifier, periods, view, cases = release.publish(store, trial, clock)
    require(periods == stages["publication"]["periods"] and identifier == stages["publication"]["release_id"],
            "RELEASE_CHANGED")
    if "advice" not in finished:
        return
    report, execution = advice_service.read_advice(store, clock)
    presentation = store.load("presentation")
    layout = presentation["adviceEvidence"].get("companyLayout", 1)
    forecast = advice_service.forecast(batch, current, identifier, view, cases, advice, layout=layout)
    detail = stages["advice"]
    require(presentation == forecast and detail["decision"] == report["decision"]
            and detail["advice_state"] == report["adviceState"] and detail["report_id"] == report["reportId"]
            and detail["conditions"] == report["reassessmentConditions"]
            and detail["missing"] == report["missingOptionalFactors"]
            and expected["account"]["status"] == execution["status"], "ADVICE_CHANGED")
    if execution["status"] != "VERIFIED":
        require((not expected["passed"] or execution["status"] == "ESTIMATED") and detail["reference_only"]
                and store.load("advice")["reference_terms"] == advice_service._terms(batch, current, account),
                "REFERENCE_CHANGED")
    if "page" not in finished:
        return
    cutoff = datetime.fromisoformat(scope_of(current).cutoff)
    page = render(batch, report, cutoff, read_only=True)
    require(digest(page) == stages["page"]["html_hash"] == expected["receipt_hashes"]["isolated-advice.html"],
            "REOPEN_PAGE")
    if stages["verify"]["status"] == "NOT_REACHED":
        return
    business = advice_service.business(current, periods, rating, report, execution, identifier)
    require(read(batch / "fund-business/008888/business-status.json") == business, "BUSINESS_CHANGED")
    deferred = verify_deferred(batch, current, report=report, business=business, forecast=forecast, page=stages["page"])
    require(deferred == stages["business"]["deferred"], "DEFERRED_CHANGED")
    if "commander-live-check.json" not in expected["receipt_hashes"]:
        require(not expected["passed"], "VERIFY_MISSING")
        return

    def reader(code, release_id):
        return release.read_release(store, code, release_id, clock)

    quality = verify_quality(batch, current, business, business["advice"]["items"], release_reader=reader)
    live = read(batch / "commander-live-check.json")
    day = scope_of(current).cutoff[:10]
    if day >= "2026-12-24":
        transport.verify(store, store.load("advice")["reads"], clock)
        checked = datetime.fromisoformat(live["announcement_review"].get("checked_at", live["checked_at"]))
        replay = {"issues": []}
        ok = verify_announcement_readback(
            batch, current, business["advice"]["items"], replay, CODE, day, clock=lambda: checked)
        require(all(live[k] == replay[k] for k in ("announcement_review", "announcement_check", "advice_body_verified"))
                and (ok or not expected["passed"]), "ANNOUNCEMENTS_CHANGED")
    snapshot = Commander(batch, current, clock()).snapshot(check_originals=True)
    require(live["daily_quality"] == quality and live["commander_identity"] == snapshot["identity"]
            and live["commander_fingerprint"] == snapshot["verification_fingerprint"]
            and live["original_storage"]["status"] == snapshot["original_storage"]["status"]
            and snapshot["live_verified"] == ("verify" in finished), "QUALITY_CHANGED")
    if expected["passed"]:
        require(quality_passed(current, quality) and snapshot["can_finish"]
                and _compare(current, business, report, forecast, quality, checked_at=clock())
                == stages["verify"]["comparison"] and _finish(batch, current, live), "FINISH_CHANGED")


def verify(batch, state, trial_directory, *, expected, account=None, advice=None, clock=now):
    """只读复核执行回执。read_back 表示结果和原件仍相符，不能据此认定业务已通过。"""
    batch = Path(batch)
    try:
        bound(batch)
        with shared.isolated_directory(batch / "objects"):
            _recheck(batch, state, trial_directory, expected, account, advice, clock)
        return dict(expected, read_back=True)
    except ERRORS as error:
        reason = str(error)
        if not re.fullmatch(r"[A-Z][A-Z0-9_]+(:[a-zA-Z0-9_,:.]+)?", reason):
            reason = "FRESH_RECHECK_" + type(error).__name__.upper()
        return dict(formal=False, published=False, execution_approved=False, passed=False, read_back=False,
                    blockers=[reason], steps={name: {"status": "NOT_REACHED"} for name in STAGES})
