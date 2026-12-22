"""用模型原答填入正式逐周期审阅结构。只补原文引用、资料版本、日期和程序可复算的关联。"""

import json
from datetime import datetime

from app.services.direction_1d_protocol import digest
from app.services.fund_008888_sandbox_identity import CODE, require
from app.services.fund_008888_sandbox_review import CLASS, readings
from app.services.fund_daily_analysis import PERIODS
from app.services.fund_exposure_common import read
from app.services.material_file_access import physical_path
from app.services.prediction_review_v2 import policy_v2


def _quote(texts, key):
    require(key in texts, "UNKNOWN_QUOTE")
    item = texts[key]
    return dict(kind="DOCUMENT", ref=item["ref"], text=item["text"])


def _factor(texts, item, role, name):
    q = _quote(texts, item["ref"])
    follow = _quote(texts, item["follow_ref"])
    prices = []
    if item["kind"] == "PRICE_CONTINUATION":
        for key, row in texts.items():
            if key.startswith("etf") and row["kind"] == "MARKET_DATA":
                raw = json.loads(row["text"])
                prices.append(dict(quote=_quote(texts, key), observed_on=datetime.fromisoformat(
                    raw["trade_date"]).date().isoformat()))
    return dict(id=name, event_group=q["ref"], role=role, importance="MAIN" if name == "primary" else "AUXILIARY",
                quotes=[q], fund_link=item["link"], coverage="PARTIAL", coverage_note=item["coverage"],
                stage="IN_PROGRESS", novelty=item["novelty"], novelty_note=item["novelty_note"], priced=item["priced"],
                pricing_note=item["pricing"], time_bucket="ONGOING_EFFECT", timing="CONDITIONAL",
                mechanism=item["mechanism"], window_path=item["path"], invalidation=item["invalidation"],
                continuation_explanation=item["path"], continuation_quotes=[follow],
                coverage_basis="REPORTED_PORTFOLIO",
                coverage_refs=[texts["product"]["ref"], q["ref"]], driver_kind=item["kind"], price_observations=prices)


def _cases(context, row):
    texts, topics, checks, cases, gap_cases = context["evidence"], {}, {}, [], {}

    def ref(item):
        return _quote(texts, item["ref"])["ref"]

    def add(key, refs, condition, effect, reason):
        gap_cases[key] = len(cases)
        cases.append(dict(kind="EVIDENCE_GAP", condition=condition, plausibility="PLAUSIBLE", direction_effect=effect,
                          refs=list(dict.fromkeys(refs)), explanation=reason))

    for key, item in row["checks"].items():
        status = item["status"]
        limited = status != "SUPPORTED"
        checks[key] = dict(status="LIMITED" if limited else "SUPPORTED", refs=[ref(item)], note=item["note"],
                           material_to_direction=status == "BLOCK",
                           gap_effect={"SUPPORTED": "NONE", "LOWER": "QUALIFY", "BLOCK": "BLOCK"}[status],
                           impact_reason=item["note"] if limited else None,
                           follow_up=item["follow_up"] if limited else None)
        if limited:
            add("check." + key, [ref(item)], item["follow_up"], "UNKNOWN" if status == "BLOCK" else "WEAKER",
                item["note"])
    for key, topic in context["topics"].items():
        item = row["topics"][key]
        topics[key] = dict(status=topic["status"], refs=[ref(item)], effect=item["effect"])
    require(set(row["gaps"]) == set(context["gaps"]), "GAP_MAP")
    for key, item in row["gaps"].items():
        related = topics[key[5:]]["refs"] if key.startswith("item.") else []
        add(key, [ref(item), *related], item["condition"], item["effect"], item["reason"])
    return checks, topics, cases, gap_cases


def assemble(packet, context, answer):
    rules = policy_v2()
    require(answer["batch"] == context["batch"] and set(answer["periods"]) == set(PERIODS), "ANSWER_SCOPE")
    output = []
    texts = context["evidence"]
    classification = dict(base_type=CLASS.base_type, overlays=CLASS.overlays, proofs=[_quote(texts, "product")],
                          explanation=answer["classification"])
    for h in PERIODS:
        row = answer["periods"][h]
        decision, period = row["decision"], context["periods"][h]
        require(row["main"]["ref"] != row["counter"]["ref"], "INDEPENDENT_COUNTER")
        checks, topics, cases, gaps = _cases(context, row)
        reversal = any(c["direction_effect"] in {"REVERSES", "UNKNOWN"} for c in cases)
        require(not reversal or decision == "ABSTAIN", "POSSIBLE_REVERSAL")
        require(decision in ("UP", "DOWN", "ABSTAIN"), "DECISION")
        dated = decision in ("UP", "DOWN")
        opposite = "DOWN" if decision == "UP" else "UP"
        first = _factor(texts, row["main"], "SUPPORT_" + decision if dated else "MIXED", "primary")
        other = _factor(texts, row["counter"], "SUPPORT_" + opposite if dated else "MIXED", "opposite")
        scenarios = [dict(kind=k, refs=[_quote(texts, v["ref"])["ref"]], assumptions=v["assumptions"],
                          outcome_path=v["path"], verification=v["verification"])
                     for k, v in row.get("scenarios", {}).items()]
        item = dict(version=rules["version"], policy_hash=digest(rules), packet_hash=digest(packet),
                    fund_code=CODE, horizon=h, classification=classification, reading=readings(texts), checks=checks,
                    factors=[first, other], decision=decision, summary=row["summary"],
                    dominant_factors=["primary"] if dated else [], strongest_counter=["opposite"],
                    counter_search_result="FOUND", counter_search_scope=row["counter_scope"],
                    tradeoff=row["tradeoff"], sensitivity=row["sensitivity"], sensitive_to_unknowns=reversal,
                    sensitivity_cases=cases, output_kind="DATED_ANALYSIS", change_conditions=[row["change"]],
                    abstention_reasons=[] if dated else ["DATA_MISSING" if reversal else "BALANCED_EVIDENCE"],
                    recovery_conditions=[] if dated else [row["change"]], scenarios=scenarios,
                    cross_horizon=row["cross"], limitations=[row["limitation"]],
                    period_assessment=dict(rule_id=rules["horizons"][h]["id"], primary_driver=first["mechanism"],
                                           window_reason=row["window_reason"], counter_tradeoff=row["tradeoff"],
                                           missing_effect=row["sensitivity"]),
                    fund_analysis=dict(basis_hash=context["basis_hash"], inputs={}, confidence=row["confidence"],
                                       topics=topics, gap_cases=gaps))
        if dated and period.get("estimate"):
            item.update(output_kind="ESTIMATED_OUTLOOK", estimated_target=dict(
                day=period["estimate"],
                basis="跨年估值日历未覆盖，按冻结时交易日历或对应周数估算，正式日历确认后复核。",
                evidence=_quote(texts, "product")))
        output.append(item)
    return output


def evaluate(trial, packet, context, response):
    from app.services.fund_008888_sandbox_freeze import inventory
    from app.services.prediction_trial_v2 import evaluate_trial
    from app.services.simulation_recovery import check_storage

    reviews = assemble(packet, context, response["answer"])
    path = trial / "reviews.json"
    require(path.resolve() == path, "REVIEW_PATH")
    check_storage()
    if not path.exists():
        with physical_path(path).open("x", encoding="utf-8") as dst:
            json.dump(reviews, dst, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    require(json.loads(physical_path(path).read_text(encoding="utf-8")) == reviews, "ANSWER_CHANGED")
    manifest = read(trial / "manifest.json")
    require(manifest["selection"][0]["packet_hash"] == digest(packet), "INPUT_CHANGED")
    result = evaluate_trial(trial, path, holdings_provider=inventory)
    require(result["all_result_hashes_read_back"] and result["owner_scope_read_back"]
            and len(result["results"]) == 4, "STRICT_READBACK")
    return {v["horizon"]: v["decision"] for v in result["results"]}
