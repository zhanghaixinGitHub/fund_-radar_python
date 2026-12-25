"""总指挥派工、逐只验收及收尾检查；检查失败返回2，保留原队列继续执行。"""

import argparse
import json
from contextlib import ExitStack
from pathlib import Path

from app.services.fund_daily_budget import assert_daily_budget
from app.services.fund_daily_commander import Commander
from app.services.fund_daily_originals import audit_supplement_originals
from app.services.fund_exposure_common import PROJECT, now, read


def attach_chip_review(directory, result):
    """仅在签收后释放业务锁后附上本机计算，不改签收、进度指纹或正式验收。"""
    guard = result.get("guard") or {}
    if (guard.get("stop_new_work") is not False or not guard.get("supplement_deadline_at")
            or str(guard.get("status")).startswith("PAUSED_")):
        return
    from app.services.fund_daily_focus import focus

    try:
        short = focus(directory, "008888", section="local")
    except (ValueError, KeyError, TypeError, FileNotFoundError, RuntimeError):
        result["local_review"] = {"formal": False, "review": "签收已记录，本轮原件或绑定待核。"}
        return
    if short.get("ticket") == "BOUND" and short.get("before_new_work") != "STOP" and "local" in short:
        result["local_review"] = short["local"]
    result["before_new_work"] = short["before_new_work"]
    result["guard"] = {**guard, **short["guard"]}


def verify_announcement_readback(directory, state, advice, result, code, day, *, clock):
    """正式与隔离均从本轮建议和公告原件重新核对。调用方负责各自的预算与存储边界。"""
    checks = {"advice_has_current_company_evidence": any(
        row.get("fund_code") == code and row.get("announcement_evidence_current") for row in advice)}
    verified = True
    if code == "008888" and day >= "2026-12-24":
        from app.services.fund_008888_announcement_check import verify

        review = verify(directory, state, advice, at=clock())
        result["announcement_review"] = review
        result["issues"].extend(review["issues"])
        checks = review["checks"]
        verified = review["passed"] is True and not review["issues"]
    elif code == "008888":
        from app.services.fund_material_news import current as current_news

        news = current_news(code)
        checks["news_checked_today"] = str(news.get("checkedAt") or "")[:10] == day
    result["announcement_check"] = checks
    body_ok = any(row.get("fund_code") == code and row.get("advice_body_current") is True for row in advice)
    result["advice_body_verified"] = body_ok
    if not verified or not all(checks.values()):
        result["issues"].append("ANNOUNCEMENTS_NOT_VERIFIED")
    if not body_ok:
        result["issues"].append("ADVICE_BODY_NOT_VERIFIED")
    if not (verified and all(checks.values()) and body_ok):
        result["status"] = "INCOMPLETE"
        return False
    return True


def verify_readback(commander, result, scope, results, specialized_checks_ok, original_storage, *, quality=None):
    """核对独立读回的业务项，并把结果绑定到本轮指挥记录和清单版本。此处不写通过状态。"""
    result.update(
        commander_identity=commander.binding,
        commander_fingerprint=commander.snapshot(original_storage=original_storage)["verification_fingerprint"],
        original_storage=original_storage,
        holdings_results_verified=original_storage["status"] == "PASSED" and specialized_checks_ok
        and set(results) == set(scope) and all(
            row["rating_delivered"] and row["predictions_delivered"] and row["advice_delivered"]
            for row in results.values()
        ) and not any(issue in {"OWNER_MISMATCH", "SCOPE_RECEIPT_MISMATCH", "PREDICTION_WINDOW_CHANGED",
                                "REASSESSMENT_REQUIRED", "REASSESSMENT_CHECK_FAILED"}
                      for issue in result["issues"]),
    )
    if quality is not None:
        result["daily_quality"] = quality
        if quality["passed"] is not True:
            result["holdings_results_verified"] = False
            result["status"] = "INCOMPLETE"
            result["issues"].extend(issue for issue in quality["issues"] if issue not in result["issues"])


def _history_binding(state):
    from app.services.direction_1d_protocol import digest
    from app.services.fund_daily_commander import identity

    return digest([identity(state), state.get("prediction_outcomes"), state.get("one_day_outcomes")])


def collect_history(directory, state, backend, scope):
    """原到期流程只执行一次。008888 在后置清单核对前执行，其他入口沿用原顺序。"""
    import httpx
    from sqlalchemy.exc import SQLAlchemyError

    from app.services.fund_materials_store import versioned_save

    errors, status = {}, None
    for key, check in (
        ("prediction_outcomes", lambda: backend.prediction_outcomes(scope)),
        ("one_day_outcomes", backend.one_day_outcomes),
        ("one_day_readback", backend.one_day_outcome_status),
    ):
        assert_daily_budget(directory, now())
        try:
            value = check()
        except (httpx.HTTPError, SQLAlchemyError, ValueError, RuntimeError) as error:
            # 历史结果访问失败留待重查，存储错误仍由上层按工程规则停止。
            errors[key] = type(error).__name__
            continue
        if key == "one_day_readback":
            status = value
        else:
            state[key] = value
            assert_daily_budget(directory, now())
            versioned_save(directory / "run.json", state)
    return dict(errors=errors, status=status, binding=_history_binding(state))


def _read_history(directory, state, backend, scope, history):
    if history is None:
        history = collect_history(directory, state, backend, scope)
    else:
        # 仅复用当前处理栈返回的同批结果，不从旧目录恢复、也不接受外部传入的完成标志。
        if (scope != ["008888"] or state["scope"] != scope or history["binding"] != _history_binding(state)):
            raise ValueError("COMMANDER_HISTORY_CHANGED")
        for key, name in (("prediction_outcomes", "prediction"), ("one_day_outcomes", "one-day")):
            if key in history["errors"]:
                continue
            original = dict(state[key])
            if key == "one_day_outcomes":
                original.pop("natural_month_endpoints", None)
            if original.get("scope") != scope or read(directory / f"{name}-outcomes.json") != original:
                raise ValueError("COMMANDER_HISTORY_CHANGED")
    return history["errors"], history["status"]


def verify_live(directory, state, backend, *, history=None):
    """独立重读本人归档、当前评分和建议；不把隔离回执的通过当作线上验收。"""
    from app.commands.fund_daily_check import assess, read_supplement_check
    from app.services.fund_daily_advice import read_saved_advice
    from app.services.fund_daily_commander import aggregate_business, business_result, identity
    from app.services.fund_daily_quality import quality_code
    from app.services.fund_daily_quality_readback import verify_quality
    from app.services.fund_daily_scope import SINGLE_HOLDING
    from app.services.fund_materials_store import versioned_save

    original_storage = audit_supplement_originals(directory)
    if original_storage["status"] != "PASSED":
        return Commander(directory, state, now()).snapshot(original_storage=original_storage)

    at, owner, scope, window = backend.context()
    if (owner != state["owner_user_id"] or set(scope) != set(state["scope"])
            or window != state["window"] or at[:10] != state["checked_at"][:10]):
        raise ValueError("COMMANDER_LIVE_CONTEXT_CHANGED")
    if hasattr(backend, "connect_research") or "f03_preparation" in state:
        from app.services.fund_f03_preparation import bind

        bind(backend, state)
    ratings = []
    for code in scope:
        assert_daily_budget(directory, now())
        ratings.append(backend.get(f"http://127.0.0.1:8000/internal/v1/funds/{code}/rating"))
    current_ratings = {row["fundCode"]: row for row in ratings}
    binding = identity(state)
    results = {}
    for code in state["scope"]:
        assert_daily_budget(directory, now())
        path = directory / "fund-business" / code / "business-status.json"
        if not path.is_file():
            continue
        row = read(path)
        if row.get("identity") != binding:
            raise ValueError("COMMANDER_BUSINESS_RECEIPT_CHANGED")
        row["periods"] = backend.periods(code, window)
        if row.get("ratings", {}).get("readback") != [current_ratings[code]]:
            row.setdefault("ratings", {})["readback"] = [current_ratings[code]]
            row["ratings"]["newRule"] = {"items": [{"fundCode": code, "status": "CHANGED_RECHECK_REQUIRED"}]}
        saved = {item["fund_code"]: item for item in read_saved_advice(owner, row.get("advice", {}), backend=backend)}
        for item in row.get("advice", {}).get("items", []):
            current = saved.get(code, {})
            item["inputs_current"] = bool(current.get("read_back") and current.get("inputs_current"))
            item["read_back"] = bool(current.get("read_back"))
        assert_daily_budget(directory, now())
        versioned_save(path, row)
        results[code] = business_result(row, state, code)
    assert_daily_budget(directory, now())
    aggregate_business(directory, state)
    history_errors, history_status = _read_history(directory, state, backend, scope, history)
    if state.get("supplement_run_id"):
        state["materials_terminal"] = {"mode": "FUND_CHECKLIST", "job_id": state["supplement_run_id"],
                                       "terminal": True, "status": state.get("supplements", {}).get("status")}
    state["checked_at"] = now().isoformat()
    assert_daily_budget(directory, now())
    versioned_save(directory / "run.json", state)
    assert_daily_budget(directory, now())
    followthrough = backend.guard(directory / "commander-followthrough.json", None)
    selection = state.get("scope_selection") or {}
    check_announcements = selection.get("policy") == SINGLE_HOLDING and scope in (["008888"], ["002112"])
    advice_options = {"announcement_date": at[:10]} if check_announcements else {}
    advice = read_saved_advice(owner, state.get("advice", {}), backend=backend, **advice_options)
    final_at, final_owner, final_scope, final_window = backend.context()
    if (final_owner != owner or set(final_scope) != set(scope) or final_window != window or final_at[:10] != at[:10]):
        raise ValueError("COMMANDER_LIVE_CONTEXT_CHANGED")
    result = assess(state, followthrough, scope, ratings, now().isoformat(), window,
                    history_status, advice, read_supplement_check(directory, state))
    result["history_retry"] = history_errors
    if history_errors:
        result["issues"].append("HISTORY_CHECK_RETRY")
        result["status"] = "INCOMPLETE"
    specialized_checks_ok = True
    if check_announcements:
        if scope[0] == "008888" and at[:10] >= "2026-12-24":
            assert_daily_budget(directory, now())
        specialized_checks_ok = verify_announcement_readback(
            directory, state, advice, result, scope[0], at[:10], clock=now)
    c = Commander(directory, state, now())
    original_storage = audit_supplement_originals(directory)
    if original_storage["status"] != "PASSED":
        return c.snapshot(original_storage=original_storage)
    # 原件存储通过后，独立核验本轮持仓的交付和时效。
    quality = None
    if code := quality_code(state):
        assert_daily_budget(directory, now())
        quality = verify_quality(directory, state, c.business(code), advice)
        if not isinstance(quality, dict):
            raise ValueError("COMMANDER_DAILY_QUALITY_MISSING")
    verify_readback(c, result, scope, results, specialized_checks_ok, original_storage, quality=quality)
    assert_daily_budget(directory, now())
    versioned_save(directory / "commander-live-check.json", result)
    return Commander(directory, state, now()).snapshot(original_storage=original_storage)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run-dir", required=True, type=Path)
    parser.add_argument("--action", default="status",
                        choices=("status", "template", "dispatch", "merge", "accept", "release", "checkpoint",
                                 "verify", "finish"))
    parser.add_argument("--fund-code")
    parser.add_argument("--worker")
    parser.add_argument("--reason")
    parser.add_argument("--receipt", type=Path, help="合并总指挥实际复核后的单基金完整条目回执")
    parser.add_argument("--limit", type=int, default=5)
    parser.add_argument("--details", action="store_true", help="输出逐项退回清单，默认只输出下一动作摘要")
    args = parser.parse_args()
    directory = args.run_dir.resolve()
    if directory.parent != (PROJECT / ".local-runs").resolve():
        parser.error("总指挥只使用本项目 .local-runs 下的原运行目录")
    at = now()
    from app.commands.fund_daily_prediction import fund_execution_lock, run_lock
    from app.services.prediction_trial_v2 import storage_check

    def run_action():
        state = read(directory / "run.json")
        if args.action == "status":
            return Commander(directory, state, at).snapshot()
        if args.action == "template":
            from app.services.fund_daily_commander import identity
            from app.services.fund_daily_discovery import review_hints
            from app.services.fund_daily_handoff import template_order
            from app.services.fund_daily_supplements import task_key
            from app.services.fund_daily_topics import active, prioritize

            if args.fund_code not in state["scope"]:
                raise ValueError("COMMANDER_FUND_REQUIRED")
            catalog = read(directory / "supplement-catalog.json")
            details = {task_key(row): {k: row[k] for k in ("timing", "information_cutoff", "observation_start",
                                                          "refresh_plan")
                                      if k in row} for row in catalog["tasks"] if row["fund_code"] == args.fund_code}
            rows = read(directory / "supplement-funds" / (args.fund_code + ".json"))["items"]
            hints = review_hints(directory, args.fund_code, identity(state))
            if active(args.fund_code, state["window"]):
                path = directory / "worker-evidence" / args.fund_code / "observations" / "discovery.json"
                # review_hints 已核对原轮身份，观察名单只用于先查哪些公司。
                portfolio = read(path).get("details", {}).get("portfolio") if path.is_file() else None
                rows = prioritize(rows, args.fund_code, state["window"], portfolio)
            for row in rows:
                row.update(details.get(task_key(row), {}))
                hint = hints.get(row["field"])
                if (hint and row["status"] == "NOT_ATTEMPTED"
                        and row.get("information_cutoff") == hint["observations"]["cutoff"]):
                    row.update(hint)
                if row.get("information_cutoff"):
                    row.setdefault("public_sources", [])
            binding = identity(state)
            from app.services.fund_008888_account import template

            return {"identity": binding, "fund_code": args.fund_code, "reviewed_by": "",
                    **template_order(directory, binding, args.fund_code), **template(state, args.fund_code),
                    "items": rows}
        # 原锁、业务锁都可能等待；拿到锁以后按此时的票据和剩余时间重新核对。
        action_at = now()
        assert_daily_budget(directory, action_at)
        storage_check(action_at.replace(hour=0, minute=0, second=0, microsecond=0).isoformat())
        if args.action == "verify":
            from app.services.fund_daily_runtime import LocalDailyBackend

            backend = LocalDailyBackend(directory)
            try:
                return verify_live(directory, state, backend)
            finally:
                backend.close()
        if args.action == "merge":
            from app.services.fund_daily_commander import merge_worker_receipt

            if args.fund_code not in state["scope"]:
                raise ValueError("COMMANDER_FUND_REQUIRED")
            path = args.receipt or directory / "worker-receipts" / f"{args.fund_code}.json"
            if not path.resolve().is_relative_to(directory):
                raise ValueError("COMMANDER_RECEIPT_OUTSIDE_RUN")
            receipt = read(path)
            if receipt.get("fund_code") != args.fund_code:
                raise ValueError("COMMANDER_MERGE_FUND_MISMATCH")
            if args.fund_code in {"008888", "002112"} and receipt.get("trade_review", {}).get("submit") is True:
                from app.services.fund_008888_account import prepare
                from app.services.fund_daily_handoff import template_order

                # 完整回执的去重与接收在 merge_worker_receipt 中执行，不能拿未附原件的模板提前判重。
                order = template_order(directory, receipt["identity"], args.fund_code).get("dispatch")
                if not order or receipt.get("dispatch") != order:
                    raise ValueError("COMMANDER_WORKER_DISPATCH_MISMATCH")
                receipt = prepare(directory, state, receipt)
                action_at = now()
                assert_daily_budget(directory, action_at)
            state["checked_at"] = action_at.isoformat()
            merged = merge_worker_receipt(directory, state, receipt, project=PROJECT)
            action_at = now()
            assert_daily_budget(directory, action_at)
        commander = Commander(directory, state, action_at)
        if args.action == "merge":
            handoff = merged.get("handoff") or {}
            if handoff.get("status") == "ALREADY_ACCEPTED":
                return {**commander.snapshot(), "handoff": handoff}
            return commander.change("accept", code=args.fund_code)
        return commander.change(args.action, code=args.fund_code, worker=args.worker,
                                reason=args.reason, limit=args.limit)

    def execute():
        from app.services.fund_daily_guard import WorkStopped, before_work, summary

        try:
            result = run_action()
        except WorkStopped as stopped:
            print(json.dumps({"guard": stopped.info, "accepted": False}, ensure_ascii=False))
            raise SystemExit(2) from None
        if args.action not in {"status", "template"}:
            from app.services.fund_daily_stop_receipt import prepare_for_active

            # 仍在原工作锁内。先固化本次动作的核查结果，再交给结束回调读回。
            prepare_for_active(directory, result, args.action, now())
            if info := summary(directory):
                if args.action != "dispatch":
                    info = before_work(directory, now(), args.action)
                result["guard"] = info
        return result

    if args.action in {"status", "template"}:
        result = execute()
    else:
        assert_daily_budget(directory, at)
        def check_wait():
            assert_daily_budget(directory, now())

        with run_lock(directory / "commander-control.lock", wait=args.action in {"dispatch", "release", "merge"},
                      check_wait=check_wait):
            if args.action in {"dispatch", "release"}:
                # 派工只改自己的队列。单基金评分重算占用业务锁时仍可派工和收回窗口。
                result = execute()
            else:
                with ExitStack() as locks:
                    if args.action == "merge":
                        locks.enter_context(fund_execution_lock(directory, args.fund_code))
                    locks.enter_context(run_lock(wait=args.action == "merge", check_wait=check_wait))
                    if args.action in {"verify", "finish"}:
                        for code in read(directory / "run.json")["scope"]:
                            locks.enter_context(fund_execution_lock(directory, code))
                    result = execute()
    # 业务锁释放后才汇总执行情况，避免跨基金等待调度记录和历史对照。
    if args.action in {"verify", "finish"}:
        from app.services.fund_daily_budget import GATE_ROOT
        from app.services.fund_daily_execution import save_report
        from app.services.fund_daily_quality import quality_code

        if code := quality_code(read(directory / "run.json")):
            gate = GATE_ROOT / "funds" / code
            current = read(gate / "armed.json")
            if current["run_dir"] == str(directory) and current.get("enabled"):
                result["execution"] = save_report(gate, current, now(), phase=args.action.upper(), snapshot=result)
                if args.action == "verify":
                    from app.services.fund_daily_stop_wait import wait_after_verify

                    if waiting := wait_after_verify(gate, current, result, now()):
                        result["source_wait"] = waiting
    if args.action == "accept" and args.fund_code == "008888":
        attach_chip_review(directory, result)
    if args.action != "template" and not args.details:
        result["funds"] = [{k: v for k, v in row.items() if k != "remaining"} for row in result["funds"]]
    print(json.dumps(result, ensure_ascii=False))
    raise SystemExit(0 if args.action == "template" or result["can_finish"] else 2)


if __name__ == "__main__":
    main()
