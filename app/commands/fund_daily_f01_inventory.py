"""T09，按原键复核三只基金的 203 条状态和新增专项。只读旧文件，不改原始业务标记。"""

import argparse
import json
import re
from collections import Counter
from datetime import datetime
from decimal import Decimal
from hashlib import sha256
from pathlib import Path

from app.commands import fund_daily_f01_review as prior
from app.commands.fund_daily_candidate_check import BASE
from app.commands.fund_daily_inventory_audit import DAY, PROJECT, _load, audit
from app.services.direction_1d_protocol import canonical, digest
from app.services.fund_daily_topics import OPTIONAL, TOPICS
from app.services.fund_exposure_common import now
from app.services.fund_source_qualification import page_check
from app.services.prediction_trial_v2 import storage_check

CUTOFF = datetime.fromisoformat("2026-12-16T00:30:00+08:00")
LINK = PROJECT / ".local-runs" / "fund-exposure-002112" / "raw"
OLD = {"NOT_ATTEMPTED": 30, "REVIEW_REQUIRED": 48, "REUSED_VERIFIED": 109, "NEW_VERIFIED": 14,
       "NOT_PUBLISHED": 1, "ACCESS_REQUIRED": 1}
OUTPUTS = ("评分分项", "T1", "T5_V1", "T20_V1", "M6_V1", "建议", "到期核对")
# 分类、具体缺口、重新核对条件。工作类型和主备来源继承原路由，避免重复存储。
REASONS = {
    "QUOTE_TIME_PENDING": ("待核", "收盘数值相符，缺旧截点前可见时刻", "取得同版早期凭据"),
    "REPORT_SCOPE_CHECKED": ("待核", "三季报份额相符，未查更正及后续披露", "原版修订或更新定报"),
    "REPORT_SNAPSHOT_MATCH": ("待核", "建议快照晚于截点，只适用于当时建议", "同账户版本和有效标记确认"),
    "FUNDING_VERSION_MATCH": ("待核", "仅对应原补件时点资金版本", "同账户资金方案变化或建议发布"),
    "CN_WINDOW_MATCH": ("待核", "原日历相符，当轮估值窗口另验", "正式日历或估值安排变更"),
    "CROSS_MARKET_PENDING": ("待核", "二十日目标日为预计", "取得适用的跨年估值日证据"),
    "RATING_INPUTS": ("待核", "逐项缺口见评分依赖回执", "评分月份的输入、适用条款或归档版本齐备"),
    "HORIZON_REVIEW": ("未尝试", "缺按周期的冻结输入和分析交接", "同轮核心输入就绪后，按期提交读回"),
    "EXPOSURE": ("未尝试", "部分披露不能自动确定整体贡献", "权重和同日收盘可对齐"),
    "EVENTS": ("未尝试", "缺公告原件与持仓关系", "取得相应公司原文及发生日期"),
    "ADVICE": ("未尝试", "建议的本人持仓和公告取舍待分析", "建议时点账本和适用条款齐备"),
    "INDEX_SAMPLE_ONLY": ("待核", "中证有双日样本，供应商返回空表", "核准自动用途且有截点时间依据"),
    "TRANSFER_PENDING": ("待核", "同日其他基金有行情线索，缺早期可见证据", "取得同版公开依据和共享资格"),
    "BOND": ("待核", "中债指数身份、许可及指定日全价待核", "取得官方代码对应、适用授权与同日数据"),
    "NOTICE": ("待核", "目录候选不能代替适用 C 类的正文", "核适用条款、修订和生效日"),
    "DIRECTORY": ("待核", "目录或摘要只作线索", "取得对应原文、发生及公开时间"),
    "CHANNEL": ("待核", "渠道页面或历史申赎证据不足以确定当前交易条件", "管理人公告与实际渠道同步核验"),
    "DEPENDENCY": ("待核", "缺同批完整评分或预测读回", "对应上游发布或更正后"),
    "MATURITY": ("待核", "历史到期核对仍有未决项", "取得到期净值、分红及原预测对应记录"),
    "TARGET": ("待核", "目标基金成交、净值、份额原件晚到", "核对同日披露时间与折溢价口径"),
    "NOT_PUBLISHED": ("未公布", "未来估值尚未披露", "目标估值日实际净值公布后"),
    "ACCESS_REQUIRED": ("权限受限", "社区验证受限，不能据此定方向", "公开许可变化或找到可核原文"),
    "REVIEW_PACKET": ("待核", "归档结论可读，未逐项绑定独立原件及版本", "核对当轮事实、同版引用及原始业务读回"),
    "OVERSEAS": ("待核", "美股或汇率只回到目录观察", "取得对应原始响应和原截点时点依据"),
    "INTERNAL": ("待核", "仅能读到旧轮汇总，需独立核对内部版本", "同账户建议时点记录可回读"),
    "TOPIC": ("未尝试", "新增专项未计入历史底稿", "对应子项有新版本或新一轮冻结时"),
    "OPTIONAL": ("未尝试", "盘中只作可选风险提示", "有同一常规时段合规快照时"),
}


def require(ok, msg="F01_INVENTORY_MISMATCH"):
    if not ok:
        raise ValueError(msg)


def small_file(path, maximum=1024 * 1024):
    require(path.is_absolute() and path.resolve() == path and 0 < path.stat().st_size <= maximum, "F01_FILE_BOUNDARY")
    return path.read_bytes()


def read_proof(path):
    raw = small_file(path)
    envelope = json.loads(raw)
    require(set(envelope) == {"hash", "payload"} and digest(envelope["payload"]) == envelope["hash"])
    return envelope["payload"], sha256(raw).hexdigest()


def read_blob(path, checksum, suffix):
    require(re.fullmatch("[a-f0-9]{64}", checksum) and Path(path) == LINK / (checksum + suffix))
    raw = small_file(Path(path), 96 * 1024)
    require(sha256(raw).hexdigest() == checksum, "F01_BLOB_CHANGED")
    return raw


def target_review(observation):
    checks = {}
    for part, api, value in (("nav", "fund_nav", "unit_nav"), ("exchange", "fund_daily", "close"),
                             ("shares", "fund_share", "fd_share")):
        receipt = observation[part]["receipt"]
        doc = json.loads(read_blob(receipt["raw_path"], receipt["sha256"], ".json"))
        require(doc["code"] == 0 and not doc["data"].get("has_more") and receipt["api"] == api)
        fields = doc["data"]["fields"]
        require(fields == receipt["fields"] and len(fields) == len(set(fields)))
        actual = {}
        for values in doc["data"]["items"]:
            row = dict(zip(fields, values, strict=True))
            stamp = row["nav_date" if part == "nav" else "trade_date"]
            require(row["ts_code"] == "159995.SZ" and stamp not in actual and Decimal(str(row[value])) > 0)
            actual[stamp] = Decimal(str(row[value]))
        recorded = observation[part]["rows"]
        if part == "exchange":
            require(recorded["ts_code"] == "159995.SZ")
            recorded = {recorded["trade_date"]: recorded["close"]}
        require(set(actual) == ({"20261214", "20261215"} if part == "shares" else {"20261215"})
                and actual == {k: Decimal(str(v)) for k, v in recorded.items()})
        require(datetime.fromisoformat(receipt["received_at"]) > CUTOFF)
        checks[api] = {"sha256": receipt["sha256"], "rows": len(actual), "received_at": receipt["received_at"]}
    return checks


def notice_check(rows, code, expected):
    total = rows[0]["catalog_total"]
    require(all(r["fund"] == code and r["catalog_total"] == total for r in rows))
    ids = {r["article_id"] for r in rows}
    require(len(ids) == len(rows))
    # 已有文件仅含首页，不能从第一页推断后续没有更正公告。
    return {"listed": len(rows), "total": total,
            "complete": page_check((1,), 1, total, len(ids)) == "COMPLETE",
            "linked_candidates": len(ids & expected), "outside_first_page": len(expected - ids),
            "t_class": [r["article_id"] for r in rows if "T类" in r["title_hint"]],
            "suspension_valuation": [r["article_id"] for r in rows if "停牌" in r["title_hint"]],
            "revision_search": sum("更正" in r["title_hint"] for r in rows)}


def inspect_receipts(code, folder, ledger):
    data, checksum = read_proof(folder / "worker-evidence" / code / "observations" / "discovery.json")
    require(data["fund_code"] == code and data["evidence_eligible"] is False
            and datetime.fromisoformat(data["cutoff"]) == CUTOFF)
    samples = data["details"]["samples"]
    watch = {r["security"] for r in data["details"]["portfolio"]["watch"]}
    expected = set()
    checks = {"discovery_hash": checksum, "watch_count": len(watch)}
    rows = {r["field"]: r for r in ledger["items"]}
    if code == "017437":
        path = folder / "worker-evidence" / code / "derived" / "cutoff-source-and-business-review.json"
        review, summary_hash = read_proof(path)
        require(review["fund_code"] == code and datetime.fromisoformat(review["cutoff"]) == CUTOFF)
        require(set(review["results_by_field"]) == set(rows))
        count = Counter()
        for field, row in rows.items():
            obs = row["observations"]
            require(Path(row["evidence_ref"]) == path == Path(obs["record"]) and row["evidence_sha256"] == summary_hash)
            require(obs["field"] == field and obs["fund_code"] == code and obs["job_id"] == review["job_id"]
                    and obs["cutoff"] == review["cutoff"])
            require(all(row.get(k) == v for k, v in review["results_by_field"][field].items()), "F01_REVIEW_CHANGED")
            for src in row["public_sources"]:
                count["references"] += 1
                count["exact_time"] += bool(src.get("published_at"))
                count["individual_raw_binding"] += bool(src.get("raw_path") and src.get("raw_sha256"))
        checks.update(packet_hash=summary_hash, packet_rows=len(rows), source_links=dict(count))
    else:
        # 目录由公用检索摘要和专项样本两部分组成，旧清单引用两种来源。
        indexed = {k: v.get("response_sha256") for k, v in samples.items()}
        for source in data["sources"]:
            key, value = source["directory"], source.get("response_sha256")
            require(indexed.setdefault(key, value) == value, "F01_DUPLICATE_DIRECTORY")
        references = Counter()
        for field, row in rows.items():
            if field.startswith("discovery_"):
                require(row["evidence_sha256"] == checksum and Path(row["evidence_ref"]) ==
                        folder / "worker-evidence" / code / "observations" / "discovery.json")
                for v in row["observations"]["directory_samples"]:
                    require(v["directory"] in indexed and indexed[v["directory"]] == v.get("response_sha256"))
                    references["with_digest" if v.get("response_sha256") else "unbound"] += 1
        checks["directory_references"] = dict(references)
        events = rows["NOTICES"]["observations"]
        expected = {e["article_id"] for e in events["candidate_events"] if e["fund_code"] == code}
        require(len(expected) == len(events["candidate_events"]))
        conditions = rows["advice_conditions"]["observations"]
        channel = conditions["distributor"]
        read_blob(channel["raw_path"], channel["raw_sha256"], ".html")
        checks.update(channel_hash=channel["raw_sha256"], channel_seen=channel["at"],
                      contract_candidates=len(conditions["originals"]), notice_errors=events["errors"],
                      missing_inputs={k: len(rows[k]["observations"]["missing"])
                                      for k in ("advice_rating", "advice_predictions")})
        if code == "008888":
            checks["target_files"] = target_review(rows["prediction_target_159995"]["observations"])
    directory = samples["notice_catalog_" + code]
    checks["notices"] = notice_check(directory["rows"], code, expected) | {"sha256": directory["response_sha256"]}
    return checks, watch


def reason_for(row, group):
    code, field = row["fund_code"], row["field"]
    if group != "FOLLOW_ORIGINAL":
        return group
    if row["old_status"] in {"ACCESS_REQUIRED", "NOT_PUBLISHED"}:
        return row["old_status"]
    if code == "017437":
        if field in {"FX", "CLOSE:QQQ.US", "prediction_overseas_alignment"}:
            return "OVERSEAS"
        if field in {"advice_ledger", "advice_funding"}:
            return "INTERNAL"
        if field == "advice_conditions":
            return "CHANNEL"
        return "REVIEW_PACKET"
    if field.startswith("discovery_"):
        return "DIRECTORY"
    return {"NOTICES": "NOTICE", "CLOSE:000300.SH": "TRANSFER_PENDING", "CLOSE:000905.SH": "TRANSFER_PENDING",
            "CLOSE:CBA00203": "BOND", "advice_rating": "DEPENDENCY", "advice_predictions": "DEPENDENCY",
            "advice_conditions": "CHANNEL", "outcome_nav": "MATURITY", "prediction_target_159995": "TARGET"}[field]


def impact(row, level):
    # 只描述该资料对相应输出的边界，不能用来直接批准评分、预测或建议。
    slots = {name: "不直接影响" for name in OUTPUTS}
    keys = row["affects"] if row["output"] == "预测" else (
        [] if row["output"] == "可选" else [row["output"] if row["output"] != "评分" else "评分分项"])
    require(keys or row["output"] == "可选", "F01_EFFECT_MISSING")
    for k in keys:
        require(k in slots)
        slots[k] = {"A": "缺此依据阻断对应正式项", "到期 A": "到期再核",
                    "B": "影响待核", "C": "降低把握"}[level]
    return list(slots.values())


def make_rows(inventory, previous, watch):
    positions = [(n, label) for label, g in previous["groups"].items() for n in g["positions"]]
    groups = dict(positions)
    require(len(positions) == len(groups) == len(inventory["rows"]) and set(groups) == set(range(1, len(groups) + 1)))
    effects, records, seen = [], [], set()
    for n, row in enumerate(inventory["rows"], 1):
        code, field = row["fund_code"], row["field"]
        key = (code, field, row["required_date"])
        require(key not in seen and row["route"] in inventory["routes"])
        seen.add(key)
        route = inventory["routes"][row["route"]]
        require(len(route["proposed_sources"]) == 2 and route["work"] and row["next_step"])
        level = route["importance"]
        if level == "按持仓":
            level = "A" if field.removeprefix("CLOSE:") in watch[code] else "B"
        reason = reason_for(row, groups[n])
        require(reason in REASONS)
        values = impact(row, level)
        if values not in effects:
            effects.append(values)
        records.append([n, level, reason, effects.index(values)])
    topics = []
    configured = {(c, "analysis_" + k) for c in TOPICS for k in TOPICS[c]} | {("017437", OPTIONAL)}
    for j, topic in enumerate(inventory["separate_topics"], 1):
        pair = topic["fund_code"], topic["field"]
        require(pair in configured and topic["optional"] == (pair[1] == OPTIONAL))
        configured.remove(pair)
        require(topic["routes"] and all(k in inventory["routes"] for k in topic["routes"]))
        optional = topic["optional"]
        level = "C" if optional else "A"
        values = impact({"output": "可选" if optional else "预测", "affects": OUTPUTS[1:5]}, level)
        if values not in effects:
            effects.append(values)
        topics.append([j, level, "OPTIONAL" if optional else "TOPIC", effects.index(values)])
    require(not configured)
    return records, topics, effects


def review():
    files, hashes = prior._inputs()
    inventory = files[0]
    previous = json.loads(small_file(BASE / "f01-review.json"))
    require(previous == prior.classify(*files) | {"input_sha256": hashes})
    receipts, watches, batches = {}, {}, {}
    for code in ("002112", "008888", "017437"):
        folder = PROJECT / ".local-runs" / ("daily-prediction-20261216-fund-" + code)
        ledger = _load(folder / "supplement-funds" / (code + ".json"))
        batches[code] = (_load(folder / "supplement-catalog.json"), ledger)
        receipts[code], watches[code] = inspect_receipts(code, folder, ledger)
    annex = (PROJECT / "docs_zhx" / "requirements" / f"fund-research-inventory-{DAY}.md").read_text("utf-8")
    require(digest(audit(annex, batches)) == digest(inventory), "F01_ORIGINAL_CATALOG_CHANGED")
    records, topics, effects = make_rows(inventory, previous, watches)
    counts = Counter(r["old_status"] for r in inventory["rows"])
    require(counts == OLD and len(records) == 203 and len(topics) == 13)
    return {"day": DAY, "original_status": dict(counts), "original_counts": inventory["counts"],
            "inventory_hash": digest(inventory), "prior_hash": digest(previous), "receipts": receipts,
            "columns": ["原表序号，从1开始", "重要性", "原因", "影响模板，从0开始"],
            "columns_reason": ["可得状态", "依据或缺陷", "重核条件"], "reason": REASONS,
            "outputs": OUTPUTS, "effects": effects, "rows": records, "topics": topics, "production_accepted": 0,
            "scope": "先按 inventory-audit 的 rows 或 separate_topics 原序号找原键，再查 routes 和本表同基金 receipts。"
                     "未改旧状态。持仓重要性按当期披露观察名单区分，不能推为真实完整仓位。"}


def _expand(report, inventory, n, *, topic=False):
    items = report["topics" if topic else "rows"]
    require(1 <= n <= len(items))
    position, level, issue, effect = items[n - 1]
    require(position == n)
    row = inventory["separate_topics" if topic else "rows"][position - 1]
    routes = row["routes"] if topic else [row["route"]]
    code, field = row["fund_code"], row["field"]
    next_step = report["reason"][issue][2]
    if issue == "REVIEW_PACKET":
        next_step = {
            "MATERIALS": "核对 C 类产品概要、定报和主代码关联，复查更正。",
            "NOTICES": "核管理人非开放日公告、临时申赎公告及适用范围。",
            "prediction_t20_v1": "保留预计标记，等待正式跨年估值日。",
            "prediction_exposure": "核实际披露权重和每只证券连续收盘，标明未覆盖仓位。",
            "advice_rating": "读回同批 11 月评分及缺失权重。",
            "advice_predictions": "逐期读回同批四个方向和预计日期标记。",
        }.get(field, inventory["routes"][routes[0]]["check"])
    evidence = {
        "QUOTE_TIME_PENDING": "market-timing-review", "REPORT_SCOPE_CHECKED": "candidate-integrity",
        "RATING_INPUTS": "f01-rating", "BOND": "f01-bond-calendar", "CROSS_MARKET_PENDING": "f01-huabo-notice",
        "NOTICE": "f01-notices", "OVERSEAS": "f01-overseas-probe" if field == "FX" else "f01-overseas",
        "REPORT_SNAPSHOT_MATCH": "calendar-ledger-review", "CN_WINDOW_MATCH": "calendar-ledger-review",
        "FUNDING_VERSION_MATCH": "calendar-ledger-review", "INDEX_SAMPLE_ONLY": "publisher-review-162800",
    }.get(issue, "f01-inventory")
    if code == "017437" and field == "NOTICES":
        evidence = "f01-huabo-notice"
    if code == "017437" and field == "prediction_t20_v1":
        evidence = "f01-bond-calendar"
    if topic:
        evidence = {"analysis_contribution": "f01-overseas", "analysis_earnings": "f01-overseas",
                    "analysis_macro": "f01-overseas-probe", "analysis_bonds": "f01-bond-calendar",
                    "analysis_events": "f01-notices", "analysis_peers": "f01-rating",
                    "analysis_risk": "f01-rating", "analysis_breadth": "market-timing-review",
                    "analysis_flows": "f01-inventory"}.get(field, evidence)
        if not row["optional"]:
            next_step = TOPICS[code][field.removeprefix("analysis_")][2]
    return {"key": [code, field, row.get("required_date")],
            "previous": row.get("old_status", "新增"), "level": level, "review": report["reason"][issue],
            "effects": dict(zip(report["outputs"], report["effects"][effect], strict=True)),
            "route_details": [inventory["routes"][k] for k in routes],
            "next_step": next_step, "receipt": "receipts." + code, "reference": issue,
            "evidence": evidence + ".json"}


def resolve(report, inventory, n, *, topic=False):
    require(digest(inventory) == report["inventory_hash"], "F01_ORIGINAL_CATALOG_CHANGED")
    return _expand(report, inventory, n, topic=topic)


def enriched(report, inventory, ratings, n, *, topic=False):
    item = _expand(report, inventory, n, topic=topic)
    code, field, day = item["key"]
    if item["reference"] == "RATING_INPUTS":
        detail, = [r for r in ratings["funds"][code]["rows"]
                   if (r["field"], r["required_date"]) == (field, day)]
        require(detail["old_status"] == item["previous"])
        item.update(next_step=detail["next_step"], dependency=detail["calculation"], raw=detail["raw"])
    return item


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    choice = parser.add_mutually_exclusive_group()
    choice.add_argument("--row", type=int)
    choice.add_argument("--topic", type=int)
    args = parser.parse_args()
    path = BASE / "f01-inventory.json"
    if args.row is not None or args.topic is not None:
        saved = json.loads(small_file(path))
        inventory = json.loads(small_file(BASE / "inventory-audit.json"))
        require(saved["inventory_hash"] == digest(inventory))
        ratings = json.loads(small_file(BASE / "rating-dependencies.json"))
        require(ratings["inventory_digest"] == saved["inventory_hash"])
        print(canonical(enriched(saved, inventory, ratings, args.row if args.topic is None else args.topic,
                                 topic=args.topic is not None)))
        return
    since = now().replace(hour=0, minute=0, second=0, microsecond=0).isoformat()
    storage_check(since)
    report = review()
    raw = canonical(report).encode("utf-8")
    require(path.resolve() == path)
    storage_check(since)
    if not path.exists():
        with path.open("xb") as stream:
            stream.write(raw)
    require(small_file(path) == raw, "F01_SAVED_REPORT_CHANGED")
    print(canonical({"bytes": len(raw), "items": len(report["rows"]), "topics": len(report["topics"]),
                     "counts": report["original_status"]}))


if __name__ == "__main__":
    main()
