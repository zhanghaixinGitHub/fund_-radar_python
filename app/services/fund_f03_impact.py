"""F03 七项输出独立判定。程序标记证据边界，不代写任何方向或投资建议。"""

from datetime import datetime

from app.services.direction_1d_protocol import digest
from app.services.fund_daily_analysis import PERIODS
from app.services.fund_evidence_index import stamp

OUTPUTS = ("rating", *PERIODS, "advice", "outcome")
EFFECTS = {"NONE", "LOWER", "UNKNOWN", "BLOCK"}
VERIFIED = {"NEW_VERIFIED", "REUSED_VERIFIED"}
PENDING = {"NOT_ATTEMPTED", "REVIEW_REQUIRED", "NOT_PUBLISHED", "ACCESS_REQUIRED", "MISMATCH",
           "TEMPORARY_FAILURE", "ADDRESS_CHANGED"}
VERSION = "F03_RESEARCH_V1"


def require(condition, reason):
    if not condition:
        raise ValueError("F03_" + reason)


def impacts(rows, cutoff):
    """每行保留已发生、未来、辅助线索及到期核对各自的实际状态和复查条件。"""
    status = {key: dict(blocked=[], weaker=[], unresolved=[], risks=[], required=[], verified=[]) for key in OUTPUTS}
    seen = set()
    for row in rows:
        identity = row["id"]
        phase = row["phase"]
        require(identity and identity not in seen and row["status"] in VERIFIED | PENDING, "IMPACT_KEY")
        seen.add(identity)
        require(phase in {"OCCURRED", "FUTURE", "DUE", "AUXILIARY"} and row.get("reason") and row.get("next")
                and row.get("recheck") and set(row["effects"]) == set(OUTPUTS), "IMPACT_FIELDS")
        at = stamp(row["event_at"]) if row.get("event_at") else None
        if phase == "FUTURE":
            require(at and at > stamp(cutoff) and row["status"] not in VERIFIED, "FUTURE_FACT")
        if phase == "OCCURRED" and at:
            require(at <= stamp(cutoff), "FUTURE_FACT")
        if row["status"] in VERIFIED:
            require(row.get("receipt_id") and row.get("ref"), "IMPACT_PROOF")
        if row["field"].startswith("outcome_"):
            require(phase == "DUE", "OUTCOME_USAGE")
        for output, spec in row["effects"].items():
            rank, impact = spec["priority"], spec["effect"]
            require(rank in {"A", "B", "C"} and impact in EFFECTS and spec.get("reason"), "IMPACT_REASON")
            group = status[output]
            if phase == "DUE" and output != "outcome":
                require(impact == "NONE", "OUTCOME_USAGE")
                continue
            if phase == "AUXILIARY":
                require(rank != "A" and impact in {"NONE", "LOWER"}, "AUXILIARY_SCOPE")
            if rank == "A":
                group["required"].append(identity)
            if row["status"] in VERIFIED:
                group["verified"].append(identity)
                continue
            if phase == "FUTURE":
                if impact != "NONE":
                    group["risks"].append(identity)
                continue
            if impact in {"BLOCK", "UNKNOWN"} or rank == "A":
                group["blocked"].append(identity)
            if impact == "UNKNOWN":
                group["unresolved"].append(identity)
            elif impact == "LOWER":
                group["weaker"].append(identity)
    for group in status.values():
        group["eligible"] = not group["blocked"]
        group["required_verified"] = len(set(group["required"]) & set(group["verified"]))
    return status


def specialty(code, facts, cutoff):
    if code == "017437":
        from app.services.fund_f03_us import analyze
    else:
        from app.services.fund_f03_domestic import analyze

    require(facts["fund_code"] == code, "SPECIALTY_FUND")
    return analyze(facts, cutoff=cutoff)


def public_facts(code, data):
    """从模型输入剥离事后核对的账户数据和执行条件。"""
    private = {"advice_as_of", "account", "overlap", "execution", "owner_scope"}
    fields = {k: v for k, v in data.items() if k not in private}
    if code == "017437":
        fields["periods"] = {p: {k: v for k, v in item.items() if k in {"market_clock", "fx_hedge"}}
                             for p, item in fields.get("periods", {}).items()}
    return fields


def evaluate(code, cutoff, facts, rows):
    """重算专项，逐周期附加硬约束。已有业务验收仍然执行。"""
    results = specialty(code, facts, cutoff)
    matrix = impacts(rows, cutoff)
    for gap in results["gaps"]:
        targets = PERIODS
        if gap.startswith("US_CROSS_MARKET:"):
            targets = ("advice",)
        elif gap.startswith("US_PERIOD:"):
            targets = (gap.split(":")[1],)
        elif gap.startswith("ALLOCATION_") and gap[11:] in PERIODS:
            targets = (gap[11:],)
        elif gap.startswith(("SOURCE_", "BOND_INDEX_IDENTITY", "INDEX_")):
            targets = ("rating", *PERIODS)
        elif gap.startswith(("PEER", "MONTH_END")):
            targets = ("rating", "T20_V1", "M6_V1")
        elif gap in {"DIVIDENDS", "NAV", "OWN_DIVIDENDS", "OWN_NAV", "BENCHMARK", "CONTRACT_VERSION",
                     "US_DEPOSIT_UNVERIFIED", "US_NAV_DIVIDENDS_UNVERIFIED", "US_BENCHMARK_UNVERIFIED"}:
            targets = ("rating", *PERIODS)
        hard = (gap.startswith(("SOURCE_", "US_EXCHANGE", "US_NDX", "US_FX", "US_PERIOD:", "US_CROSS_MARKET:",
                                "US_IDENTITY", "US_PORTFOLIO", "US_BENCHMARK", "US_CLOSE", "US_STOCK",
                                "US_ACTION", "US_HALTED:", "US_DEPOSIT_", "US_NAV_DIVIDENDS_"))
                or gap in {"NO_REFERENCES", "NOTICE_CHECK"})
        for key in targets:
            group = matrix[key]
            blocks = hard or (key == "rating" and gap not in {"PEER_GROUP", "PEER_NAV"})
            group["blocked" if blocks else "weaker"].append("specialty." + gap)
            group["eligible"] = not group["blocked"]
    for period, item in results["metrics"].get("periods", {}).items():
        if item.get("confidence_cap") == "LOW":
            matrix[period]["weaker"].append("specialty.ALLOCATION_REVERSAL")
    return dict(specialty=results, outputs=matrix)


def report(data):
    payload = data["f03_research"]
    cutoff = datetime.fromisoformat(data["information_cutoff"])
    require(payload["version"] == VERSION and payload["fund_code"] == data["fund_code"]
            and stamp(payload["cutoff"]) == stamp(cutoff) and payload["batch_id"] == data["batch_id"],
            "RESEARCH_SCOPE")
    require(public_facts(data["fund_code"], payload["facts"]) == payload["facts"], "PRIVATE_PREDICTION")
    findings = evaluate(data["fund_code"], cutoff, payload["facts"], payload["items"])
    require(payload["analysis_hash"] == digest(findings), "RESEARCH_CHANGED")
    return findings


def _mapping(value):
    return value if isinstance(value, dict) else value.model_dump(mode="json")


def review_period(data, review):
    row = _mapping(review)
    period = row["horizon"]
    require(row["fund_code"] == data["fund_code"] and period in PERIODS, "REVIEW_SCOPE")
    result = report(data)
    matrix = result["outputs"][period]
    decision = row["decision"]
    official = decision in {"UP", "DOWN"} and row.get("output_kind", "DATED_ANALYSIS") == "DATED_ANALYSIS"
    if official:
        require(matrix["eligible"], "DIRECTION_BLOCKED:" + period)
    if decision in {"UP", "DOWN"}:
        assessment = row["period_assessment"]
        require(assessment["counter_tradeoff"].strip() and assessment["missing_effect"].strip()
                and row["change_conditions"], "COUNTER_REQUIRED")
        factors = {f["id"]: f for f in row["factors"]}
        # 重复编号可能令同一周期的反证被另一条同名因素覆盖，必须在归并前拒绝。
        require(len(factors) == len(row["factors"]) and all(factors), "DUPLICATE_FACTOR")
        opposite = "SUPPORT_DOWN" if decision == "UP" else "SUPPORT_UP"
        contrary = {k for k, v in factors.items() if v["role"] in {opposite, "MIXED"} and v.get("quotes")}
        counter = set(row["strongest_counter"])
        if contrary:
            require(counter and counter <= contrary and row["counter_search_result"] == "FOUND", "COUNTER_REQUIRED")
        else:
            require(not counter and row["counter_search_result"] == "NO_VERIFIABLE_COUNTER"
                    and row["counter_search_scope"].strip(), "COUNTER_SEARCH")
        for case in row["sensitivity_cases"]:
            if (case["kind"] == "EVIDENCE_GAP" and case["plausibility"] == "PLAUSIBLE"
                    and case["direction_effect"] in {"REVERSES", "UNKNOWN"}):
                require(not official, "FLIP_RISK:" + period)
        if "specialty.ALLOCATION_REVERSAL" in matrix["weaker"]:
            require(row["fund_analysis"]["confidence"] == "LOW", "ALLOCATION_CONFIDENCE")
    return dict(decision=decision, official=official, impact=matrix, counter=row.get("strongest_counter", []),
                counter_reason=(row.get("period_assessment") or {}).get("counter_tradeoff"), basis_hash=digest(result))


def readback(data, cases, *, job_id):
    require(job_id and job_id == data["batch_id"], "READBACK_BATCH")
    reviews = [case["analysis"]["review"] for case in cases]
    require(len(reviews) == 4 and {r["horizon"] for r in reviews} == set(PERIODS), "PERIODS")
    periods = {r["horizon"]: review_period(data, r) for r in reviews}
    return dict(periods=periods, outputs=report(data)["outputs"], packet_hash=digest(data["f03_research"]),
                formal_count=sum(v["official"] for v in periods.values()))


def verify_rating(coverage, assessment):
    """有阻断项时保留原规则允许的部分分、估算分，禁止按完整实测通过。"""
    status = assessment["outputs"]["rating"]
    require(status["eligible"] is (not status["blocked"]), "RATING_STATE")
    require(coverage["kind"] in {"完整分", "部分分", "估算分"}, "RATING_KIND")
    require(status["eligible"] or coverage["kind"] != "完整分", "RATING_EVIDENCE")
    assessment["rating_hash"] = digest([coverage, status])


def verify_execution(receipt, binding, code, cutoff, assessment):
    """从建议独立读回，不能拿预测里缺失的账户条件代替本轮账户核对。"""
    from app.services.fund_daily_quality import CROSS_MARKET_FIELDS
    from app.services.fund_evidence_index import hashed

    record = dict(receipt)
    require(record.pop("receipt_hash") == digest(record) and record["binding"] == binding
            and record["code"] == code and record["status"] in {"VERIFIED", "ESTIMATED"}
            and stamp(record["checked_at"]) >= stamp(cutoff), "EXECUTION_READBACK")
    hashed(record["version"])
    advice = assessment["outputs"]["advice"]
    if record["status"] == "ESTIMATED":
        from app.services.fund_008888_research_estimate import validate

        validate(record, binding, code, cutoff)
        require(advice["eligible"] and not advice["blocked"], "ADVICE_EVIDENCE")
        assessment["execution_estimate"] = dict(platform=record["platform"], advice_only=True,
                                                 execution_approved=False, missing=list(record["missing"]))
    elif code == "008888":
        require(not {"estimate", "advice_only", "execution_approved"} & record.keys(), "EXECUTION_READBACK")
    if code == "017437":
        periods = record["cross_market"]
        require(set(periods) == set(PERIODS) and all(set(row) == set(CROSS_MARKET_FIELDS)
                and all(hashed(v) for v in row.values()) for row in periods.values()), "CROSS_MARKET_READBACK")
        advice["blocked"] = [k for k in advice["blocked"] if not k.startswith("specialty.US_CROSS_MARKET:")]
        advice["eligible"] = not advice["blocked"]
    else:
        hashed(record["conditions"])
        require(code != "008888" or isinstance(record["overlap"], dict), "OVERLAP")
    require(advice["eligible"], "ADVICE_EVIDENCE")
    assessment["execution_hash"] = receipt["receipt_hash"]
