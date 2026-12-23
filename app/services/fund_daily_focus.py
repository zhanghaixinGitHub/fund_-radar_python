"""只读定位原批次和单项回执。008888 可复算本机已有原件，不派工、不替代正式验收。"""

import json
import os
import re
from collections import Counter
from datetime import datetime
from pathlib import Path

from app.services.direction_1d_protocol import digest
from app.services.fund_daily_budget import runtime_deadline
from app.services.fund_daily_commander import identity
from app.services.fund_daily_guard import summary
from app.services.fund_daily_profiles import VERIFIED_SOURCE_RESULTS
from app.services.fund_daily_quality import CODES
from app.services.fund_exposure_common import PROJECT, now, read
from app.services.fund_f03_preparation import scope_of

PAGE = 10
OUTPUT_LIMIT = 4096


def _json(result):
    return json.dumps(result, ensure_ascii=False, separators=(",", ":"))


def encode(result):
    """正式命令与隔离复算以同一份完整输出计字节，超出硬上限仍拒绝返回。"""
    payload = _json(result)
    if len(payload.encode("utf-8")) > OUTPUT_LIMIT:
        raise ValueError("FOCUS_OUTPUT_LIMIT")
    return payload


def output_bytes(result):
    return len(_json(result).encode("utf-8"))


def _fits(result):
    return output_bytes(result) <= OUTPUT_LIMIT


def short_view(result):
    """仅调整展示。原版本覆盖全部回执，不能裁掉计时、许可、绑定和停止提示。"""
    local = result.get("local")
    if not local or _fits(result):
        return result
    result = dict(result, local=dict(local))
    local = result["local"]
    if local.get("part") == "documents":
        # 明细只展示能容纳的前几条，保留总数、未通过标记和完整版本。
        values = local["summary"] = dict(local["summary"])
        rows = values["items"] = list(values.get("items", []))
        values["truncated"] = True
        while rows and not _fits(result):
            rows.pop()
        for key in ("sources", "portfolio", "impacts"):
            if _fits(result):
                break
            values.pop(key, None)
        return result
    if "documents" in local:
        local["documents"] = {k: v for k, v in local["documents"].items() if k not in ("as_of", "impacts")}
        if _fits(result):
            return result
    if "signals" in local:
        # 先去除与 signals 重复的可选概览，保留五日行情和按项查询。
        original = dict(local)
        for key in ("negative_cash", "pe_ttm_if_shares_unchanged", "covered_pct", "fundamentals"):
            local.pop(key, None)
            if _fits(result):
                return result
        original.pop("signals")
        result["local"] = local = original
        if _fits(result):
            return result
    if local.get("part") == "round":
        values = local["summary"] = dict(local["summary"])
        if checks := values.get("local_checks"):
            from app.services.fund_008888_supplement_review import highlights

            values["local_checks"] = highlights(checks)
            if _fits(result):
                return result
            values["local_checks"] = {"groups": sorted(checks), "query": "--section local --field checks"}
        # 月评缺项和账户限制的长度随月份、实际账户而变。只折叠可独立重读的部分。
        for part, keep in (("rating", ("month", "kind", "score", "pending", "previous_checked")),
                           ("account", ("positive", "available", "advice_only", "execution_approved", "pending"))):
            if _fits(result):
                return result
            if part in values:
                values[part] = {k: values[part][k] for k in keep if k in values[part]}
                values[part]["query"] = f"--section local --field round.{part}"
    elif local.get("part") == "checks":
        local["summary"] = {"groups": sorted(local["summary"]), "query": "--section local --field checks.<group>"}
    elif "query" in local:
        # 分项超长时仍可按原入口查看，不能把缺省项解释为已经核齐。
        result["local"] = {k: local[k] for k in ("version", "formal", "query", "limits", "documents") if k in local}
        result["local"]["review"] = "概览过长，请按分项查看。"
    return result


def _existing_only(guard):
    return guard.get("supplement_closed") or guard.get("supplement_allowed") is False


def header(fund_code, day, ticket, guard):
    stopped = ticket != "BOUND" or guard.get("stop_new_work") or str(guard.get("status")).startswith("PAUSED_")
    action = "STOP" if stopped else "EXISTING_ONLY" if _existing_only(guard) else (
        f"fund_daily_gate --action check --fund-code {fund_code}"
    )
    return dict(fund_code=fund_code, day=day, ticket=ticket, guard=guard, read_only=True, before_new_work=action)


def _guard(directory):
    keys = ("status", "stop_new_work", "reason", "total_tokens", "limit_tokens", "meter", "checked_at",
            "field", "next_step", "trigger", "retry_at", "supplement_deadline_at", "supplement_closed",
            "supplement_allowed", "dispatch_allowed", "remaining_tokens", "estimated_next_tokens",
            "reserve_tokens", "new_work_tokens")
    data = summary(directory, at=now())
    return {k: data[k] for k in keys if k in data}


def _ticket(directory, binding, code):
    path = PROJECT / ".local-runs/daily-recovery/funds" / code / "armed.json"
    ticket = read(path) if path.is_file() else {}
    if (ticket.get("fund_code") != code or ticket.get("identity") != binding
            or ticket.get("run_dir") != str(directory) or ticket.get("day") != binding["day"]):
        return "UNBOUND"
    if ticket.get("enabled") is not True:
        return ticket.get("pause_status") or "CLOSED"
    marker_path = path.with_name("active-session.json")
    marker = read(marker_path) if marker_path.is_file() else {}
    if any(marker.get(k) != ticket[k] for k in ("fund_code", "day", "armed_at", "enabled", "thread_id")):
        return "UNBOUND"
    at = now()
    if at < datetime.fromisoformat(ticket["armed_at"]) or at >= min(
        runtime_deadline(ticket), datetime.fromisoformat(binding["window"]["deadline_at"]),
    ):
        return "EXPIRED"
    if not ticket.get("thread_id") or ticket["thread_id"] != os.getenv("CODEX_THREAD_ID"):
        return "OTHER_SESSION"
    return "BOUND"


def _index(rows, code):
    index = {(r["field"], r.get("required_date")): r for r in rows}
    if len(rows) != len(index) or any(r["fund_code"] != code for r in rows):
        raise ValueError("FOCUS_ROWS_MISMATCH")
    return index


def _reference(row):
    ref = row.get("evidence_ref")
    if not ref or row["status"] == "NOT_ATTEMPTED":
        return None
    path = PROJECT / ref
    if not path.is_relative_to(PROJECT) or ".." in path.parts or len(ref) > 480 or "://" in ref or "?" in ref:
        return "CHECK_ORIGINAL_LEDGER"
    return path.relative_to(PROJECT).as_posix()


def _excerpt(value):
    # 只展示已落盘的短说明，不带网址参数和采集凭据。
    value = " ".join(str(value or "").split())
    if re.search(r"(?i)token|password|secret|authorization|api[_-]?key|://\S*[?@]", value):
        return "[已隐藏，请在本机核对来源]"
    return value[:140] + ("…" if len(value) > 140 else "")


def _documents(directory, cutoff, *, expand):
    """仅展示本轮截点前的巡检线索。目录标题和核验计数不能代替正式原件签收。"""
    from app.services.fund_008888_document_watch import daily_view

    try:
        data = daily_view(directory, cutoff, expand=expand)
        if not data or datetime.fromisoformat(data["as_of"]) >= cutoff:
            return {}
        result = {k: data[k] for k in ("as_of", "new", "revised", "verified", "pending", "gaps", "impacts", "version")}
        result["evidence_eligible"] = False
        if expand:
            result["sources"] = {k: _excerpt(v) for k, v in data.get("sources", {}).items()}
            result["portfolio"] = {k: v for k, v in data.get("portfolio", {}).items()
                                   if k in ("period", "changed", "count", "status")}
            fields = ("entity", "kind", "title", "status", "reason", "published_on", "change", "doc_id", "impact")
            result["items"] = [{k: _excerpt(row[k]) for k in fields if k in row} for row in data.get("items", [])]
        else:
            result["query"] = "--section local --field documents"
        return result
    except (AttributeError, KeyError, TypeError, ValueError, FileNotFoundError):
        # 只隔离这份参考资料，不能抹去已读回的行情、持仓等摘要。
        return {"review": "公告及政策记录需复核", "evidence_eligible": False}


def _detail(item, task):
    return {
        "field": item["field"], "required_date": item.get("required_date"), "status": item["status"],
        "cutoff": task.get("information_cutoff"), "affects": task.get("affects"),
        "evidence_ref_from_python_root": _reference(item), "evidence_sha256": item.get("evidence_sha256"),
        "receipt_text_only": {k: _excerpt(item.get(k) or task.get(k)) for k in ("summary", "next_source")},
    }


def overview_counts(rows):
    missing = [r for r in rows if r["status"] not in VERIFIED_SOURCE_RESULTS]
    groups = Counter(re.split("[:_]", r["field"], maxsplit=1)[0] for r in missing)
    return dict(receipt_counts=dict(Counter(r["status"] for r in rows)), gap_count=len(missing),
                gap_groups=dict(groups.most_common(12)), first_gap=missing[0]["field"] if missing else None)


def focus(run_dir, fund_code, *, section="overview", offset=0, field=None, required_date=None, if_version=None):
    directory = Path(run_dir).resolve()
    if fund_code not in CODES or not directory.is_relative_to(PROJECT / ".local-runs"):
        raise ValueError("FOCUS_SCOPE")
    if (section not in ("overview", "gaps", "local") or offset < 0 or (offset and section != "gaps")
            or (field and section == "gaps") or (required_date and not field)):
        raise ValueError("FOCUS_QUERY")
    if section == "local":
        from app.services.fund_008888_supplement_review import CHECK_GROUPS

        allowed = {None, "market", "valuation", "companies", "nav", "fees", "rolling", "fundamentals", "documents",
                   "round", "round.rating", "round.account", "checks", *("checks." + k for k in CHECK_GROUPS)}
        if fund_code != "008888" or required_date or field not in allowed:
            raise ValueError("FOCUS_QUERY")
    state = read(directory / "run.json")
    scope, binding = scope_of(state), identity(state)
    if scope.fund_code != fund_code:
        raise ValueError("FOCUS_FUND_MISMATCH")
    catalog = read(directory / "supplement-catalog.json")
    ledger = read(directory / "supplement-funds" / f"{fund_code}.json")
    if (ledger["fund_code"] != fund_code or ledger["day"] != binding["day"]
            or any(doc[k] != binding[k] for doc in (ledger, catalog) for k in ("job_id", "window"))):
        raise ValueError("FOCUS_BATCH_MISMATCH")
    tasks, entries = _index(catalog["tasks"], fund_code), _index(ledger["items"], fund_code)
    if not tasks or tasks.keys() != entries.keys():
        raise ValueError("FOCUS_LEDGER_MISMATCH")

    guard, ticket = _guard(directory), _ticket(directory, binding, fund_code)
    saved = directory / "commander-next.json"
    snapshot = read(saved) if saved.is_file() else {}
    if snapshot and (snapshot.get("identity") != binding
                     or [r["fund_code"] for r in snapshot["funds"]] != [fund_code]):
        raise ValueError("FOCUS_COMMANDER_MISMATCH")
    result = header(fund_code, binding["day"], ticket, guard)
    blocked = result["before_new_work"] == "STOP"
    if section == "local":
        result["cutoff"] = scope.cutoff
    elif field:
        keys = [k for k in entries if k[0] == field and (not required_date or k[1] == required_date)]
        if len(keys) != 1:
            raise ValueError("FOCUS_FIELD_UNKNOWN_OR_REQUIRES_DATE")
        result["item"] = _detail(entries[keys[0]], tasks[keys[0]])
        if not blocked and fund_code == "008888" and guard.get("supplement_deadline_at"):
            from app.services.fund_008888_local import sections_for
            from app.services.fund_008888_supplement_review import RECHECK

            if parts := sections_for(field):
                result["item"]["local_sections"] = parts
            item = entries[keys[0]]
            observations = item.get("observations")
            details = observations.get("details") if isinstance(observations, dict) else None
            automatic = item.get("auto_receipt") or (isinstance(details, dict) and details.get("local_review"))
            if (field in RECHECK and item["status"] not in VERIFIED_SOURCE_RESULTS
                    and not _existing_only(guard) and automatic):
                result["item"]["remaining_check"] = RECHECK[field]
                result["item"]["repeat_same_evidence"] = False
    elif section == "gaps":
        missing = [r for r in entries.values() if r["status"] not in VERIFIED_SOURCE_RESULTS]
        result["gaps"] = [{k: r.get(k) for k in ("field", "required_date", "status")}
                          for r in missing[offset:offset + PAGE]]
        result["next_offset"] = offset + PAGE if offset + PAGE < len(missing) else None
    else:
        result.update(cutoff=scope.cutoff, **overview_counts(entries.values()))
        if snapshot:
            row = snapshot["funds"][0]
            result["last_commander"] = {k: row.get(k) for k in (
                "counts", "missing_horizons", "rating_delivered", "predictions_delivered", "advice_delivered")}
            if not blocked and not (_existing_only(guard) and row.get("action") in {
                "DISPATCH", "RETURN_TO_WORKER", "WAITING", "REPAIR_RECEIPTS"
            }):
                result["last_commander"]["action"] = row.get("action")

    if (not blocked and fund_code == "008888" and guard.get("supplement_deadline_at")
            and (section == "local" or (section == "overview" and not field))):
        from app.services.fund_008888_local import daily

        cutoff = datetime.fromisoformat(scope.cutoff)
        end = min(now(), datetime.fromisoformat(guard["supplement_deadline_at"]))
        try:
            if section == "local" and field == "documents":
                details = _documents(directory, cutoff, expand=True)
                result["local"] = dict(part=field, formal=False, version=digest(details), summary=details or {
                    "review": "本轮截点前没有可核的公告及政策记录", "evidence_eligible": False})
            elif section == "local" and field and field.startswith("checks"):
                from app.services.fund_008888_supplement_review import checks_view

                result["local"] = checks_view(state, ledger["items"], field)
            elif section == "local" and field and field.startswith("round"):
                from app.services.fund_008888_round_inputs import daily_view

                if field == "round":
                    result["local"] = daily_view(directory, cutoff, end)
                else:
                    result["local"] = daily_view(directory, cutoff, end, part=field.split(".")[1])
            else:
                result["local"] = daily(directory, cutoff, end, field)
        except ValueError:
            result["local"] = {"formal": False, "review": "本轮原件存在冲突或尚未核齐。"}
        if not field and (docs := _documents(directory, cutoff, expand=False)):
            # 同数量的更正也必须改变版本，避免 --if-version 误报未变化。
            local = dict(result["local"])
            local["version"] = digest([local.get("version"), docs])
            docs.pop("version", None)
            result["local"] = dict(local, documents=docs)
        # 计算期间可能触及截止或该轮已结束。短摘要不得继续给出旧派工提示。
        guard, ticket = _guard(directory), _ticket(directory, binding, fund_code)
        result.update(header(fund_code, binding["day"], ticket, guard))
        if result["before_new_work"] == "STOP":
            result.pop("local", None)
        if result["before_new_work"] in ("STOP", "EXISTING_ONLY"):
            result.get("last_commander", {}).pop("action", None)

    # 查询版本不替代进展识别。保留完整回执和清单的摘要，避免同数量换证据时误报未变。
    # 用量会随每次查询变化，业务版本仅随证据、阶段或是否允许继续而变化。
    counters = {"checked_at", "total_tokens", "remaining_tokens", "estimated_next_tokens",
                "reserve_tokens", "new_work_tokens"}
    stable_guard = {k: v for k, v in guard.items() if k not in counters}
    stable = {**result, "guard": stable_guard}
    if section == "local" and (field or "").startswith("round") and result.get("local", {}).get("version"):
        stable["local"] = {"version": result["local"]["version"]}
    result["version"] = digest([binding, section, offset, field, required_date, ledger, catalog, stable])
    if result["version"] == if_version:
        return {"unchanged": True, **{k: result[k] for k in (
            "fund_code", "ticket", "before_new_work", "version")}, "guard": guard}
    return short_view(result)
