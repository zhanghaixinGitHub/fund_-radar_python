"""按冻结输入重算基金专项分析，逐周期把资料缺口关联到可核查的反向情形。"""

from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime

from app.services.direction_1d_protocol import digest
from app.services.fund_daily_topics import TOPICS, active
from app.services.prediction_daily_guidance import scheduled_information_cutoff

VERSION = "FUND_ANALYSIS_20261217"
PERIODS = ("T1", "T5_V1", "T20_V1", "M6_V1")
INPUTS = {"002112": {"allocation"}, "008888": {"risk_refs", "portfolio", "operations"},
          "017437": {"intraday", "corporate_actions"}}
_CACHE = ContextVar("fund_analysis_by_pass", default=None)


@contextmanager
def analysis_pass():
    """同一次四周期审阅复用相同冻结数据的计算。发布、正式读回分别重新核原件。"""
    token = _CACHE.set({})
    try:
        yield
    finally:
        _CACHE.reset(token)


def _compute(code, data, cutoff, inputs):
    if code == "002112":
        from app.services.fund_daily_allocation import analyze
    elif code == "008888":
        from app.services.fund_daily_chip_risk import analyze
    else:
        from app.services.fund_daily_us_analysis import analyze
    return analyze(data, cutoff, analysis=inputs)


def calculate(data, inputs=None):
    code = data["fund_code"]
    window = data.get("planning_window") or data.get("window")
    if not active(code, window):
        raise ValueError("DAILY_ANALYSIS_OUTSIDE_PILOT")
    cutoff = scheduled_information_cutoff(window, code)
    if datetime.fromisoformat(data["information_cutoff"]) != cutoff:
        raise ValueError("DAILY_ANALYSIS_CUTOFF_CHANGED")
    if inputs is None:
        inputs = data.get("daily_analysis_inputs") or {}
    if not isinstance(inputs, dict) or not set(inputs) <= INPUTS[code]:
        raise ValueError("DAILY_ANALYSIS_INPUT_FIELDS")
    key = (id(data), code, cutoff, digest(inputs))
    cache = _CACHE.get()
    if cache is not None and key in cache and cache[key][0] is data:
        return cache[key][1]
    metrics = _compute(code, data, cutoff, inputs)
    if "f03_research" in data:
        from app.services.fund_f03_impact import report

        metrics = dict(metrics, f03=report(data))
    value = {"version": VERSION, "fund_code": code, "cutoff": cutoff.isoformat(), "metrics": metrics}
    value["basis_hash"] = digest({"analysis": value, "inputs": inputs})
    if cache is not None:
        cache[key] = data, value
    return value


def metric_gaps(report, horizon):
    return {"metric." + key for key in report["metrics"].get("gaps", [])
            if not key.startswith("ALLOCATION_ASSUMPTION_") or key == "ALLOCATION_ASSUMPTION_" + horizon}


def limited_topics(report):
    """计算未取得关键资料时，相应专项不能仅凭人工勾选变成已核实。"""
    gaps = set(report["metrics"].get("gaps", []))
    groups = {
        "002112": {"allocation": ("ALLOCATION_REPORT", "ALLOCATION_LOWER_BOUND", "ALLOCATION_HIGHER_BOUND"),
                   "bonds": ("ALLOCATION_BOND", "ALLOCATION_REPORT")},
        "008888": {"risk": ("CHIP_ALIGNED", "CHIP_RISK", "CHIP_DOWNSIDE"),
                   "breadth": ("CHIP_BREADTH", "CHIP_EXPOSURE", "CHIP_PORTFOLIO", "CHIP_TOP_TEN"),
                   "operations": ("CHIP_OPERATIONS",), "flows": ("CHIP_FLOW",)},
        "017437": {"contribution": ("US_",)},
    }
    return {key for key, prefixes in groups[report["fund_code"]].items()
            if any(gap.startswith(prefixes) for gap in gaps)}


def required_gaps(report, review):
    keys = metric_gaps(report, review.horizon)
    keys.update("check." + key for key, item in review.checks.items() if item.status in {"LIMITED", "MISSING"})
    keys.update("item." + key for key, item in review.fund_analysis.topics.items() if item.status == "LIMITED")
    return keys


def validate_period(data, review):
    """方向仍由逐周期审阅决定。明确可能翻转结论的已发生事实不能被未来的假设覆盖。"""
    if "f03_research" in data:
        from app.services.fund_f03_impact import review_period

        review_period(data, review)
    section = review.fund_analysis
    if section is None:
        raise ValueError("DAILY_FUND_ANALYSIS_REQUIRED")
    report = calculate(data, section.inputs)
    if section.basis_hash != report["basis_hash"]:
        raise ValueError("DAILY_FUND_ANALYSIS_CHANGED")
    if "US_CLOSE_CONFLICT" in report["metrics"].get("gaps", []):
        raise ValueError("DAILY_US_CLOSE_CONFLICT")
    code, horizon = review.fund_code, review.horizon
    if set(section.topics) != TOPICS[code].keys():
        raise ValueError("DAILY_ANALYSIS_TOPICS_REQUIRED")
    read_refs = {r.ref for r in review.reading}
    limited = limited_topics(report)
    for key, topic in section.topics.items():
        if not set(topic.refs) <= read_refs or (topic.status == "VERIFIED" and not topic.refs):
            raise ValueError("DAILY_ANALYSIS_UNREAD_TOPIC:" + key)
        if key in limited and topic.status != "LIMITED":
            raise ValueError("DAILY_ANALYSIS_TOPIC_HAS_GAPS:" + key)
    required = required_gaps(report, review)
    if code == "008888" and (data.get("source_manifest") or {}).get("unregistered_nav_dates"):
        # 只读演练能看到上游净值，但缺预测版本登记时，四个周期都要独立说明影响。
        required.add("nav_version")
    if set(section.gap_cases) != required:
        raise ValueError("DAILY_ANALYSIS_GAP_MAPPING:" + ",".join(sorted(required ^ set(section.gap_cases))))
    for key, index in section.gap_cases.items():
        if not 0 <= index < len(review.sensitivity_cases):
            raise ValueError("DAILY_ANALYSIS_GAP_CASE_MISSING:" + key)
        case = review.sensitivity_cases[index]
        if case.kind != "EVIDENCE_GAP" or not set(case.refs) <= read_refs:
            raise ValueError("DAILY_ANALYSIS_GAP_NOT_EVIDENCE:" + key)
        group, _, name = key.partition(".")
        related = (section.topics[name].refs if group == "item" else
                   review.checks[name].refs if group == "check" else [])
        if related and set(related).isdisjoint(case.refs):
            raise ValueError("DAILY_ANALYSIS_UNRELATED_GAP_CASE:" + key)
        if case.plausibility == "PLAUSIBLE" and case.direction_effect in {"UNKNOWN", "REVERSES"}:
            raise ValueError("DAILY_ANALYSIS_GAP_CAN_REVERSE:" + key)
    if code == "002112":
        period = report["metrics"]["horizons"][horizon]
        if report["metrics"].get("report") and not period.get("scenarios"):
            raise ValueError("DAILY_ALLOCATION_SCENARIOS_REQUIRED:" + horizon)
        if period.get("direction_unstable") is True:
            if not any(case.kind == "FUTURE_RISK" and case.direction_effect in {"REVERSES", "UNKNOWN"}
                       and set(case.refs) <= read_refs and not set(case.refs).isdisjoint(period["refs"])
                       for case in review.sensitivity_cases):
                raise ValueError("DAILY_ALLOCATION_REVERSAL_CASE_REQUIRED")
        if period.get("confidence_cap") == "LOW" and section.confidence != "LOW":
            raise ValueError("DAILY_ALLOCATION_CONFIDENCE_TOO_HIGH")
    return report


def before_adoption(directory, state, prepared):
    """在正式采用前确认专项已查、归属原轮，拒绝把待查事实作为已核实事实发布。"""
    from hashlib import sha256

    from app.services.direction_1d_protocol import ZONE
    from app.services.fund_daily_evidence import validate_supplement_sources
    from app.services.fund_daily_prediction import supplement_run_id
    from app.services.fund_daily_profiles import SOURCE_RESULTS, VERIFIED_SOURCE_RESULTS
    from app.services.fund_daily_quality import quality_code
    from app.services.fund_exposure_common import PROJECT, read
    from app.services.material_file_access import original_bytes

    code = quality_code(state)
    if not code:
        return
    directions = [case["analysis"]["review"] for case in prepared["archive"]["cases"]
                  if case["analysis"]["review"]["decision"] in {"UP", "DOWN"}]
    if not directions:
        return
    cutoff = scheduled_information_cutoff(state["window"], code)
    ledger = read(directory / "supplement-funds" / f"{code}.json")
    if ledger.get("job_id") != supplement_run_id(state) or ledger.get("window") != state["window"]:
        raise ValueError("DAILY_ANALYSIS_WRONG_LEDGER")
    rows = [row for row in ledger["items"] if row["field"].startswith("analysis_")]
    if (len(rows) != len(TOPICS[code]) or {r["field"][9:] for r in rows} != TOPICS[code].keys()
            or any(row.get("fund_code") != code for row in rows)):
        raise ValueError("DAILY_ANALYSIS_LEDGER_INCOMPLETE")
    for row in rows:
        key, status = row["field"][9:], row["status"]
        if (status not in SOURCE_RESULTS and status not in VERIFIED_SOURCE_RESULTS
                or status in {"NOT_ATTEMPTED", "MISMATCH"} or not row.get("attempted_at")
                or not row.get("evidence_sha256") or not row.get("evidence_ref")
                or not isinstance(row.get("observations"), dict) or not row["observations"]
                or row["observations"].get("gap_effect") == "BLOCK"):
            raise ValueError("DAILY_ANALYSIS_NOT_CHECKED:" + key)
        stamp = datetime.fromisoformat(row["attempted_at"])
        proof = (PROJECT / row["evidence_ref"]).resolve()
        if (stamp.tzinfo is None or stamp.astimezone(ZONE).date() != cutoff.date()
                or stamp > datetime.fromisoformat(state["checked_at"])
                or not proof.is_relative_to(PROJECT.parent) or proof.is_relative_to(directory / "supplement-funds")):
            raise ValueError("DAILY_ANALYSIS_INVALID_PROOF:" + key)
        content = original_bytes(proof)
        if sha256(content).hexdigest() != row["evidence_sha256"]:
            raise ValueError("DAILY_ANALYSIS_PROOF_CHANGED:" + key)
        if status in VERIFIED_SOURCE_RESULTS:
            validate_supplement_sources(row, code, cutoff, proof, content)
        for review in directions:
            if review["fund_code"] != code:
                raise ValueError("DAILY_ANALYSIS_FUND_CHANGED")
            topic = review["fund_analysis"]["topics"][key]
            if status not in VERIFIED_SOURCE_RESULTS and topic["status"] != "LIMITED":
                raise ValueError("DAILY_ANALYSIS_UNRESOLVED_TOPIC:" + key)


def readback_analysis(data, cases, ledger):
    """正式归档的每一个周期均经过 validate_period。再与本轮真实清单逐项对照。"""
    from app.services.fund_daily_profiles import VERIFIED_SOURCE_RESULTS

    code = data["fund_code"]
    statuses = ledger.get("topics", {})
    if set(statuses) != TOPICS[code].keys():
        raise ValueError("DAILY_ANALYSIS_LEDGER_INCOMPLETE")
    periods = {}
    report = None
    for item in cases:
        review = item["analysis"]["review"]
        section = review["fund_analysis"]
        horizon = review["horizon"]
        if report is None:
            report = calculate(data, section.get("inputs"))
        if (section["basis_hash"] != report["basis_hash"] or horizon in periods
                or set(section["topics"]) != statuses.keys()):
            raise ValueError("DAILY_ANALYSIS_ARCHIVE_CHANGED")
        for name, status in statuses.items():
            topic = section["topics"][name]
            if status not in VERIFIED_SOURCE_RESULTS and topic["status"] != "LIMITED":
                raise ValueError("DAILY_ANALYSIS_UNRESOLVED_TOPIC:" + name)
        periods[horizon] = {"decision": review["decision"], "confidence": section["confidence"],
                            "gap_cases": section["gap_cases"], "impact": review["period_assessment"]["missing_effect"]}
    if set(periods) != set(PERIODS):
        raise ValueError("DAILY_ANALYSIS_PERIODS_REQUIRED")
    return {**report, "periods": periods}


def receipt_valid(code, release):
    analysis = release.get("analysis") or {}
    return (analysis.get("version") == VERSION and analysis.get("fund_code") == code
            and bool(analysis.get("basis_hash")) and bool(analysis.get("metrics"))
            and set(analysis.get("periods", {})) == set(PERIODS))
