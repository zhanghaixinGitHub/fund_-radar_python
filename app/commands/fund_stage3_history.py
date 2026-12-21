"""017437 第三阶段。定点核对旧审阅依赖的请求、同版原件和实收时间，不追补历史行情。"""

import re
from collections import Counter
from datetime import datetime, timedelta
from hashlib import sha256

from app.commands import fund_daily_f01_overseas as overseas
from app.commands import fund_daily_f02_replay as replay
from app.commands import fund_daily_market_timing as market
from app.db.session import get_nav_preview_engine
from app.services import fund_f04_history as history
from app.services import fund_ready_overseas_history as prior
from app.services.direction_1d_protocol import canonical, digest
from app.services.fund_daily_evidence import validate_reading_evidence
from app.services.fund_exposure_common import ROOT, now
from app.services.fund_ready_overseas_capture import _locator
from app.services.original_downloads import lookup_original
from app.services.prediction_trial_v2 import storage_check

BASE_HASH = "a1d89b7256db8cfc9eb5daaee9ad667bd58ece26c7402079f766503c9c1e2092"
OUTPUT = prior.TARGET.with_name("stage3-history.json")
CODE = "017437"
CUTOFF = market.CUTOFF
LIMIT = 512 * 1024
ACTIONS = {
    "US_CLOSE": "按同一证券、正式收盘和原版请求核查交易所状态、收盘发布与许可。QQQ 只作对照。",
    "USD_CNY": "核同一版人民币中间价及发布、收取和用途依据，不用当前汇率倒填。",
    "TIPS_10Y": "核同月份财政部实际利率序列原版及更新时间，不用后来的月表证明旧版已收。",
}


def _check(ok, issue):
    if not ok:
        raise ValueError("STAGE3_HISTORY_" + issue)


def _stamp(value):
    at = datetime.fromisoformat(value)
    _check(at.tzinfo is not None, "TIMEZONE")
    return at


def _cache(sample, days_ago):
    # 按原 gather 的缓存键定点回读。旧缓存只留解析行和响应摘要，不是原始网络回执。
    instant = CUTOFF - timedelta(days=days_ago)
    key = digest([sample["url"], [instant.isoformat(), ""], "pilot-v3"])[:32]
    day = instant.date().isoformat()
    path = overseas.BATCH.parent / "daily-directory-samples" / day / (key + ".json")
    if not path.exists():
        return {"day": day, "result": "NO_CACHE"}
    body = overseas._load(path)
    _check(body["url"] == sample["url"], "CACHE_URL")
    if body.get("response_sha256") != sample["response_sha256"]:
        return {"day": day, "result": "DIFFERENT_RESPONSE", "cache_hash": digest(body)}
    raw_rows = {r["trade_date"]: r for r in body["rows"]}
    _check(body["status"] == "SAMPLE" and len(raw_rows) == len(body["rows"]) <= 100
           and all(raw_rows.get(row["trade_date"]) == {k: v for k, v in row.items() if k != "timing"}
                   for row in sample["rows"]), "CACHE_ROWS")
    observed = _stamp(body["observed_at"])
    return {"day": day, "result": "SAME_PARSED_ROWS", "cache_hash": digest(body),
            "observed_at": body["observed_at"], "observed_by_cutoff": observed <= CUTOFF}


def _shared(url, suffix, response, request):
    try:
        found = lookup_original(url, suffix, LIMIT)
    except ValueError as exc:
        if str(exc) == "ORIGINAL_DOWNLOAD_VERSION_REQUIRED":
            return {"result": "AMBIGUOUS_VERSION"}
        raise
    if found is None:
        return {"result": "NO_SHARED_RECEIPT"}
    raw, receipt = found
    _check(0 < len(raw) == receipt["byte_count"] <= LIMIT and sha256(raw).hexdigest() == receipt["sha256"],
           "BAD_ORIGINAL")
    if receipt.get("request_hash") != request:
        return {"result": "OTHER_VERSION_KEY"}
    if receipt["sha256"] != response:
        return {"result": "OTHER_RESPONSE"}
    if not receipt.get("received_at"):
        return {"result": "NO_RECEIPT_TIME"}
    received = _stamp(receipt["received_at"])
    if receipt.get("request_started_at"):
        _check(_stamp(receipt["request_started_at"]) <= received, "RECEIPT_REVERSED")
    return {"result": "EARLY_RECEIPT_CANDIDATE" if received <= CUTOFF else "RECEIVED_LATE",
            "received_at": receipt["received_at"], "receipt_hash": digest(receipt)}


def _request_id(sample, kind, ref, period):
    if kind == "US_CLOSE":
        _, symbol, date = ref.split(":")
        _check(date == period, "SYMBOL_DATE")
        provider, field = "TENCENT", "CLOSE:" + symbol + ".US"
    else:
        provider, field = {"USD_CNY": ("CFETS", "FX"), "TIPS_10Y": ("UST", "US_REAL_YIELD")}[kind]
    return _locator({"url": sample["url"]}, provider, field, period)


def _probe(conn, request, key, sample):
    response = sample["response_sha256"]
    _check(re.fullmatch("[0-9a-f]{64}", response) and sample["status"] == "SAMPLE", "SAMPLE")
    suffix = "xml" if key == "real_yield" else "json"
    receipt = _shared(sample["url"], suffix, response, request)
    cache = [_cache(sample, n) for n in (2, 1, 0)]
    _check(cache[-1]["result"] == "SAME_PARSED_ROWS"
           and cache[-1]["observed_at"] == sample["observed_at"], "CACHE_CHANGED")
    raw_paths = [overseas.DISCOVERY.parent, ROOT / "raw"]
    locations = {}
    for label, root in zip(("batch", "shared"), raw_paths, strict=True):
        path = root / (response + "." + suffix)
        if path.exists():
            _check(path.resolve() == path and 0 < path.stat().st_size <= LIMIT, "RAW_BOUNDARY")
            with path.open("rb") as stream:
                raw = stream.read(LIMIT + 1)
            _check(len(raw) <= LIMIT and sha256(raw).hexdigest() == response, "RAW_CHANGED")
        locations[label] = path.exists()
    # 只允许按同一响应的摘要点查原件和路径索引。登记时刻不能替代原收取或公开时刻。
    indexed = market._registrations(conn, response)
    return {"request_id": request, "key": key, "url": sample["url"], "suffix": suffix,
            "observed_at": sample["observed_at"], "observed_by_cutoff": _stamp(sample["observed_at"]) <= CUTOFF,
            "response_sha256": response, "shared_receipt": receipt, "raw_file_matches": locations,
            "cache": cache, "indexes": indexed, "production_accepted": False}


def _bindings(data, reviews, baseline, samples):
    documents = {doc["id"]: doc for doc in data["documents"]}
    expected = {r["ref"]: r for r in baseline["directory_only"]}
    _check(len(expected) == len(baseline["directory_only"]) == 19 and len(documents) == len(data["documents"]),
           "SCOPE")
    groups, references, unique = {}, {}, set()
    for review in reviews:
        horizon = review["horizon"]
        for reading in review["reading"]:
            ref = reading["ref"]
            unique.add((reading["kind"], ref))
            if ref not in expected:
                continue
            _check(reading["kind"] == "DOCUMENT" and ref in documents, "DOCUMENT")
            doc = documents[ref]
            _check(doc["body_hash"] == digest(doc["body"])
                   and 0 <= reading["start"] < reading["end"] <= len(doc["body"])
                   and doc["raw_path"] == str(overseas.DISCOVERY), "READING")
            if ref not in references:
                try:
                    validate_reading_evidence(data, [reading], CUTOFF)
                except ValueError as exc:
                    if str(exc) != "COMMANDER_DIRECTORY_IS_NOT_VERIFIED_EVIDENCE":
                        raise
                else:
                    raise ValueError("STAGE3_HISTORY_NEEDS_REVIEW")
                key, kind, period = prior._observation(doc, samples)
                sample = samples[key]
                _check(expected[ref]["field"] == kind and expected[ref]["period"] == period
                       and doc["available_at"] == sample["observed_at"], "LINK")
                request = _request_id(sample, kind, ref, period)
                _check(groups.setdefault(request, key) == key, "REQUEST_COLLISION")
                references[ref] = {"ref": ref, "field": kind, "period": period, "request_id": request,
                                   "row_hash": doc["body_hash"], "horizons": [], "next_check": ACTIONS[kind],
                                   "production_accepted": False}
            horizons = references[ref]["horizons"]
            if horizon not in horizons:
                horizons.append(horizon)
    _check(len(unique) == baseline["reviewed_unique"] and references.keys() == expected.keys()
           and len(groups) == 12, "LINK_COUNTS")
    return groups, references


def review():
    baseline, _ = history._read(prior.TARGET, pin=BASE_HASH, limit=12_288)
    data, _, reviews, _, sizes = history._load(CODE)
    directory = overseas._load(overseas.DISCOVERY, overseas.INPUTS[overseas.DISCOVERY])
    _check(directory["cutoff"] == data["information_cutoff"] == baseline["historical_cutoff"] == CUTOFF.isoformat()
           and directory["fund_code"] == baseline["fund_code"] == CODE and not directory["evidence_eligible"],
           "CUTOFF")
    samples = directory["details"]["samples"]
    groups, references = _bindings(data, reviews, baseline, samples)
    with replay._readonly(get_nav_preview_engine()) as conn:
        requests = {k: _probe(conn, k, name, samples[name]) for k, name in sorted(groups.items())}
    for row in references.values():
        check = requests[row["request_id"]]
        row["status"] = check["shared_receipt"]["result"]
        row["observed_at"] = check["observed_at"]
        row["receipt_id"] = digest(row)
    result = {"fund_code": CODE, "checked_at": now().isoformat(), "historical_cutoff": CUTOFF.isoformat(),
              "baseline": BASE_HASH, "freeze_sha256": history.PINS[CODE][1], "reviews_sha256": history.PINS[CODE][2],
              "discovery_sha256": overseas.INPUTS[overseas.DISCOVERY], "frozen_bytes": sizes,
              "requests": requests, "rows": sorted(references.values(), key=lambda r: r["ref"]),
              "production_accepted": 0, "network_requests": 0,
              "scope": "同一原请求、原版响应及原批次。未核准历史用途和实际公开时刻。"
                       "仅核三天的定点缓存、指定原件位置、共用回执及摘要索引，不据此断言从未公开。"
                       "影响指引用过该线索的旧周期，不能据此断定方向翻转。旧结果不改写。"
                       "只在出现可追溯的同版早期证据时复查，不重新下载现行值倒填。"}
    result["by_field"] = dict(Counter(r["field"] for r in result["rows"]))
    result["by_horizon"] = dict(Counter(h for r in result["rows"] for h in r["horizons"]))
    result["by_request"] = dict(Counter(q["shared_receipt"]["result"] for q in requests.values()))
    result["report_id"] = digest(result)
    verify(result)
    return result


def verify(result):
    rows, requests = result["rows"], result["requests"]
    _check(result["historical_cutoff"] == CUTOFF.isoformat() and result["baseline"] == BASE_HASH
           and result["production_accepted"] == result["network_requests"] == 0
           and len({r["ref"] for r in rows}) == len(rows) == 19 and len(requests) == 12
           and {r["request_id"] for r in rows} == requests.keys(), "INVENTORY")
    _check(Counter(r["field"] for r in rows) == result["by_field"] == {"US_CLOSE": 15, "USD_CNY": 3, "TIPS_10Y": 1}
           and Counter(h for r in rows for h in r["horizons"]) == result["by_horizon"]
           and Counter(q["shared_receipt"]["result"] for q in requests.values()) == result["by_request"], "TOTAL")
    for row in rows:
        unit = requests[row["request_id"]]
        _check(row["production_accepted"] is False and unit["production_accepted"] is False
               and row["status"] == unit["shared_receipt"]["result"] and row["observed_at"] == unit["observed_at"]
               and 0 < len(row["horizons"]) == len(set(row["horizons"])) <= 4
               and set(row["horizons"]) <= set(history.PERIODS)
               and row["request_id"] == unit["request_id"] == _request_id(unit, row["field"], row["ref"], row["period"])
               and row["receipt_id"] == digest({k: v for k, v in row.items() if k != "receipt_id"}), "BINDING")
    _check(result["report_id"] == digest({k: v for k, v in result.items() if k != "report_id"}), "REPORT_CHANGED")


def main():
    since = now().replace(hour=0, minute=0, second=0, microsecond=0).isoformat()
    storage_check(since)
    report = review()
    raw = canonical(report).encode()
    _check(len(raw) < 64 * 1024 and OUTPUT.resolve() == OUTPUT, "OUTPUT")
    storage_check(since)
    if not OUTPUT.exists():
        with OUTPUT.open("xb") as stream:
            stream.write(raw)
    saved, _ = history._read(OUTPUT, limit=64 * 1024)
    verify(saved)
    _check({k: v for k, v in saved.items() if k not in {"report_id", "checked_at"}}
           == {k: v for k, v in report.items() if k not in {"report_id", "checked_at"}}, "RECHECK_CHANGED")
    print(canonical({k: saved[k] for k in ("by_request", "by_field", "by_horizon", "production_accepted")}))


if __name__ == "__main__":
    main()
