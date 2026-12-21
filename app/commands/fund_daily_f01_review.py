"""12 月 16 日的离线交接表。只存分组和原清单序号，禁止据此登记业务成功。"""

import json
from collections import Counter
from datetime import datetime
from hashlib import sha256

from app.commands.fund_daily_candidate_check import BASE
from app.commands.fund_daily_inventory_audit import DAY
from app.services.direction_1d_protocol import canonical, digest
from app.services.fund_exposure_common import now
from app.services.prediction_trial_v2 import storage_check

FILES = ("inventory-audit", "candidate-integrity", "market-timing-review", "calendar-ledger-review",
         "rating-dependencies", "source-probe-161946", "publisher-review-162800", "publisher-008888-162834")
# 只对应已逐份阅读的归档正文。即使后续同名报告更换，也不沿用本次人工结论。
REPORTS = {
    ("002112", "MATERIALS"): "db5ebee310f17752f7534e36f0f1b49f598bed8c89d21f90662c48d3cc7b68fe",
    ("008888", "MATERIALS"): "29841e5214a743d30bedbba1b7b61d7ad6cd5032d798d53a6f8d24602e282730",
    ("008888", "TARGET:159995"): "a9f17e3b35946d807271b1f283c2d44edc70add45b642fe0fda31ea5dd781deb",
}
FOLLOW = {
    "QUOTE_TIME_PENDING": "原值已对上，找同版截点前可见证明，无法找到就保留缺口。",
    "REPORT_SCOPE_CHECKED": "已读三季报正文，披露日为10月27日。核更正及持仓报告期，不能代替当日仓位。",
    "REPORT_SNAPSHOT_MATCH": "建议快照晚于截点。仅可核建议时的账本，002112 另核有效标记冲突。",
    "FUNDING_VERSION_MATCH": "版本对应补件时点。供建议使用，禁止回填预测。",
    "CN_WINDOW_MATCH": "境内日历窗口相符，发布前仍需按适用基金重验。",
    "CROSS_MARKET_PENDING": "核 017437 跨年实际估值日，2027-01-15 仍是预计。",
    "RATING_INPUTS": "按 rating-dependencies 中同一基金和字段的 next_step 补原始依赖，再重算。",
    "HORIZON_REVIEW": "先等本基金核心事实及冻结输入，再逐周期判断。无需逐周期重复抓取。",
    "EXPOSURE": "按当期已披露权重、合格行情核覆盖率及未覆盖部分。",
    "EVENTS": "核持仓公司公告原件、公开时间及实际影响。",
    "ADVICE": "核建议时点本人持仓、重叠和相关公告，不按预测截点冒充实测。",
    "INDEX_SAMPLE_ONLY": "中证双日数据已对上变动。尚缺原截点时间依据及定时使用许可。",
    "FOLLOW_ORIGINAL": "按 inventory-audit 原行的 route、gap 及 next_step 分派，旧状态不自动升级。",
}
UNTRIED = {"J01": "HORIZON_REVIEW", "C04": "EXPOSURE", "S09": "EVENTS", "J05": "ADVICE"}


def _check(ok):
    if not ok:
        raise ValueError("F01_REVIEW_INPUT_MISMATCH")


def _inputs():
    files, hashes = [], {}
    for name in FILES:
        path = BASE / (name + ".json")
        _check(path.resolve() == path and 0 < path.stat().st_size <= 120_000)
        raw = path.read_bytes()
        files.append(json.loads(raw))
        hashes[path.name] = sha256(raw).hexdigest()
    return files, hashes


def _source_samples(api, web, retry):
    _check(api["live"] and web["live"] and api["sample_day"] == "20261215")
    empty, = [r for r in api["checks"] if r["status"] == "EMPTY"]
    _check(empty["subject"] == "000171.SH" and empty["api"] == "index_daily")
    index = web["public"][empty["subject"]]
    _check(index["status"] == "SAMPLE" and index["sample"]["symbol"] == empty["subject"]
           and index["sample"]["trade_date"] == "2026-12-15" and not index["published_at"])
    _check(web["public"]["008888"]["status"] == "NEEDS_REVIEW" and retry["retry_of"] == FILES[6] + ".json")
    first, = [r for r in web["nav_checks"] if r["fund_code"] == "008888" and r["day"] == "2026-12-15"]
    _check(first["vendor_hash"] and retry["vendor_hash"] == first["vendor_hash"] and retry["comparison"] == "MATCH"
           and retry["public"]["sample"]["fund_code"] == "008888"
           and retry["public"]["sample"]["nav_date"] == first["day"])
    latest, = [r for r in api["checks"] if r["subject"] == "017437.OF" and r["api"] == "fund_nav"]
    _check(max(latest["dates"]) == "2026-12-14" and web["public"]["017437"]["sample"]["nav_date"] == "2026-12-15")
    return {"000171.SH": "VENDOR_EMPTY_PUBLISHER_SAMPLE", "008888": "RECHECK_MATCH",
            "017437": "DIFFERENT_LATEST_DATES"}


def classify(inventory, candidates, timing, internal, rating, api, web, retry):
    _check(inventory["day"] == candidates["day"] == timing["day"] == internal["day"] == rating["day"] == DAY)
    _check(rating["inventory_digest"] == digest(inventory))
    _check(all(inventory["inputs"][k]["receipt_hash"] == v for k, v in candidates["input_hashes"].items()))
    _check(len(inventory["separate_topics"]) == 13 and sum(t["optional"] for t in inventory["separate_topics"]) == 1)
    market = {r["sha256"]: r for r in timing["sources"]}
    _check(len(market) == 5 and timing["rows"] == 100 and not timing["production_accepted"])
    cutoff = datetime.fromisoformat(timing["cutoff"])
    _check(cutoff.isoformat() == "2026-12-16T00:30:00+08:00")
    quotes = Counter()
    groups, seen = {}, set()
    old = {(r["code"], r["field"]): r for r in candidates["rows"]}
    business = {(r["code"], r["field"]): r["result"] for r in internal["rows"]}
    ratings = {(code, r["field"]): r for code, fund in rating["funds"].items() for r in fund["rows"]}
    _check(len(old) == len(candidates["rows"]) == 109 and len(business) == 7 and len(ratings) == 28)
    for n, row in enumerate(inventory["rows"], 1):
        key = code, field = row["fund_code"], row["field"]
        _check(key not in seen and row["route"] in inventory["routes"] and row["next_step"])
        seen.add(key)
        label = "FOLLOW_ORIGINAL"
        if key in old:
            item = old[key]
            _check(row["old_status"] == "REUSED_VERIFIED" and item["required_date"] == row["required_date"])
            if key in REPORTS:
                _check(item["sha256"] == REPORTS[key] and item["timing"] == "OBSERVED_BY_CUTOFF"
                       and item["result"] == "REPORT_BYTES_ONLY")
                label = "REPORT_SCOPE_CHECKED"
            elif key in business:
                label = business[key]
            else:
                _check(field.startswith("CLOSE:") and item["result"] == "QUOTE_MATCH"
                       and item["required_date"] == timing["trade_date"] and item["sha256"] in market)
                source = market[item["sha256"]]
                _check(not source["published_at"] and
                       (not source["received_at"] or datetime.fromisoformat(source["received_at"]) > cutoff))
                quotes[item["sha256"], code] += 1
                label = "QUOTE_TIME_PENDING"
        elif key in ratings:
            detail = ratings[key]
            _check(detail["old_status"] == row["old_status"] and detail["next_step"]
                   and detail["required_date"] == row["required_date"])
            label = "RATING_INPUTS"
        elif key in business:
            label = business[key]
        elif row["old_status"] == "NOT_ATTEMPTED":
            label = UNTRIED[row["route"]]
        elif key == ("002112", "CLOSE:000171.SH"):
            label = "INDEX_SAMPLE_ONLY"
        _check(label in FOLLOW)
        groups.setdefault(label, []).append(n)
    _check(quotes == {(h, code): count for h, s in market.items() for code, count in s["rows"].items()})
    _check(len(seen) == 203 and old.keys() <= seen and ratings.keys() <= seen and business.keys() <= seen)
    _check(Counter(k for k, _ in seen) == {"002112": 57, "008888": 111, "017437": 35})
    _check(len(groups["REPORT_SCOPE_CHECKED"]) == 3 and len(groups["QUOTE_TIME_PENDING"]) == 100)
    waiting = Counter(label for label, positions in groups.items() for line in positions
                      if inventory["rows"][line - 1]["old_status"] == "NOT_ATTEMPTED")
    _check(sum(waiting.values()) == 30 and "FOLLOW_ORIGINAL" not in waiting)
    return {"day": DAY, "production_accepted": 0, "scope": "按 inventory-audit.json 的 rows 从 1 编号。只作离线交接。",
            "source_samples": _source_samples(api, web, retry), "unattempted": dict(waiting),
            "groups": {label: {"positions": positions, "next": FOLLOW[label]} for label, positions in groups.items()}}


def main():
    start = now().replace(hour=0, minute=0, second=0, microsecond=0).isoformat()
    storage_check(start)
    files, hashes = _inputs()
    result = classify(*files) | {"input_sha256": hashes}
    path = BASE / "f01-review.json"
    _check(path.resolve() == path)
    raw = canonical(result).encode("utf-8")
    if not path.exists():
        with path.open("xb") as stream:
            stream.write(raw)
    _check(path.stat().st_size == len(raw) and path.read_bytes() == raw)
    print(canonical({"groups": {k: len(v["positions"]) for k, v in result["groups"].items()}, "bytes": len(raw)}))


if __name__ == "__main__":
    main()
