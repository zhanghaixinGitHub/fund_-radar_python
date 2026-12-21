"""按资料类型安排复查。昨日原件只用来定位，本轮仍须查变并接受独立验收。"""

from collections import Counter
from datetime import date, datetime, timedelta
from functools import lru_cache
from hashlib import sha256
from pathlib import Path
from urllib.parse import urlsplit

from app.services.direction_1d_protocol import ZONE, digest
from app.services.fund_daily_evidence import validate_supplement_sources
from app.services.fund_daily_scope import single_run_name
from app.services.fund_daily_topics import OPTIONAL, active
from app.services.fund_exposure_common import PROJECT, read
from app.services.material_file_access import original_bytes, physical_path
from app.services.prediction_daily_guidance import scheduled_information_cutoff


def cadence(field, profile, window, use=None):
    """按业务含义分流，混合项只减少稳定部分的重复计算，行情和事件每天照查。"""
    if field == OPTIONAL:
        return "OPTIONAL", "有合格历史盘中快照才核对，不影响正式行情取证"
    if field.startswith("outcome_"):
        return "DUE", "只查已到实际结果日的预测和过去未核清的结果，不用预计日期结算"
    if field.startswith("advice_"):
        return "LIVE", "每轮重读本人最新账本、交易条件或本批次结果"
    retirement = profile.get("retired_market_references", {}).get(field.removeprefix("CLOSE:"))
    if field == "换股及终止上市证券的流动性证据" or (
        field.startswith("CLOSE:") and retirement
        and retirement["effective_date"] <= window["base_nav_date"]
    ):
        return "FOLLOW_UP", "已核清的换股或摘牌只查后续公告、到账和新变化，未解决的继续跟进"
    if field in {"rating_management", "rating_cost", "fund_profile"}:
        return "ON_CHANGE", "每日查变更和生效日，任职、策略、费率或适用口径变动时重新核对"
    if field == "VALUATION_CALENDAR":
        return "CONTRACT", "每天核实际交易日和临时安排，合同只在修订、更正或生效段变化时重读"
    if field == "MATERIALS" or field.startswith("TARGET:") or field in {
        "analysis_allocation", "prediction_exposure", "analysis_concentration",
    }:
        return "DISCLOSURE", "每日查新披露及更正，持仓变动时重算权重，行情、报告年龄及交易风险仍按本轮核对"
    if field in {"analysis_earnings", "analysis_operations", "discovery_companies"}:
        return "FILING", "每天查经营进展、预告、指引和价格，财报发布或更正时重算完整财务数据"
    if field.startswith("rating_") or field == "analysis_peers" or (use or "").startswith("评分"):
        return "MONTHLY", "新评分月、比较组变化或关键资料变化时重算，每日核对新证据和未解决的缺口"
    if field in {"NOTICES", "prediction_company_news", "analysis_events", "discovery_articles",
                 "discovery_policy", "discovery_research", "discovery_discussion"}:
        return "DAILY_CHANGES", "每天查新增、更正及仍在影响本期的进展，讨论只作汇总线索"
    return "DAILY", "按本轮实际日期和截点重新核实，不能沿用上轮结论"


def _previous(directory, state, code, day):
    """只看紧邻的正常单基金批次，不遍历历史，不跨账户、跨批次拼接。"""
    from app.services.fund_daily_prediction import supplement_run_id

    root = directory.parent / single_run_name(day, code)
    if not (root / "run.json").is_file():
        return {}
    previous = read(root / "run.json")
    job = supplement_run_id(previous)
    window = previous["window"]
    cutoff = scheduled_information_cutoff(window, code)
    if (not job or not state.get("owner_user_id") or previous.get("owner_user_id") != state["owner_user_id"]
            or previous.get("scope") != [code] or cutoff.date() != day or not active(code, window)):
        return {}
    catalog = read(root / "supplement-catalog.json")
    ledger = read(root / "supplement-funds" / (code + ".json"))
    if (ledger.get("fund_code") != code or ledger.get("day") != day.isoformat()
            or any(x["job_id"] != job or x["window"] != window for x in (catalog, ledger))):
        return {}
    tasks, rows = catalog["tasks"], ledger["items"]
    task_by_field = {task["field"]: task for task in tasks}
    counts = Counter(row["field"] for row in rows)
    task_counts = Counter(task["field"] for task in tasks)
    return {
        row["field"]: (row, task_by_field[row["field"]], cutoff, root)
        for row in rows
        if counts[row["field"]] == task_counts[row["field"]] == 1 and row.get("fund_code") == code
        and task_by_field[row["field"]].get("fund_code") == code
        and task_by_field[row["field"]].get("required_date") == row.get("required_date")
    }


def _instant(value):
    instant = datetime.fromisoformat(value)
    if instant.tzinfo is None:
        raise ValueError("DAILY_REFRESH_TIMEZONE_REQUIRED")
    return instant.astimezone(ZONE)


def _input_version(task, profile, state):
    # 不把每天滚动的时间、执行状态或昨日结论放入稳定版本。
    fund = state.get("funds", {}).get(task["fund_code"], {})
    return digest({
        "task": {k: task.get(k) for k in ("field", "use", "item", "verification", "collection", "check_key")},
        "profile": {k: profile.get(k) for k in ("name", "benchmark", "report_source", "contract_source",
                                                "valuation_policy", "analysis_rules", "retired_market_references")},
        "reports": (profile.get("market_portfolio") or {}).get("reports"),
        "report_id": (fund.get("latest_report") or {}).get("id"),
        "calendar": state["window"].get("calendar_version") if task["field"] == "VALUATION_CALENDAR" else None,
    })


def _source_hashes(row):
    return sorted({value for source in row.get("public_sources") or []
                   if isinstance(source, dict) and (value := source.get("raw_sha256")
                                                    or (source.get("raw_source") or {}).get("sha256"))})


def _candidate(previous, task, plan, cutoff, proof_bytes):
    from app.services.fund_daily_profiles import VERIFIED_SOURCE_RESULTS

    if not previous:
        return None
    row, old_task, old_cutoff, old_dir = previous
    if (row.get("status") not in VERIFIED_SOURCE_RESULTS or not row.get("observations")
            or row["observations"].get("gap_effect") == "BLOCK"
            or row.get("material_change") or task.get("material_change")
            or (old_task.get("refresh_plan") or {}).get("input_hash") != plan["input_hash"]
            or not row.get("public_sources") or not row.get("evidence_sha256")
            or not row.get("evidence_ref") or not row.get("attempted_at")):
        return None
    # 专项比较组的 required_date 是每日观察日，月评条目的 required_date 才是评分月末。
    scoring = (task.get("use") or "").startswith("评分") or task["field"].startswith("rating_")
    if plan["frequency"] == "MONTHLY" and (
        old_cutoff.date().replace(day=1) != cutoff.date().replace(day=1)
        or scoring and task.get("required_date") != old_task.get("required_date")
    ):
        return None
    if (old_task.get("information_cutoff") and _instant(old_task["information_cutoff"]) != old_cutoff
            or _instant(row["attempted_at"]).date() != old_cutoff.date()):
        return None
    for source in [row["observations"], *row["public_sources"]]:
        if until := source.get("valid_until"):
            if (len(until) == 10 and date.fromisoformat(until) < cutoff.date()
                    or len(until) != 10 and _instant(until) < cutoff):
                return None
    proof = (PROJECT / row["evidence_ref"]).resolve()
    if (not proof.is_relative_to(PROJECT.parent) or "supplement-funds" in proof.parts
            or not physical_path(proof).is_file()):
        return None
    raw, checksum = proof_bytes(proof)
    if checksum != row["evidence_sha256"]:
        return None
    # 即使原评分项没有强制截点，也只给出能证明确已在原轮公开的原件。
    validate_supplement_sources(row, task["fund_code"], old_cutoff, proof, raw)
    validate_reuse(old_dir, old_task, row, old_cutoff)
    return {"day": old_cutoff.date().isoformat(), "evidence_sha256": checksum, "evidence_ref": str(proof),
            "source_hashes": _source_hashes(row)}


def plan_tasks(directory, state, code, profile, tasks):
    """给清单加入本轮动作，不自动打勾、不复制旧观察或旧方向。"""
    if not active(code, state["window"]) or state.get("scope") != [code]:
        return
    cutoff = scheduled_information_cutoff(state["window"], code)
    invalid = (ValueError, KeyError, TypeError, AttributeError, FileNotFoundError)
    try:
        previous = _previous(directory, state, code, cutoff.date() - timedelta(days=1))
    except invalid:
        previous = {}

    @lru_cache(maxsize=3)
    def proof_bytes(path):
        raw = original_bytes(path)
        return raw, sha256(raw).hexdigest()

    for task in tasks:
        field = task["field"]
        frequency, note = cadence(field, profile, state["window"], task.get("use"))
        plan = task["refresh_plan"] = {"frequency": frequency, "action": frequency, "instruction": note}
        if frequency in {"DAILY", "DAILY_CHANGES", "DUE", "LIVE", "OPTIONAL"}:
            continue
        plan.update(action="FULL_REVIEW", input_hash=_input_version(task, profile, state))
        try:
            candidate = _candidate(previous.get(field), task, plan, cutoff, proof_bytes)
        except invalid:
            candidate = None
        if candidate:
            plan.update(action="CHECK_CHANGES", candidate=candidate,
                        reuse_rule="先查新增、更正和生效期。沿用昨日原证据须在 observations.refresh_check "
                                   "填 status=UNCHANGED、checked_at、through、url、check_ref、check_sha256。")
        else:
            plan["instruction"] += "。首次、版本变化、已到期或缺少可核原件，本轮重新核对"


def same_candidate(task, row):
    """验收和同版统计均比较凭证和底层原件，排除换壳的汇总文件。"""
    candidate = (task.get("refresh_plan") or {}).get("candidate")
    if not candidate:
        return False
    source_hashes = candidate.get("source_hashes") or [candidate["evidence_sha256"]]
    return row.get("evidence_sha256") == candidate["evidence_sha256"] or _source_hashes(row) == source_hashes


def validate_reuse(directory, task, row, cutoff):
    """相同原件不可只换今天的日期。查变响应只证明查过，不作为正式预测依据。"""
    if not same_candidate(task, row):
        return
    candidate = task["refresh_plan"]["candidate"]
    source_hashes = candidate.get("source_hashes") or [candidate["evidence_sha256"]]
    details = row.get("observations")
    check = details.get("refresh_check") if isinstance(details, dict) else None
    if not isinstance(check, dict):
        raise ValueError("DAILY_REFRESH_CHECK_REQUIRED")
    try:
        checked = _instant(check["checked_at"])
        url = urlsplit(check["url"])
        location = Path(check["check_ref"])
        root = (directory / "worker-evidence" / task["fund_code"] / "observations").resolve()
        path = (directory / location).resolve()
        if (check.get("status") != "UNCHANGED" or row.get("status") != "REUSED_VERIFIED"
                or not cutoff <= checked <= _instant(row["attempted_at"])
                or checked.date() != cutoff.date()
                or _instant(check["through"]) != cutoff or url.scheme not in {"http", "https"}
                or not url.hostname or url.username or url.password or not root.is_relative_to(directory.resolve())
                or not path.is_relative_to(root) or path.name.lower() == "discovery.json"
                or not physical_path(path).is_file() or check["check_sha256"] == row["evidence_sha256"]
                or check["check_sha256"] in source_hashes):
            raise ValueError("DAILY_REFRESH_CHECK_INVALID")
        raw = original_bytes(path)
        if not raw.strip() or sha256(raw).hexdigest() != check["check_sha256"]:
            raise ValueError("DAILY_REFRESH_CHECK_INVALID")
    except (KeyError, TypeError, ValueError, AttributeError, FileNotFoundError) as error:
        raise ValueError("DAILY_REFRESH_CHECK_INVALID") from error
