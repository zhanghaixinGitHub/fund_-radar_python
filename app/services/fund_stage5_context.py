"""T17。普通输入与专项资料分别核对。只有已验原件的编号才能作为精简输入中的事实依据。"""

import re
from datetime import date, datetime

from app.services.direction_1d_protocol import ZONE, canonical, digest
from app.services.fund_evidence_index import stamp
from app.services.fund_f04_archive import require

# 身份、版本和来源本身由四期冻结核验，不把路径、运行记录、网页正文等交给模型。
_METADATA = frozenset("""
fund_code information_cutoff as_of batch_id analysis_policy_version source_id product_family_id
retention_days materials_hash materials_path source_manifest fund_name f03_research evidence_facts
""".split())
_GROUPS = ("documents", "facts", "companies", "nav", "market", "inventory")
_DATES = ("window", "planning_window", "forecast_calendar_verified", "calendar_evidence",
          "latest_nav_date", "time_context")
_STRUCTURED = ("report", "comprehensive_coverage", "exposure_chain", "stock_market_applicable")
_PROTECTED = re.compile(
    r"(?:https?://|file:/{1,3}|[a-z]:[\\/]|\\\\[^\\]+\\|(?:^|[\s'\"(])/(?:home|users|tmp|mnt)/"
    r"|<(?:!doctype|html|script|body|iframe|head|table|div|svg|form)\b|bearer\s+"
    r"|(?:api[_-]?key|password|passwd|token|secret|cookie|authorization)\s*[:=])", re.I)
_KEY = re.compile(
    r"(?:password|passwd|secret|credential|token|api[_-]?key|cookie|authorization|account|owner_user"
    r"|(?:^|_)(?:url|uri|path|html|raw|body|logs?|headers?|full_text|request|response|history|pages?)(?:$|_content$))",
    re.I)


def safe_output(value):
    """检查整个结果及每段展开前的完整值。跨片段的链接、密钥也不得漏出。"""
    if isinstance(value, dict):
        for key, item in value.items():
            require(isinstance(key, str) and not _KEY.search(key) and not _PROTECTED.search(key), "PRIVATE_OUTPUT")
            safe_output(item)
    elif isinstance(value, (list, tuple)):
        for item in value:
            safe_output(item)
    elif isinstance(value, str):
        require(not _PROTECTED.search(value) and "\x00" not in value, "PRIVATE_OUTPUT")


def _before(value, cutoff):
    # 只有日期、缺时区、发布时间不明的记录均不能据此认定已公开。
    try:
        return bool(value) and stamp(value) <= cutoff
    except (AttributeError, TypeError, ValueError):
        return False


def _counts(data):
    return {key: len(data.get(key) or ()) for key in _GROUPS}


def _nav_known(row, cutoff, day):
    try:
        return _before(row.get("observed_at"), cutoff) and date.fromisoformat(row["nav_date"]) <= day
    except (KeyError, TypeError, ValueError):
        return False


def _date_review(data):
    # False、未核与缺日不能被真值过滤遗漏。
    window = data.get("window") or {}
    return (any(data.get(k) is not None for k in _DATES if k != "window")
            or bool(set(window) - {"base_nav_date", "target_nav_date"}))


def _market_review(data):
    proofs = {(r["field"], r["ref"]) for r in data.get("f03_research", {}).get("items", ())
              if r.get("receipt_id") and r.get("ref")}
    for name, quote in (data.get("market") or {}).items():
        ref = str(quote.get("source_ref", "")).rsplit(":", 1)[-1]
        if (("CLOSE:" + name, ref) not in proofs or quote.get("source_ref") != f"reference-quote:{name}:{ref}"
                or set(quote) != {"source_ref", "close", "previous_close", "date", "change_pct",
                                  "turnover_thousand_cny"}):
            return True
    return False


def project_ordinary(data):
    """旧包和现行包共用。只保留普通输入的检查结果，不把目录日期当作现行原件证明。"""
    cutoff = stamp(data["information_cutoff"])
    day = datetime.fromisoformat(cutoff).astimezone(ZONE).date()
    missing = set()
    counts = _counts(data)
    # 既有临时字段、新增的未知输入一律转回原包复核，不用一个总摘要签发等价。
    unknown = set(data) - _METADATA - set(_GROUPS + _DATES + _STRUCTURED)
    if unknown:
        missing.add("UNMAPPED_INPUT")
    sections = {key: digest(data[key]) for key in _GROUPS + _DATES + _STRUCTURED if key in data}
    result = dict(counts=counts, sections=sections, unmapped=len(unknown),
                  unverified_only=True, evidence_eligible=False)
    if unknown:
        result["unmapped_hash"] = digest({key: data[key] for key in unknown})
    if "f03_research" in data:
        from app.services.prediction_v2_baseline import baseline_ready

        result["baseline_ready"] = baseline_ready(data)
        if not result["baseline_ready"]:
            missing.add("BASELINE_NOT_READY")
    docs = data.get("documents") or ()
    result["document_times"] = dict(before_or_at=sum(_before(d.get("available_at"), cutoff) for d in docs))
    result["document_times"]["unproved_or_late"] = len(docs) - result["document_times"]["before_or_at"]
    facts = data.get("facts") or {}
    result["required_facts"] = sum(isinstance(row, dict) and bool(row.get("required_in_analysis"))
                                   for row in facts.values())
    result["nav_known"] = sum(_nav_known(row, cutoff, day) for row in data.get("nav") or ())
    report = data.get("report") or {}
    if report:
        try:
            end, published = (date.fromisoformat(report[k]) for k in ("endDate", "publishedDate"))
            if end <= published < day:
                result["report"] = dict(period=str(end), published_day=str(published), age_days=(day-end).days)
        except (KeyError, ValueError, TypeError):
            pass
    for key in ("documents", "facts", "companies", "nav", "inventory"):
        if counts[key]:
            missing.add("RECONCILE_" + key.upper())
    # 未经专项回执证明的数据只留数量及版本。包括旧目录、披露权重、普通行情及独立日历说明。
    if any(data.get(k) is not None for k in _STRUCTURED):
        missing.add("RECONCILE_COVERAGE")
    if _date_review(data):
        missing.add("RECONCILE_DATES")
    if _market_review(data):
        missing.add("RECONCILE_MARKET")
    result["blockers"] = sorted(missing)
    return result


def verify_ordinary(data, summary):
    """与原始分区逐个核对类别和版本，未知项不能消失。"""
    require(summary["counts"] == _counts(data) and summary["evidence_eligible"] is False
            and summary["unverified_only"] is True, "ORDINARY_COUNTS")
    expected = project_ordinary(data)
    others = set(data) - _METADATA - set(summary["sections"])
    require(not others.intersection(_GROUPS + _DATES + _STRUCTURED)
            and set(summary["sections"]) <= set(_GROUPS + _DATES + _STRUCTURED)
            and summary["sections"] == expected["sections"]
            and len(others) == summary["unmapped"]
            and (not others or ("UNMAPPED_INPUT" in summary["blockers"]
                 and summary["unmapped_hash"] == digest({k: data[k] for k in others}))), "ORDINARY_SECTIONS")
    for key in ("documents", "facts", "companies", "nav", "inventory"):
        require(not summary["counts"][key] or "RECONCILE_" + key.upper() in summary["blockers"], "ORDINARY_MISSING")
    require((not _date_review(data) or "RECONCILE_DATES" in summary["blockers"])
            and (not _market_review(data) or "RECONCILE_MARKET" in summary["blockers"])
            and (not any(data.get(k) is not None for k in _STRUCTURED)
                 or "RECONCILE_COVERAGE" in summary["blockers"]), "ORDINARY_MISSING")
    require(canonical(summary) == canonical(expected), "ORDINARY_SUMMARY")
    return dict(sections=len(summary["sections"]), unmapped=len(others), rows=sum(summary["counts"].values()),
                version=digest(summary))


def index_items(items):
    """每种复查条件和七项影响只存一次，已核与待核都保留。"""
    from app.services.fund_f04_brief import text

    templates, details, by_content = {}, {}, {}
    for item in items:
        template = {k: text(item[k], 512) for k in ("phase", "status", "reason", "next", "recheck")}
        template["effects"] = {k: [v["priority"], v["effect"], text(v["reason"], 512)]
                               for k, v in item["effects"].items()}
        number = by_content.setdefault(digest(template), str(len(templates) + 1))
        templates[number] = template
        details[item["id"]] = [number, item.get("event_at"), item.get("ref")]
    return dict(details=details, templates=templates)


def compact_gaps(info):
    """由编号还原待核行，逐项比对成功后才省略重复的七项解释。"""
    gaps = {}
    for key, row in info["gaps"].items():
        number = info["details"][key][0]
        template = info["templates"][number]
        require(row == dict(template, field=row["field"],
                            effects={k: v for k, v in template["effects"].items() if v[1] != "NONE"}),
                "GAP_CHANGED")
        gaps[key] = dict(field=row["field"], template=number)
    info["gaps"] = gaps


def comparison_status(packet, *, trial_checked):
    """这里只回答对应资料能否用于对照，不能用对照状态取代正式业务验收或授权。"""
    reasons = set(packet["ordinary"]["blockers"])
    if not trial_checked:
        reasons.add("TRIAL_UNCHECKED")
    if packet["needs_review"]:
        reasons.add("REFERENCES_INCOMPLETE")
    if any(row["deferred"] for row in packet["evidence"].values()):
        reasons.add("EXPANSION_REQUIRED")
    if any(row["blocked"] for row in packet["impacts"].values()):
        reasons.add("UNRESOLVED_IMPACT")
    if packet["pending"] or packet["gaps"] or packet["specialty_gaps"]:
        reasons.add("PENDING_EVIDENCE")
    return dict(status="FULL_REQUIRED" if reasons else "AWAITING_APPROVAL", blockers=sorted(reasons),
                switch_approved=False, active_input="FULL")
