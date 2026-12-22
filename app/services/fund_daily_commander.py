"""总指挥的持久派工与结束门控；状态来自正式回执，不用聊天自述代替验收。"""

from collections import Counter
from datetime import datetime
from decimal import Decimal
from functools import lru_cache
from hashlib import sha256
from pathlib import Path

from app.services.direction_1d_protocol import digest
from app.services.fund_daily_originals import audit_supplement_originals
from app.services.fund_daily_prediction import supplement_run_id
from app.services.fund_daily_quality import quality_code, rating_breakdown
from app.services.fund_daily_supplement_history import save_listing
from app.services.fund_exposure_common import read
from app.services.fund_materials_store import versioned_save
from app.services.prediction_window_v2 import is_midnight

HORIZONS = {"T1", "T5_V1", "T20_V1", "M6_V1"}


def publish_material_rows(directory, state, catalog, rows, *, preserve_status=False):
    """一次锁内统一更新逐基金、总回执、待办和统计，保留全持仓范围。"""
    from app.services.fund_daily_profiles import VERIFIED_SOURCE_RESULTS
    from app.services.fund_daily_supplements import record_supplement_summary, task_key

    keys = {task_key(row) for row in catalog["tasks"]}
    by_key = {task_key(row): row for row in rows}
    if len(rows) != len(by_key) or set(by_key) != keys:
        raise ValueError("COMMANDER_RECEIPT_ITEMS_MISMATCH")
    day, window, job = state["checked_at"][:10], state["window"], supplement_run_id(state)
    for code in state["scope"]:
        versioned_save(directory / "supplement-funds" / f"{code}.json", {
            "fund_code": code, "day": day, "window": window, "job_id": job,
            "items": [row for row in rows if row["fund_code"] == code],
        })
    pending = [{**task, "source_review": by_key[task_key(task)],
                "next_source": by_key[task_key(task)].get("next_source") or task.get("next_source")}
               for task in catalog["tasks"] if by_key[task_key(task)]["status"] not in VERIFIED_SOURCE_RESULTS]
    counts = dict(Counter(row["status"] for row in rows))
    result = {"day": day, "base_nav_date": window["base_nav_date"], "target_nav_date": window["target_nav_date"],
              "job_id": job, "checked_at": state["checked_at"], "status": "EXECUTION_INCOMPLETE" if counts.get(
                  "NOT_ATTEMPTED") else "ACTION_REQUIRED" if pending else "SUCCEEDED",
              "counts": counts, "item_count": len(rows), "pending_item_count": len(pending),
              "unattempted_item_count": counts.get("NOT_ATTEMPTED", 0),
              "pending_funds": sorted({row["fund_code"] for row in pending}),
              "funds": {code: dict(Counter(row["status"] for row in rows if row["fund_code"] == code))
                        for code in state["scope"]}}
    save_listing(directory / "source-rechecks.json", {k: v for k, v in result.items() if k in {
        "day", "base_nav_date", "target_nav_date", "job_id"}} | {"items": rows})
    save_listing(directory / "supplement-tasks.json", {
        "job_id": job, "window": window, "checked_at": state["checked_at"], "tasks": pending,
    })
    versioned_save(directory / "supplement-execution.json", result)
    record_supplement_summary(directory, state, result, preserve_status=preserve_status)
    return result


def initialize_material_ledger(directory, state, supplements):
    """展开清单，已有同轮月评原件先重放，未取件仍明确记未执行。"""
    supplements.prepare(state)
    catalog = read(directory / "supplement-catalog.json")
    if state.get("scope") == ["008888"] and state.get("research_runtime"):
        from app.services.fund_008888_formal_rating import initialize
        from app.services.fund_daily_guard import collection_deadline

        seeded = initialize(directory, state, supplements.preparation, catalog["tasks"], supplements.previous,
                            deadline=collection_deadline(directory, state["window"]))
        supplements.previous.update(seeded)
    rows = []
    for task in catalog["tasks"]:
        from app.services.fund_daily_supplements import task_key

        row = supplements.previous.get(task_key(task))
        rows.append(row or {"fund_code": task["fund_code"], "field": task["field"],
                            "required_date": task.get("required_date"), "status": "NOT_ATTEMPTED",
                            "attempted_at": "", "attempted_source": "尚未派工取件", "summary": "本轮尚未逐项执行。",
                            "next_source": task.get("next_source") or "按固定清单取证",
                            "evidence_ref": str(directory / "supplement-funds" / (task["fund_code"] + ".json"))})
    return publish_material_rows(directory, state, catalog, rows)


def merge_worker_receipt(directory, state, receipt, *, project):
    """正式合并明确执行，拒绝串期、漏条和缺少独立原件摘要的成功自述。"""
    from app.services.fund_daily_budget import assert_daily_budget
    from app.services.fund_daily_checklist_dates import public_by_cutoff
    from app.services.fund_daily_evidence import strict_daily_evidence, validate_supplement_sources
    from app.services.fund_daily_profiles import (
        VERIFIED_SOURCE_RESULTS,
        read_checklist_profile,
        save_fund_receipts_checklist,
    )
    from app.services.fund_daily_refresh import validate_reuse
    from app.services.fund_daily_supplements import task_key
    from app.services.fund_exposure_common import now
    from app.services.material_file_access import original_bytes, physical_path
    from app.services.prediction_daily_guidance import scheduled_information_cutoff

    code = receipt.get("fund_code")
    if (receipt.get("identity") != identity(state) or code not in state["scope"]
            or not isinstance(receipt.get("reviewed_by"), str) or not receipt["reviewed_by"].strip()):
        raise ValueError("COMMANDER_WORKER_RECEIPT_IDENTITY")
    control = None
    if quality_code(state):
        from app.services.fund_daily_handoff import check_attempts, check_handoff, save_pending

        current = now()
        assert_daily_budget(directory, current)
        control, handoff = check_handoff(directory, receipt, current)
        if control is None:
            return {"handoff": handoff}
    catalog = read(directory / "supplement-catalog.json")
    if catalog.get("job_id") != supplement_run_id(state) or catalog.get("window") != state["window"]:
        raise ValueError("COMMANDER_CATALOG_CHANGED")
    expected = {task_key(row): row for row in catalog["tasks"] if row["fund_code"] == code}
    rows = [dict(item) for item in receipt.get("items", [])]
    if len(rows) != len(expected) or {task_key(row) for row in rows} != expected.keys():
        raise ValueError("COMMANDER_WORKER_RECEIPT_COVERAGE")
    allowed = set(VERIFIED_SOURCE_RESULTS) | {"NOT_ATTEMPTED", "REVIEW_REQUIRED", "NOT_PUBLISHED",
                                        "ACCESS_REQUIRED", "TEMPORARY_FAILURE", "MISMATCH", "ADDRESS_CHANGED"}

    strict = is_midnight(state["window"]) and strict_daily_evidence(
        code, datetime.fromisoformat(state["checked_at"]), window=state["window"],
    )
    scheduled = scheduled_information_cutoff(state["window"], code) if strict else None

    @lru_cache(maxsize=4)
    def read_proof(path):
        raw = original_bytes(path)
        return raw, sha256(raw).hexdigest()

    for row in rows:
        # 复查计划仅从本轮正式清单读取，不把模板里的提示和历史路径当作本轮证据。
        row.pop("refresh_plan", None)
        if row.get("status") not in allowed or not all(row.get(k) for k in (
            "summary", "attempted_source", "next_source", "evidence_ref",
        )):
            raise ValueError("COMMANDER_WORKER_ITEM_FIELDS")
        if row["status"] == "NOT_ATTEMPTED":
            continue
        task = expected[task_key(row)]
        if row["status"] in VERIFIED_SOURCE_RESULTS and (cutoff := task.get("information_cutoff")):
            sources = row.get("public_sources")
            instant = datetime.fromisoformat(cutoff)
            if strict and (instant.tzinfo is None or instant > scheduled):
                raise ValueError("COMMANDER_WORKER_SOURCE_CUTOFF")
            if (not isinstance(sources, list) or not sources
                    or not all(isinstance(source, dict) and public_by_cutoff(source, instant) for source in sources)):
                raise ValueError("COMMANDER_WORKER_SOURCE_CUTOFF")
        at = datetime.fromisoformat(row.get("attempted_at", ""))
        if (at.tzinfo is None or at.date().isoformat() != state["checked_at"][:10]
                or at > datetime.fromisoformat(state["checked_at"])):
            raise ValueError("COMMANDER_WORKER_ITEM_DATE")
        proof = (project / row["evidence_ref"]).resolve()
        if (row["status"] in VERIFIED_SOURCE_RESULTS and (
                proof == (directory / "worker-evidence" / code / "observations" / "discovery.json").resolve()
                or proof.is_relative_to((directory.parent / "daily-directory-samples").resolve()))):
            raise ValueError("COMMANDER_DIRECTORY_IS_NOT_VERIFIED_EVIDENCE")
        if (not proof.is_relative_to(project.parent) or not physical_path(proof).is_file()
                or proof == (directory / "supplement-funds" / f"{code}.json").resolve()):
            raise ValueError("COMMANDER_WORKER_EVIDENCE_PATH")
        original, checksum = read_proof(proof)
        if not row.get("observations") or not row.get("evidence_sha256") or checksum != row["evidence_sha256"]:
            raise ValueError("COMMANDER_WORKER_EVIDENCE_HASH")
        if strict and row["status"] in VERIFIED_SOURCE_RESULTS:
            cutoff = task.get("information_cutoff")
            validate_supplement_sources(row, code, datetime.fromisoformat(cutoff) if cutoff else None, proof, original)
            validate_reuse(directory, task, row, scheduled)
        row["evidence_ref"] = str(proof)
    if code == "008888":
        from app.services.fund_008888_auto_receipts import accept_replacements
        from app.services.fund_008888_auto_receipts import audit as audit_auto
        from app.services.fund_008888_formal_rating import audit

        accept_replacements(directory, state, rows)
        audit_auto(directory, state, rows)
        audit(directory, state, rows)
    source = read(directory / "source-rechecks.json")
    if source.get("job_id") != supplement_run_id(state):
        raise ValueError("COMMANDER_SOURCE_JOB_CHANGED")
    if control is not None:
        check_attempts(directory, code, receipt["identity"], receipt["dispatch"], rows)
    existing = [row for row in source["items"] if row["fund_code"] != code]
    # 旧台账可能没有档案快照，仍可合并回执；本轮有快照时同步刷新该基金的可见清单。
    profile = read_checklist_profile(directory, code) if (directory / "fund-profiles.json").is_file() else None
    assert_daily_budget(directory, now())
    result = publish_material_rows(directory, state, catalog, existing + rows)
    if profile is not None:
        save_fund_receipts_checklist(directory, code, profile, state["window"], result["day"], rows)
    if control is not None:
        save_pending(directory, control, code, rows, handoff, now())
        return {**result, "handoff": {**handoff, "status": "AWAITING_ACCEPT"}}
    return result


def identity(state):
    return {
        "job_id": supplement_run_id(state), "window": state["window"],
        "scope": state["scope"], "owner_hash": digest(state["owner_user_id"]),
        "day": state["checked_at"][:10],
    }


def aggregate_business(directory, state, *, fund_code=None):
    """从绑定原轮次的单基金回执汇总，缺少的基金仍留在原全名单里。"""
    scope = set(state["scope"])

    def preserve(rows, updated):
        return [item for item in rows
                if (code := item.get("fund_code") or item.get("fundCode")) in scope and code not in updated]

    receipts = []
    for code in (state["scope"] if fund_code is None else [fund_code]):
        path = directory / "fund-business" / code / "business-status.json"
        row = read(path) if path.is_file() else {}
        if row.get("identity") == identity(state) and row.get("fund_code") == code and not row.get("inputs_changed"):
            receipts.append(row)
    for section in ("ratings", "advice", "monthly_compilation"):
        previous = state.get(section) or {}
        updated = {row["fund_code"]: row[section] for row in receipts if section in row}

        # 先保留本轮尚未逐只重跑的正式回执；旧结果不能代替绑定的新验收。
        result = {"scope": state["scope"], "status": "PARTIAL_SUCCESS",
                  "items": preserve(previous.get("items", []), updated) + [
                      item for current in updated.values() for item in current.get("items", [])
                  ]}
        if section == "advice" and state["scope"] == ["008888"]:
            # 结束核验还会独立读回建议。估算标记必须随本批更新，不能从上一版建议继承。
            execution = updated.get("008888", {}).get("f03_execution") or {}
            if execution.get("status") == "ESTIMATED":
                result["f03_execution"] = execution
        if section == "ratings":
            result["readback"] = preserve(previous.get("readback", []), updated) + [
                item for current in updated.values() for item in current.get("readback", [])
            ]
            covered = set(previous.get("checklist_month_covered", [])) - set(updated)
            covered.update(code for current in updated.values() for code in current.get("checklist_month_covered", []))
            result["checklist_month_covered"] = sorted(covered & scope)
            result["newRule"] = {"items": preserve(previous.get("newRule", {}).get("items", []), updated) + [
                item for current in updated.values() for item in current.get("newRule", {}).get("items", [])
            ]}
        key = {"ratings": "rating_complete", "advice": "advice_complete"}.get(section)
        complete = len(receipts) == len(state["scope"]) and all(
            business_result(row, state, row["fund_code"])[key] if key else
            row.get(section, {}).get("status") == "SUCCEEDED" for row in receipts
        )
        result["status"] = "SUCCEEDED" if complete else "PARTIAL_SUCCESS"
        state[section] = result
        versioned_save(directory / (section.replace("_", "-") + "-status.json"), result)
    versioned_save(directory / "run.json", state)
    return state


def business_result(receipt, state, code):
    """核对本轮可交付结果，保留正式完整结果与参考结果的区别。"""
    from app.services.fund_daily_advice import reference_advice_delivered

    bound = bool(receipt and receipt.get("identity") == identity(state) and receipt.get("fund_code") == code
                 and not receipt.get("inputs_changed"))
    periods = receipt.get("periods", []) if bound else []
    four = len(periods) == 4 and {row.get("horizon") for row in periods} == HORIZONS
    rating = receipt.get("ratings", {}) if bound else {}
    rows = rating.get("readback", [])
    checked = (rating.get("newRule") or {}).get("items", [])
    rating_bound = (len(rows) == 1 and rows[0].get("fundCode") == code
                    and code in rating.get("checklist_month_covered", [])
                    and len(checked) == 1 and checked[0].get("fundCode") == code)
    scored = bool(rating_bound and rows[0].get("status") in {"SCORED", "RATED"}
                  and rows[0].get("score") is not None and checked[0].get("status") in {"SCORED", "RATED"})
    coverage = (rows[0].get("scoreCoverage") or {}) if rating_bound else {}
    dimension_points = rating_bound and any(row.get("score") is not None for row in rows[0].get("dimensions", []))
    try:
        dimension_partial = dimension_points and Decimal(str(coverage.get("pointWeight", "0"))) > 0
    except (ArithmeticError, ValueError):
        dimension_partial = False
    partial = bool(rating_bound and rows[0].get("status") == checked[0].get("status") == "PARTIAL"
                   and (rows[0].get("partialScore") is not None or dimension_partial))
    details = {}
    if quality_code(state) and (scored or partial):
        try:
            details["rating_coverage"] = rating_breakdown(
                code, rows[0], day=datetime.fromisoformat(state["checked_at"]).date())
            if details["rating_coverage"]["kind"] != "完整分":
                scored, partial = False, True
        except (ArithmeticError, ValueError, TypeError, KeyError):
            scored = partial = False
            details["rating_issue"] = "当期实测权重不足或来源不符，不能以旧分或默认分通过。"
    advice = receipt.get("advice", {}) if bound else {}
    items = advice.get("items", [])
    reference = len(items) == 1 and reference_advice_delivered(items[0])
    verified_advice = (len(items) == 1 and items[0].get("fund_code") == code and items[0].get("read_back")
                       and items[0].get("inputs_current") is True
                       and (reference or items[0].get("decision") in {"BUY", "SELL", "HOLD", "REDUCE"}))
    advice_complete = bool(verified_advice and items[0].get("status") == "READY"
                           and not items[0].get("pending_dependencies") and not items[0].get("missing")
                           and items[0].get("checklist_current_predictions"))
    qualified = bool(verified_advice and items[0].get("advice_state") in {"READY", "QUALIFIED"}
                     and (items[0].get("missing") or items[0].get("pending_dependencies")
                          or (items[0].get("advice_state") == "QUALIFIED" and items[0].get("execution_constraints")))
                     and items[0].get("status") in {"READY", "QUALIFIED"})
    forecast_horizons = {row["horizon"] for row in periods if row.get("horizon") in HORIZONS
                         and (row.get("counts_as_dated_forecast") or (
                             row.get("direction_available") and row.get("record_ids")
                             and ((row["horizon"] == "M6_V1" and row.get("status") == "CONDITIONAL_SAVED")
                                  or (row.get("status") == "ESTIMATED_SAVED" and row.get("estimated_end_date")))))}
    reviewed_no_direction = bool(
        scored and four and all(row.get("review_complete") and row.get("status") == "REVIEWED_ABSTAIN"
                                 and row.get("source_reasons") and not row.get("data_blocked") for row in periods)
        and len(items) == 1 and items[0].get("fund_code") == code
        and items[0].get("read_back") and items[0].get("inputs_current") is True
        and items[0].get("status") in {"INSUFFICIENT", "QUALIFIED"} and items[0].get("missing")
    )
    return {
        "receipt_bound": bound, "rating_complete": scored, **details,
        "reviews_saved": four and all(row.get("review_complete") for row in periods),
        "predictions_complete": four and all(row.get("counts_as_dated_forecast") for row in periods),
        "advice_complete": advice_complete,
        "rating_delivered": scored or partial,
        "predictions_delivered": four and forecast_horizons == HORIZONS,
        "advice_delivered": advice_complete or qualified,
        "reviewed_no_direction": reviewed_no_direction,
        "missing_horizons": sorted(HORIZONS - forecast_horizons),
    }


class Commander:
    def __init__(self, directory, state, at, *, audit=None):
        self.directory, self.state, self.at = Path(directory), state, at
        self.path = self.directory / "commander.json"
        self.binding = identity(state)
        if not self.binding["job_id"] or len(set(state["scope"])) != len(state["scope"]):
            raise ValueError("COMMANDER_RUN_IDENTITY_INVALID")
        self.control = read(self.path) if self.path.is_file() else {
            "identity": self.binding, "assignments": {}, "acceptances": {}, "events": [], "status": "OPEN",
        }
        if self.control["identity"] != self.binding:
            raise ValueError("COMMANDER_RUN_IDENTITY_CHANGED")
        if audit is None:
            from app.commands.fund_daily_check import read_supplement_work

            audit = read_supplement_work(self.directory, state, at)
        self.audit = audit

    def business(self, code):
        path = self.directory / "fund-business" / code / "business-status.json"
        return read(path) if path.is_file() else {}

    def fingerprint(self, code):
        # 逐项状态、证据引用、重查条件和业务结果变化后，旧验收自动失效。
        path = self.directory / "supplement-funds" / f"{code}.json"
        extra = {}
        if quality_code(self.state):
            for filename in ("supplement-catalog.json", "simulation-market-refresh.json", "fund-profiles.json"):
                source = self.directory / filename
                extra[filename] = digest(read(source)) if source.is_file() else None
            extra["scheduled_market_refresh"] = digest(self.state.get("scheduled_market_refresh"))
        return digest({**extra, "ledger": read(path) if path.is_file() else None,
                       "audit": self.audit.get("funds", {}).get(code), "business": self.business(code)})

    def snapshot(self, *, check_originals=False, original_storage=None):
        from app.services.fund_daily_guard import closeout_action, collection_deadline

        funds = []
        collection_end = collection_deadline(self.directory, self.state["window"]) if quality_code(self.state) else None
        broken = self.audit.get("status") == "RECEIPTS_INCOMPLETE"
        expired = bool(self.state["window"].get("deadline_at") and self.at >= datetime.fromisoformat(
            self.state["window"]["deadline_at"]
        ))
        for code in self.state["scope"]:
            audit = self.audit.get("funds", {}).get(code, {})
            counts = audit.get("counts", {})
            business = business_result(self.business(code), self.state, code)
            assigned = self.control["assignments"].get(code)
            order = self.control.get("work_orders", {}).get(code)
            pending_receipt = self.control.get("pending_receipts", {}).get(code)
            accepted = self.control["acceptances"].get(code, {})
            current_acceptance = accepted.get("fingerprint") == self.fingerprint(code)
            delivered = all(business[k] for k in ("rating_delivered", "predictions_delivered", "advice_delivered"))
            if pending_receipt:
                action = "VERIFY_RETURN"
            elif assigned:
                action = "COLLECT_WORKER"
            elif delivered:
                action = "COMPLETE" if current_acceptance else "VERIFY_RETURN"
            elif broken or not counts:
                action = "REPAIR_RECEIPTS"
            elif not current_acceptance:
                action = "VERIFY_RETURN" if accepted else "DISPATCH"
            elif is_midnight(self.state["window"]) and not business["receipt_bound"]:
                # 先用可见资料推进本基金预测，然后继续补清单上的资料缺口。
                action = "RUN_FUND_BUSINESS"
            elif counts.get("CONTINUE", 0) and any(
                row.get("outcome", "CONTINUE") == "CONTINUE" and row.get("field") not in {
                    "advice_predictions", "advice_rating", "advice_ledger", "advice_funding", "advice_conditions",
                } for row in audit.get("remaining", [])
            ):
                action = "RETURN_TO_WORKER"
            elif not business["receipt_bound"] or not business["reviews_saved"]:
                action = "RUN_FUND_BUSINESS"
            elif counts.get("WAITING", 0):
                action = "WAITING"
            elif business["reviewed_no_direction"] and all(
                row.get("field") == "advice_predictions" for row in audit.get("remaining", [])
            ):
                action = "REVIEWED_NO_DIRECTION"
            else:
                action = "RETURN_BUSINESS_GAPS"
            funds.append({"fund_code": code, "action": action, "worker": assigned,
                          **({"dispatch": order} if order else {}),
                          **({"pending_receipt": pending_receipt} if pending_receipt else {}),
                          "counts": counts, "remaining": audit.get("remaining", []), **business})
            if collection_end:
                row = funds[-1]
                row.update(supplement_deadline_at=collection_end.isoformat(),
                           supplement_closed=self.at >= collection_end)
                if row["supplement_closed"]:
                    row["action"] = closeout_action(row)
        pending = [row for row in funds if row["action"] != "COMPLETE"]
        actionable = any(row["action"] not in {"WAITING", "REVIEWED_NO_DIRECTION"} for row in pending)
        status = "MISSED_DEADLINE" if expired else "CONTINUE" if actionable else (
            "WAITING" if any(row["action"] == "WAITING" for row in funds) else "DONE_WITH_GAPS"
            if any(row["action"] == "REVIEWED_NO_DIRECTION" for row in funds) else "SUCCEEDED"
        )
        fingerprint = digest({code: self.fingerprint(code) for code in self.state["scope"]})
        check_path = self.directory / "commander-live-check.json"
        verified = read(check_path) if check_path.is_file() else {}
        live_bound = (verified.get("commander_identity") == self.binding
                      and verified.get("commander_fingerprint") == fingerprint)
        live_ok = live_bound and verified.get("holdings_results_verified") is True
        quality = verified.get("daily_quality") if live_bound else None
        if quality_code(self.state):
            from app.services.fund_daily_quality_readback import quality_passed

            live_ok = live_ok and not broken and quality_passed(self.state, quality)
        ready = not pending and not expired
        if original_storage is None and (check_originals or ready):
            original_storage = audit_supplement_originals(self.directory)
        storage_ok = original_storage is None or original_storage["status"] == "PASSED"
        if not storage_ok and not expired:
            status = "ORIGINAL_STORAGE_INCOMPLETE"
        elif quality_code(self.state) and ready and not live_ok:
            status = "VERIFY_REQUIRED" if not quality else "QUALITY_INCOMPLETE"
        return {
            "identity": self.binding, "checked_at": self.at.isoformat(), "status": status,
            "ready_for_final_check": ready and storage_ok,
            "can_finish": ready and storage_ok and live_ok, "fund_count": len(funds),
            "live_verified": bool(live_ok), "verification_fingerprint": fingerprint,
            **({"daily_quality": quality} if quality_code(self.state) else {}),
            **({"announcement_check": verified["announcement_check"]}
               if live_bound and "announcement_check" in verified else {}),
            **({"advice_body_verified": verified["advice_body_verified"]}
               if live_bound and "advice_body_verified" in verified else {}),
            "next_action": "KEEP_ORIGINAL_PENDING" if expired else "REVIEW_ORIGINAL_STORAGE" if not storage_ok else
            "FINISH" if ready and live_ok else "VERIFY_FINAL" if ready else "CONTINUE",
            "original_storage": original_storage,
            "counts": dict(Counter(row["action"] for row in funds)),
            "rating_complete": sum(row["rating_complete"] for row in funds),
            "predictions_complete": sum(row["predictions_complete"] for row in funds),
            "advice_complete": sum(row["advice_complete"] for row in funds),
            "rating_delivered": sum(row["rating_delivered"] for row in funds),
            "predictions_delivered": sum(row["predictions_delivered"] for row in funds),
            "advice_delivered": sum(row["advice_delivered"] for row in funds), "funds": funds,
        }

    def _check_budget(self):
        from app.services.fund_daily_budget import assert_daily_budget
        from app.services.fund_exposure_common import now

        assert_daily_budget(self.directory, now())

    def change(self, action, *, code=None, worker=None, reason=None, limit=5):
        if code is not None and code not in self.state["scope"]:
            raise ValueError("COMMANDER_FUND_OUTSIDE_RUN_SCOPE")
        if action not in {"dispatch", "accept", "release", "checkpoint", "finish"}:
            raise ValueError("COMMANDER_ACTION_INVALID")
        single = quality_code(self.state)
        if single and self.path.is_file() and self.control != read(self.path):
            raise ValueError("COMMANDER_CONTROL_CHANGED")
        before = self.snapshot(check_originals=action == "finish")
        self._check_budget()
        details = {}
        if single:
            from app.services.fund_daily_handoff import complete_order, dispatch_order

            if action == "checkpoint" and (order := self.control.get("work_orders", {}).get(single)):
                details = {"assignment_id": order["assignment_id"], "worker": order["worker"], "fund_code": single}
        if action == "dispatch":
            if before["status"] == "MISSED_DEADLINE":
                raise ValueError("COMMANDER_ORIGINAL_WINDOW_EXPIRED")
            active = self.control["assignments"]
            if not code or not isinstance(worker, str) or not worker.strip() or not 1 <= limit <= 5:
                raise ValueError("COMMANDER_DISPATCH_ARGUMENTS_REQUIRED")
            if code in active or worker in active.values():
                raise ValueError("COMMANDER_DUPLICATE_ASSIGNMENT")
            if len(active) >= limit:
                raise ValueError("COMMANDER_SUPPLEMENT_LIMIT")
            if single:
                from app.services.fund_daily_guard import WorkStopped, before_work
                from app.services.fund_exposure_common import now

                info = before_work(self.directory, now(), "dispatch", before)
                if info.get("stop_new_work") or info.get("dispatch_allowed") is False:
                    raise WorkStopped(info)
                details = dispatch_order(self.directory, self.control, code, worker, self.at)
                self.control.setdefault("work_orders", {})[code] = details
            active[code] = worker
            self.control["status"] = "OPEN"
        elif action == "accept":
            if not code:
                raise ValueError("COMMANDER_FUND_REQUIRED")
            if single and code in self.control["assignments"]:
                details = complete_order(self.directory, self.control, code, action, self.at)
            elif single and self.control["acceptances"].get(code, {}).get("fingerprint") == self.fingerprint(code):
                return before
            self.control["acceptances"][code] = {
                "fingerprint": self.fingerprint(code), "checked_at": self.at.isoformat(), **details,
            }
            self.control["assignments"].pop(code, None)
            self.control["status"] = "OPEN"
            # 验收不合格立即生成原基金退回清单；accept 的含义是执行检查，绝非强制通过。
        elif action == "release":
            if not code or not reason:
                raise ValueError("COMMANDER_RELEASE_REASON_REQUIRED")
            if single and code in self.control["assignments"]:
                details = complete_order(self.directory, self.control, code, action, self.at)
            self.control["assignments"].pop(code, None)
            self.control["acceptances"].pop(code, None)
            self.control["status"] = "OPEN"
        elif action == "checkpoint":
            if not reason:
                raise ValueError("COMMANDER_INTERRUPTION_REASON_REQUIRED")
            self.control["status"] = "INTERRUPTED"
        elif not before["can_finish"]:
            # 不写完成标志，完整保留仍可行动的清单。
            self.control["events"].append({"action": "FINISH_REJECTED", "at": self.at.isoformat(),
                                           "counts": before["counts"],
                                           "original_storage_counts": before["original_storage"]["counts"]})
            versioned_save(self.path, self.control)
            versioned_save(self.directory / "commander-next.json", before)
            return before
        else:
            self.control["status"] = before["status"]
            self.state["commander_status"] = before["status"]
            self.state["status"] = "CLOSED"
            versioned_save(self.directory / "run.json", self.state)
        self.control["events"].append({"action": action.upper(), "fund_code": code, "worker": worker,
                                       "reason": reason, "at": self.at.isoformat(), **details})
        self._check_budget()
        versioned_save(self.path, self.control)
        snapshot = self.snapshot(original_storage=before["original_storage"] if action == "finish" else None)
        self._check_budget()
        versioned_save(self.directory / "commander-next.json", snapshot)
        return snapshot
