"""每轮运行记录与质量报告。只消费本轮票据、同批清单及原有验收结果，不授予业务通过。"""

from collections import Counter
from datetime import date, datetime, timedelta
from pathlib import Path

from app.services.direction_1d_protocol import digest
from app.services.fund_daily_budget import runtime_deadline
from app.services.fund_daily_commander import business_result, identity
from app.services.fund_daily_quality import CODES, critical_fields
from app.services.fund_daily_run_audit import audit_runs, plan
from app.services.fund_exposure_common import _publish, read
from app.services.fund_materials_store import versioned_save
from app.services.prediction_daily_guidance import FUND_SCHEDULE_START

_REPORT_ERRORS = (ValueError, KeyError, AttributeError, TypeError, IndexError, ArithmeticError, RuntimeError)
WAITING = {"UNAVAILABLE", "WAITING_HISTORY"}
TERMINAL = {"ACCEPTED", "SKIPPED_NO_POSITIVE_POSITION", "PAUSED_TIME_LIMIT",
            "PAUSED_DATE_CHANGED", "PAUSED_WINDOW_EXPIRED", "PAUSED_NO_PROGRESS", "PAUSED_WAITING",
            "PAUSED_TOKEN_LIMIT", "PAUSED_TOKEN_RESERVE", "PAUSED_METER"}


def enabled(ticket):
    return ticket.get("fund_code") in CODES and date.fromisoformat(ticket["day"]) >= FUND_SCHEDULE_START


def report_path(gate, ticket):
    day = date.fromisoformat(ticket["day"])
    key = str(day)
    if ticket.get("independent_rerun"):
        key += "-rerun-" + digest(ticket["run_dir"])[:12]
    return gate / "reports" / key / "execution-quality.json"


def _ledger(directory, binding, code, quality):
    from app.services.fund_daily_profiles import VERIFIED_SOURCE_RESULTS
    from app.services.fund_daily_refresh import same_candidate
    from app.services.fund_daily_supplements import task_key

    file = directory / "supplement-funds" / (code + ".json")
    catalog = directory / "supplement-catalog.json"
    if not file.is_file() or not catalog.is_file():
        return {"status": "NOT_READY"}
    ledger, catalog = read(file), read(catalog)
    if not binding.get("job_id") or any(
        v.get("job_id") != binding["job_id"] or v.get("window") != binding["window"] for v in (ledger, catalog)
    ):
        return {"status": "BATCH_MISMATCH"}
    items = ledger["items"]
    tasks = {task_key(row): row for row in catalog["tasks"]}
    if (len(tasks) != len(catalog["tasks"]) or len(items) != len(tasks)
            or {task_key(r) for r in items} != tasks.keys() or any(k[0] != code for k in tasks)):
        return {"status": "CATALOG_MISMATCH"}
    counts = Counter(r["status"] for r in items)
    accepted = quality.get("ledger") or {}
    core = critical_fields(code, {row["field"] for row in items})
    problems = [r["field"] for r in items if r["field"] in core and r["status"] not in VERIFIED_SOURCE_RESULTS]
    plans = [r.get("refresh_plan") or {} for r in tasks.values()]
    unchanged = sum(
        1 for r in items if r["status"] in VERIFIED_SOURCE_RESULTS
        and same_candidate(tasks[task_key(r)], r)
        and ((r.get("observations") or {}).get("refresh_check") or {}).get("status") == "UNCHANGED"
    )
    return {"status": "CHECKED" if accepted else "PROVISIONAL", "total": len(items),
            "counts": dict(counts), "unchanged": unchanged if accepted else None,
            "critical_pending": accepted.get("critical_pending", sorted(problems)),
            "frequencies": dict(Counter(p.get("frequency", "UNSPECIFIED") for p in plans)),
            "check_changes": sum(p.get("action") == "CHECK_CHANGES" for p in plans)}


def _coverage(code, quality):
    release = quality.get("release") or {}
    metrics = (release.get("analysis") or {}).get("metrics") or {}
    if code == "017437" and metrics.get("disclosed_pct") is not None:
        return {"basis": "占基金净资产的权重", "disclosed_pct": metrics["disclosed_pct"],
                "priced_pct": metrics.get("priced_pct"), "contribution_pct": metrics.get("contribution_coverage_pct")}
    if code == "008888" and (metrics.get("top_ten") or {}).get("rows"):
        top = metrics["top_ten"]
        return {"basis": "穿透后前十持仓占基金净资产的权重", "priced_pct": top.get("priced_weight_pct"),
                "total": len(top["rows"]), "checked": sum(bool(row.get("source_ref")) for row in top["rows"])}
    info = (quality.get("ledger") or {}).get("company_price_checks")
    return {"basis": "重仓公司收盘清单，按公司家数", **info} if info else {}


def _history(code, binding, state, cutoff):
    from app.services.fund_daily_factor_history import factor_history

    return factor_history(code, owner_hash=binding["owner_hash"], cutoff=cutoff,
                          month_endpoints=(state.get("one_day_outcomes") or {}).get("natural_month_endpoints"))


def _refresh_summary(summary, market, code, cutoff):
    """只为报告拆分净值与分红。保留同步器的原状态，不改验收、账户水位或预测可见性。"""
    if not (summary and summary.get("status") == "FAILED" and summary.get("dividend_check") == "PENDING"
            and isinstance(market, dict) and market.get("status") == "PARTIAL_SUCCESS"
            and market.get("scope") == [code] and market.get("information_cutoff") == cutoff):
        return summary
    # 必须是本次验收已核过的维护回执。缺少同批证明或原始记录有变化时，沿用原结论。
    receipt = (summary.get("maintenance") or {}).get("receipt")
    maintenance = market.get("maintenance") or {}
    items = market.get("items") or []
    if (not receipt or receipt != maintenance.get("receipt") or len(items) != 1
            or receipt != digest({k: v for k, v in maintenance.items() if k != "receipt"})
            or maintenance.get("market") != digest({k: v for k, v in market.items() if k != "maintenance"})):
        return summary
    item = items[0]
    dates = item.get("nav_dates")
    if not (item.get("fund_code") == code and item.get("status") == summary["status"]
            and item.get("message") == "DIVIDEND_EMPTY_UNRESOLVED"
            and item.get("dividend") == {"status": "EMPTY_UNRESOLVED"}
            and item.get("dividends_verified_at") is None and summary.get("dividends_verified_at") is None
            and item.get("nav_missing") == [] and item.get("nav_conflicts") == []
            and isinstance(dates, list) and dates and dates == sorted(set(dates))
            and dates[-1] == item.get("latest_nav_date") == summary.get("latest_nav_date")):
        return summary
    responses = [r for r in item.get("receipts", ()) if r.get("api") == "fund_div"]
    if code == "008888" and "distribution_review" in item:
        from app.services.fund_008888_eid import notice_summary

        notice = notice_summary(item["distribution_review"], responses, cutoff)
        if notice is None:
            return summary
        return dict(summary, batch_status=market["status"], report_status="NAV_AVAILABLE_DIVIDEND_PENDING",
                    nav_date_count=len(dates), nav_reused=item.get("nav_attempts") == [],
                    dividend_status="EMPTY_UNRESOLVED", eid_review=notice)
    if (len(responses) != 1 or responses[0].get("http") != 200
            or responses[0].get("params", {}).get("ts_code") != code + ".OF"):
        return summary
    return dict(summary, batch_status=market["status"], report_status="NAV_AVAILABLE_DIVIDEND_PENDING",
                nav_date_count=len(dates), nav_reused=item.get("nav_attempts") == [],
                dividend_status="EMPTY_UNRESOLVED")


def _forecast_readback(directory, binding, quality):
    """只读同批已保存的预测回执。不能用预测成功替代账户、建议及结束验收。"""
    from app.services.fund_daily_quality import HORIZONS
    from app.services.fund_daily_quality_readback import _release_id

    result = quality.get("forecast_readback")
    if (not isinstance(result, dict) or quality.get("fund_code") != "008888"
            or result.get("batch_hash") != digest(binding) or result.get("periods") != sorted(HORIZONS)
            or not result.get("view_hash")):
        return {}
    file = directory / "fund-business/008888/business-status.json"
    if not file.is_file():
        return {}
    try:
        business = read(file)
        if (business["identity"] == binding and business["fund_code"] == "008888"
                and result["period_hash"] == digest(business["periods"])
                and result["release_id"] == _release_id(business["periods"], "008888")):
            return result
    except _REPORT_ERRORS:
        return {}
    return {}


def _read_result(report, directory, binding, snapshot, record, *, market=None):
    code = report["fund_code"]
    if snapshot and snapshot.get("identity") != binding:
        report["warnings"].append("SNAPSHOT_MISMATCH")
        return
    row = next((r for r in snapshot.get("funds", []) if r["fund_code"] == code), {})
    if not row:
        file = directory / "fund-business" / code / "business-status.json"
        if file.is_file():
            row = business_result(read(file), read(directory / "run.json"), code)
    quality = snapshot.get("daily_quality") or record.get("daily_quality") or {}
    if quality and (quality.get("fund_code") != code or quality.get("information_cutoff") != report["planned_at"]):
        report["warnings"].append("QUALITY_MISMATCH")
        quality = {}
    release = quality.get("release") or {}
    forecast = _forecast_readback(directory, binding, quality) if code == "008888" else {}
    if forecast and not release:
        report["forecast_readback"] = forecast
    report.update(
        rating=quality.get("rating") or row.get("rating_coverage"),
        refresh=_refresh_summary(quality.get("refresh"), market, code, report["planned_at"]),
        prices=_coverage(code, quality), special_checks=quality.get("passed"),
        issues=quality.get("issues", []), live_verified=snapshot.get("live_verified"),
        release_id=release.get("release_id"), verified_periods=(release or forecast).get("periods"),
        analysis_gaps=list(((release.get("analysis") or {}).get("metrics") or {}).get("gaps", [])),
        saved_period_count=(4 - len(row["missing_horizons"])) if row.get("receipt_bound") else None,
        advice_saved=row.get("advice_delivered") if row.get("receipt_bound") else None,
        advice_readback=bool(snapshot.get("live_verified") and row.get("advice_delivered")) if row else None,
    )
    report["ledger"] = _ledger(directory, binding, code, quality)


def _final_status(ticket, record):
    if not record:
        return "PENDING_STOP"
    if record.get("thread_id") != ticket["thread_id"]:
        return "UNCONFIRMED"
    status = record["status"]
    if status == "ACCEPTED" or record.get("accepted"):
        if not (record.get("accepted") and status == "ACCEPTED" and not ticket["enabled"]
                and ticket.get("accepted_at") == record.get("checked_at") and ticket.get("accepted_at")
                and record.get("identity") == ticket.get("identity") and ticket.get("identity")):
            return "UNCONFIRMED"
    if status == "SKIPPED_NO_POSITIVE_POSITION" and not (
        record.get("skipped") and not ticket["enabled"] and ticket.get("skipped_at")
        and ticket["skipped_at"] == record.get("checked_at") and record.get("identity") == ticket.get("identity")
    ):
        return "UNCONFIRMED"
    return status


def build_report(gate, ticket, at, *, phase, snapshot=None, record=None, previous=None, audit_home=None):
    """运行记录与预测信息分开。模型和结束状态可采用事后记录，金融事实一律按原截点。"""
    code, day = ticket["fund_code"], date.fromisoformat(ticket["day"])
    due, start = plan(day, code), datetime.fromisoformat(ticket["armed_at"])
    directory, binding = Path(ticket["run_dir"]), ticket.get("identity")
    previous = previous or {}
    if (directory.resolve().parent != gate.resolve().parents[2] or gate.name != code
            or day != start.date() or start.tzinfo is None or at < start):
        raise ValueError("DAILY_REPORT_TICKET_INVALID")
    key = digest([code, ticket["day"], ticket["thread_id"], ticket["run_dir"], ticket["armed_at"]])
    # 结束钩子有独立的60秒上限，复用同一会话最近一次检查，保留检查时刻，不在此重扫长日志。
    if phase == "STOP" and previous.get("key") == key and previous.get("dispatch_audit"):
        audit = previous["dispatch_audit"]
    else:
        audit = audit_runs(at, ticket=ticket, home=audit_home,
                           start_day=max(FUND_SCHEDULE_START, day - timedelta(days=6)), end_day=day,
                           gate_base=gate.parent, check_power=phase == "ARM")
    report = {"version": 1, "key": key, "fund_code": code, "day": str(day), "phase": phase,
              "planned_at": due.isoformat(), "armed_at": start.isoformat(), "checked_at": at.isoformat(),
              "elapsed_seconds": int((at - start).total_seconds()), "dispatch_audit": audit,
              "warnings": list(audit["warnings"]), "stop_status": _final_status(ticket, record),
              "independent_rerun": bool(ticket.get("independent_rerun"))}
    resources = gate.parent.parent / "reports" / str(day) / "resource-usage.md"
    if resources.is_file():
        report["resource_report"] = resources.as_posix()
    if record and record.get("thread_id") == ticket["thread_id"] and record.get("continuation"):
        report["progress_check"] = {k: record["continuation"].get(k) for k in ("mode", "decision", "reason")}
    if ticket.get("work_guard"):
        from app.services.fund_daily_guard import current

        report["guard"] = current(gate, ticket)
    if not binding:
        report["binding_hash"] = digest(None)
        report["warnings"].append("NOT_BOUND")
        return report
    window = binding.get("window") or {}
    deadline = min(runtime_deadline(ticket), datetime.fromisoformat(window["deadline_at"])) if window.get(
        "deadline_at") else runtime_deadline(ticket)
    report.update(deadline_at=deadline.isoformat(), binding_hash=digest(binding))
    state_file = directory / "run.json"
    if not state_file.is_file():
        report["warnings"].append("STATE_MISSING")
        return report
    state = read(state_file)
    from app.services.fund_daily_stop_gate import single_scope_matches

    if not single_scope_matches(state, code) or binding != identity(state) or binding["day"] != ticket["day"]:
        report["warnings"].append("BATCH_MISMATCH")
        return report
    if not state["scope"]:
        report["no_position"] = True
        return report
    if "initialization_lock_wait_seconds" in state:
        report["lock_wait_seconds"] = state["initialization_lock_wait_seconds"]
    sample = directory / "worker-evidence" / code / "observations" / "discovery.json"
    if sample.is_file():
        discovery = read(sample)
        if (discovery.get("identity") == binding and discovery.get("fund_code") == code
                and discovery.get("evidence_eligible") is False and discovery.get("cutoff") == due.isoformat()
                and "shared_cache_hits" in discovery):
            report["shared_cache_hits"] = discovery["shared_cache_hits"]
    # 正式 verify 会在开启之后补齐半年取值日。新回执到齐时不可沿用开启时的待核结果。
    endpoints = (state.get("one_day_outcomes") or {}).get("natural_month_endpoints") or {}
    report["endpoint_hash"] = digest(endpoints.get("items", []))
    if (previous.get("key") == key and previous.get("binding_hash") == report["binding_hash"]
            and previous.get("endpoint_hash") == report["endpoint_hash"]):
        report["factor_history"] = previous.get("factor_history")
    # 不在结束钩子中查询业务数据库，重入沿用已核的同轮结果。
    if (phase in {"BOUND", "VERIFY"} and ticket["enabled"] and at < deadline
            and (not report.get("factor_history") or report["factor_history"].get("status") in WAITING)):
        try:
            report["factor_history"] = _history(code, binding, state, due)
        except OSError:
            raise
        except Exception as exc:
            report["factor_history"] = {"status": "UNAVAILABLE", "reason": type(exc).__name__}
    if not report.get("factor_history") or report["factor_history"].get("status") in WAITING:
        report["warnings"].append("HISTORY_UNAVAILABLE")
    try:
        _read_result(report, directory, binding, snapshot or {}, record or {},
                     market=state.get("scheduled_market_refresh"))
    except _REPORT_ERRORS as exc:
        report["warnings"].append("REPORT_DATA_UNAVAILABLE/" + type(exc).__name__)
    return report


def finalize_report(gate, ticket, at, record):
    """Stop 只更新同一份预制报告的状态和时刻。不再调度历史核查、解析原件或生成长报告。"""
    from app.services.fund_daily_execution_view import STOPS, _time

    path = report_path(gate, ticket)
    view = path.with_suffix(".md")
    if not path.is_file() or not view.is_file():
        return "DEFERRED_NO_REPORT"
    previous = read(path)
    key = digest([ticket["fund_code"], ticket["day"], ticket["thread_id"], ticket["run_dir"], ticket["armed_at"]])
    unbound = ticket.get("identity") is None
    # 旧版 ARM 报告未写空绑定的摘要。只允许同一会话、同一启动时刻的未绑定报告收尾。
    legacy = (unbound and previous.get("phase") == "ARM" and "binding_hash" not in previous
              and "NOT_BOUND" in previous.get("warnings", []))
    if previous.get("key") != key or (not legacy and previous.get("binding_hash") != digest(ticket.get("identity"))):
        return "DEFERRED_OTHER_BATCH"
    if unbound and (record.get("thread_id") != ticket["thread_id"] or record.get("identity")
                    or record.get("accepted") or "NOT_BOUND" not in previous.get("warnings", [])):
        return "DEFERRED_OTHER_BATCH"
    status = _final_status(ticket, record)
    if unbound and status.startswith("PAUSED_") and (ticket.get("enabled") is not False
            or ticket.get("paused_at") != record.get("checked_at") or ticket.get("pause_status") != status):
        return "DEFERRED_OTHER_BATCH"
    lines = view.read_text("utf-8").splitlines(keepends=True)
    if len(lines) < 3 or not lines[2].startswith("**结束钩子"):
        return "DEFERRED_REPORT_FORMAT"
    previous.setdefault("prepared_at", previous.get("checked_at"))
    seconds = int((at - datetime.fromisoformat(ticket["armed_at"])).total_seconds())
    previous.update(phase="STOP", stop_status=status, checked_at=at.isoformat(), elapsed_seconds=seconds,
                    stop_checked_at=at.isoformat(),
                    stop_invocation_id=record["invocation_id"])
    if record.get("continuation"):
        previous["progress_check"] = {k: record["continuation"].get(k) for k in (
            "mode", "decision", "reason", "next_step", "trigger", "retry_at")}
    lines[2] = f"**结束钩子　{STOPS.get(status, '未通过 ' + status)}**　北京时间 {_time(at.isoformat())}\n"
    if record.get("guard"):
        from app.services.fund_daily_execution_view import guard_line

        previous["guard"] = record["guard"]
        lines = [line for line in lines if not line.startswith("**本轮用量**")]
        lines.insert(3, guard_line(record["guard"]) + "\n")
    if unbound:
        previous["binding_hash"] = digest(None)
        if status in TERMINAL:
            from app.services.fund_daily_execution_view import markdown

            lines = [markdown(previous)]
    for index, line in enumerate(lines):
        if line.startswith("| 开启至本次检查 |"):
            lines[index] = f"| 开启至本次检查 | {seconds // 60} 分 {seconds % 60} 秒 |\n"
            break
    versioned_save(path, previous, share_materials=False)
    _publish(view, "".join(lines).encode("utf-8"), replace=True)
    return "SAVED"


def save_report(gate, ticket, at, *, phase, snapshot=None, record=None):
    """报告保存在钩子回执目录，绝不进入业务证据、冻结包或初始化目录。"""
    if not enabled(ticket):
        return None
    path = report_path(gate, ticket)
    previous = read(path) if path.is_file() else {}
    if previous.get("stop_status") in TERMINAL and phase != "STOP":
        return None
    report = build_report(gate, ticket, at, phase=phase, snapshot=snapshot, record=record, previous=previous)
    from app.services.fund_daily_execution_view import markdown

    body = markdown(report).encode("utf-8")
    versioned_save(path, report, share_materials=False)
    _publish(path.with_suffix(".md"), body, replace=True)
    return {"report": str(path.with_suffix(".md")), "warnings": report["warnings"],
            "stop_status": report["stop_status"], "history_status": (report.get("factor_history") or {}).get("status")}
