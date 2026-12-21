"""008888 隔离演练。仅根据已关闭的原批次构造审阅输入，不导入试算，也不发交易。"""

import json
import re
from datetime import date, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal
from hashlib import sha256
from pathlib import Path

from app.services.direction_1d_protocol import ZONE, digest
from app.services.fund_daily_analysis import PERIODS
from app.services.fund_daily_commander import identity
from app.services.fund_daily_quality import rating_breakdown
from app.services.fund_exposure_common import PROJECT, read
from app.services.fund_rating_chip_composite import CODE, calculate
from app.services.fund_rating_reviewed_snapshot import KEYS, _read, archive_root
from app.services.material_file_access import physical_path
from app.services.prediction_daily_guidance import scheduled_information_cutoff

ROOT = PROJECT / ".local-runs"


def require(ok, reason):
    if not ok:
        raise ValueError("CHIP_REPLAY_" + reason)


def stamp(value):
    dt = datetime.fromisoformat(value)
    require(dt.tzinfo is not None, "TIMEZONE")
    return dt.astimezone(ZONE)


def verify_raw(path, expected):
    p = Path(path).resolve()
    require(p.is_relative_to(PROJECT.resolve()) and len(expected) == 64, "RAW_PATH")
    require(sha256(physical_path(p).read_bytes()).hexdigest() == expected, "RAW_VERSION")


def _business(directory, binding, opened, end):
    # 每次业务保存可能只准备完一个周期。只用时间内已齐四份、尚未填写模型结论的原始请求。
    candidates = []
    for path in (directory / "fund-business" / CODE / "versions").glob("*.json"):
        doc = read(path)
        if doc.get("source_file") != "business-status.json":
            continue
        row = doc["value"]
        if row.get("identity") != binding or row["fund_code"] != CODE:
            continue
        if (opened <= stamp(row["checked_at"]) <= end and len(row["prepared"]) == len(PERIODS)
                and len(row["periods"]) == len(PERIODS)
                and all(p["generationStatus"] == "WAITING_ANALYSIS" for p in row["periods"])
                and row["ratings"]["newRule"]["items"][0]["status"] == "SCORED"):
            candidates.append(row)
    require(candidates, "NO_TIMELY_FOUR_REQUESTS")
    selected = max(candidates, key=lambda r: stamp(r["checked_at"]))
    requests = {}
    for ref in selected["prepared"]:
        path = Path(ref["directory"]).resolve()
        require(path.is_relative_to(directory / "funds" / CODE), "REQUEST_PATH")
        data = read(path / "analysis-request.json")
        h = data["horizon"]
        require(digest(data) == ref["input_hash"] and data["window"] == binding["window"]
                and data["fund_code"] == CODE and h in PERIODS and data["period_rule"]["horizon"] == h
                and data["generationStatus"] == "WAITING_ANALYSIS"
                and opened <= stamp(data["requested_at"]) <= stamp(selected["checked_at"]), "REQUEST")
        requests[h] = {"rule": data["period_rule"]["label"], "hash": ref["input_hash"]}
    require(set(requests) == set(PERIODS), "PERIODS")
    return selected, requests


def recalculate(ratings, cutoff):
    current, = ratings["newRule"]["items"]
    published, = ratings["readback"]
    month = date.fromisoformat(published["asOfDate"])
    dossier = ROOT / f"rating-008888-composite-{month:%Y%m}" / "dossier.json"
    entry, = json.loads(dossier.read_text("utf-8-sig"))["entries"]
    require(entry["share_class"] == "C" and entry["as_of_date"] == str(month)
            and stamp(entry["verified_at"]) <= cutoff and published["fundCode"] == current["fundCode"] == CODE
            and current["asOfDate"] == str(month) and current["readBack"] is True
            and current["ratingRef"] == published["ratingRef"], "RATING_BINDING")
    frozen = _read(entry["research_archive"], archive_root())
    result = calculate({**entry, "reviewed_document": frozen})
    coverage = rating_breakdown(CODE, published, day=cutoff.date())
    require(Decimal(result["score"]) == Decimal(published["score"]) == Decimal(current["score"])
            and Decimal(result["point_weight"]) == Decimal(current["pointWeight"]), "RATING_TOTAL")
    dimensions = {d["key"]: d for d in published["dimensions"]}
    for field, row in result["dimensions"].items():
        score = Decimal(row["candidate"]).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        require(score == Decimal(dimensions[KEYS[field]]["score"]), "RATING_DIMENSION")
    return {"as_of": str(month), "score": result["score"], "coverage": coverage,
            "source": entry["research_archive"]["sha256"], "reference": current["ratingRef"],
            "dimensions": {r["name"]: r["score"] for r in dimensions.values()}}


def _market(source, trade_day, cutoff, end):
    prices = source("price-and-flow")
    portfolio = source("holdings-source-check")["holdings"]
    require(prices["trade_date"] == trade_day and portfolio["target"] == "159995"
            and portfolio["full_portfolio"] is False and stamp(prices["share_report_created"]) <= cutoff,
            "MARKET_SCOPE")
    for ref in prices["nav_sources"]:
        verify_raw(ref["path"], ref["sha256"])
        require(stamp(ref["observed_at"]) <= end, "NAV_LATE")
    for report in portfolio["reports"].values():
        require(date.fromisoformat(report["published_on"]) < cutoff.date()
                and stamp(report["received_at"]) <= end, "PORTFOLIO_LATE")
    holdings = prices["top10"]
    require(len({r["code"] for r in holdings}) == len(holdings) == 10, "PORTFOLIO")
    total = Decimal(0)
    for row in holdings:
        price = prices["quote_checks"][row["code"]]
        require(price["date"] == trade_day and price["close"] == row["close"]
                and price["previous_close"] == row["previous"], "QUOTE")
        total += Decimal(row["combined_pct"]) * Decimal(str(row["change"])) / 100
    require(abs(total - Decimal(str(prices["contribution_pp"]))) < Decimal("0.00001"), "CONTRIBUTION")
    nav = {k: {name: v[name] for name in ("one_pct", "five_pct")} for k, v in prices["nav"].items()}
    index = source("index-difference")
    first, later = index["values"]
    for version in (first, later):
        verify_raw(version["file"], version["sha256"])
        require(version["values"][:2] == ["980017.SZ", trade_day.replace("-", "")], "INDEX")
    require(stamp(first["received_at"]) <= cutoff < stamp(later["received_at"]) <= end, "INDEX_TIME")
    return {"trade_day": trade_day, "holdings_at": portfolio["as_of"], "coverage_pct": portfolio["covered_pct"],
            "top10": [[r["name"], r["combined_pct"], r["change"]] for r in holdings],
            "contribution_pp": str(total.quantize(Decimal("0.0001"))), "nav_pct_reference": nav,
            "etf_share_delta": prices["change"]["159995"], "index_initial_close": first["values"][2],
            "index_change_pct": first["values"][4], "original_index_status": index["status"],
            "limits": "前十披露权重和单日涨跌，非实时全仓。净值仅作事后复核，不以取回时间证明截点前已公开。"}


def _events(source, cutoff, end):
    events = source("checked-events")
    require(stamp(events["cutoff"]) == cutoff, "EVENT_CUTOFF")
    selected = []
    for item in events["items"]:
        record = item["record"]
        verify_raw(item["raw_path"], item["raw_sha256"])
        if not record["business_eligible"] or stamp(item["received_at"]) > end:
            continue
        # 缺精确时刻的旧公告单独保留，不能用午夜代替真实公开时间。
        if (not item["public_time_hint"] or stamp(item["public_time_hint"]) > cutoff
                or date.fromisoformat(record["published_date"]) > cutoff.date()):
            continue
        selected.append([item["listed_date"], record["title"][:62], record["points"][0][:117]])
    policy = source("policy-check")
    for doc in policy["sources"]:
        verify_raw(doc["raw_path"], doc["raw_sha256"])
        require(stamp(doc["published_at"]) <= cutoff if doc.get("published_at")
                else date.fromisoformat(doc["published_date"]) < cutoff.date(), "POLICY_LATE")
    return {"events": selected, "withheld": len(events["items"]) - len(selected), "policy": policy["summary"]}


def prepare(directory, ticket, *, minutes=30):
    directory = Path(directory).resolve()
    state = read(directory / "run.json")
    binding = identity(state)
    require(ticket.get("enabled") is False and ticket["fund_code"] == CODE and ticket["identity"] == binding
            and directory == Path(ticket["run_dir"]).resolve() and directory.parent == ROOT
            and binding["scope"] == [CODE] and type(minutes) is int and 0 < minutes <= 30, "BATCH")
    opened = stamp(ticket["armed_at"])
    cutoff = scheduled_information_cutoff(binding["window"], CODE)
    require(cutoff.date() == opened.date() and cutoff <= opened and ticket["day"] == str(opened.date()), "DAY")
    end = min(opened + timedelta(minutes=minutes), stamp(binding["window"]["deadline_at"]),
              stamp(ticket.get("paused_at") or ticket["accepted_at"]))
    sources = {}

    def source(name):
        value = read(directory / "worker-evidence" / CODE / "derived" / (name + ".json"))
        require(opened <= stamp(value.get("checked_at") or value["checked"]) <= end, "SOURCE_TIME")
        sources[name] = digest(value)
        return value

    early, requests = _business(directory, binding, opened, end)
    rating = recalculate(early["ratings"], cutoff)
    market = _market(source, binding["window"]["base_nav_date"], cutoff, end)
    events = _events(source, cutoff, end)
    risk = source("account-check")["review"]
    account = {k: risk[k] for k in ("positive", "active_plans", "pending_buy", "pending_sell",
                                   "execution_approved", "funding_verified", "at_execution")}
    account["overlap"] = {k: risk["overlap"][k] for k in ("known_matches", "no_weights", "others")}
    require(account["positive"] is True, "HOLDING")
    return {"scope": "ISOLATED_REPLAY", "fund_code": CODE, "cutoff": cutoff.isoformat(), "end": end.isoformat(),
            "prepared_at": early["checked_at"], "requests": requests, "rating": rating, "market": market,
            "events": events, "account": account, "sources": sources, "published": False}


def model_input(directory, ticket):
    from app.services.fund_008888_collection_replay import replay

    receipt = replay(directory, minutes=30)
    packet = prepare(directory, ticket)
    require(receipt["cutoff"] == packet["cutoff"] and receipt["as_of"] == packet["end"]
            and receipt["armed_at"] == ticket["armed_at"] and receipt["fund_code"] == CODE, "COLLECTION")
    rule = receipt["current_rules"]
    precision = rule["precision"]
    matched = precision["status"] == "MATCH"
    if matched:
        require(precision["selected_sha256"] == precision["first_sha256"]
                and Decimal(str(packet["market"]["index_initial_close"])) ==
                Decimal(precision["fields"]["close"]["original"]), "INDEX_ORIGINAL")
    pending = [row["field"] for row in receipt["items"] if row["state"] != "verified"
               and not (row["field"] == "CLOSE:980017.SZ" and matched)]
    require(len(pending) == rule["counts"]["pending"] + rule["counts"]["missing"], "SCOPE")
    packet["collection"] = {"counts": rule["counts"], "close_counts": rule["close_counts"],
                            "first_precision": precision["status"], "unresolved": pending}
    packet["batch_key"] = digest([ticket["identity"], packet["sources"], receipt["receipt_id"], packet["requests"]])
    packet.pop("sources")
    for row in packet["requests"].values():
        row.pop("hash")
    for key in ("reference", "source"):
        packet["rating"].pop(key)
    return packet


def historical_input():
    """指定历史演练，次日开票不得把后续业务混到样本里。"""
    directory = ROOT / "daily-prediction-20261219-fund-008888"
    quality = read(ROOT / "daily-recovery/funds/008888/reports/2026-12-19/execution-quality.json")
    binding = identity(read(directory / "run.json"))
    require(quality["stop_status"] == "PAUSED_TIME_LIMIT" and quality["binding_hash"] == digest(binding)
            and quality["day"] == binding["day"] == "2026-12-19" and quality["fund_code"] == CODE,
            "HISTORICAL_BINDING")
    return model_input(directory, {"enabled": False, "day": binding["day"], "fund_code": CODE,
                                   "identity": binding, "run_dir": str(directory),
                                   "armed_at": quality["armed_at"], "paused_at": quality["stop_checked_at"]})


def review_check(packet, result):
    """仅验证演练交付物，不签发正式方向、建议凭证或准确率样本。"""
    require(packet["scope"] == "ISOLATED_REPLAY" and packet["published"] is False
            and result["batch_key"] == packet["batch_key"], "REVIEW_BINDING")
    periods = result["periods"]
    require(len(periods) == 4 and {item["horizon"] for item in periods} == set(PERIODS), "REVIEW_PERIODS")
    for item in periods:
        require(item["direction"] in {"UP", "DOWN", "UNRESOLVED"} and item["confidence"] in {"LOW", "MEDIUM"}
                and all(isinstance(item[key], str) and item[key].strip() for key in
                        ("support", "against", "reason", "flip", "gap"))
                and item["support"] != item["against"], "REVIEW_EVIDENCE")
    advice = result["advice"]
    require(advice["decision"] in {"HOLD", "REDUCE", "AVOID"}
            and advice["new_funds"] in {"PAUSE", "KEEP_PLAN", "REVIEW_ONLY"}
            and isinstance(advice["reason"], str) and advice["reason"].strip()
            and all(isinstance(advice[key], list) and advice[key]
                    and all(isinstance(text, str) and text.strip() for text in advice[key])
                    for key in ("missing", "reassessment_conditions")), "REVIEW_ADVICE")
    # 不把 T+N 的交易口径自行换成自然日或工作日，到账还受销售渠道影响。
    originals = [point for _, _, point in packet.get("events", {}).get("events", []) if "赎回" in point]
    terms = " ".join(originals)
    body = json.dumps(advice, ensure_ascii=False)
    warnings = []
    for number in re.findall(r"T[＋+]([0-9]+)", terms):
        if re.search(rf"(?<![0-9]){number}个?(?:工作日|自然日)", body):
            warnings.append("REDEMPTION_DAYS_REQUIRE_ORIGINAL_TEXT")
    if packet.get("account", {}).get("settlement"):
        timing = r"(?:T[+＋]|[0-9零一二三四五六七八九十]+个?(?:自然日|工作日|交易日|天|日))"
        action = r"(?:划款|到账|结算|支付赎回款)"
        if re.search(rf"{timing}[^。；，]{{0,16}}{action}|{action}[^。；，]{{0,16}}{timing}", body):
            warnings.append("REDEMPTION_DAYS_REQUIRE_ORIGINAL_TEXT")
    return {"conditional_periods": sum(row["direction"] != "UNRESOLVED" for row in periods),
            "review_issues": sorted(set(warnings)),
            "formal_periods": 0, "reference_advice": not warnings,
            "published": False, "accepted": False, "eligible_for_accuracy": False, "orders": 0}


def compare(packet, reviews):
    """同一份资料下的分歧必须可见。不能通过多数表决或后一次覆盖产生正式结果。"""
    require(len(reviews) >= 2, "REPLICATION")
    for result in reviews:
        review_check(packet, result)
    directions = {h: [next(x["direction"] for x in r["periods"] if x["horizon"] == h)
                      for r in reviews] for h in PERIODS}
    unresolved = [h for h, seq in directions.items() if len(set(seq)) != 1 or "UNRESOLVED" in seq]
    return {"directions": directions, "unresolved": unresolved, "same_position_decision":
            len({r["advice"]["decision"] for r in reviews}) == 1, "formal_periods": 0, "accepted": False}
