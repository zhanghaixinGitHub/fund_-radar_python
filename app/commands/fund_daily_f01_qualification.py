"""T10 离线来源卡及主备核验。只读实测回执，另列模拟故障，不代表生产授权。"""

import argparse
import json
from collections import Counter
from dataclasses import replace
from datetime import date, datetime
from decimal import Decimal
from hashlib import sha256

from app.commands.fund_daily_f01_inventory import (
    BASE,
    CUTOFF,
    DAY,
    PROJECT,
    enriched,
    read_blob,
    read_proof,
    require,
    small_file,
)
from app.commands.fund_daily_source_probe import API, CASES, assess
from app.integrations.fund_publisher_samples import PAGES
from app.services.direction_1d_protocol import canonical, digest
from app.services.fund_exposure_common import now
from app.services.fund_source_qualification import Need, Sample, choose
from app.services.prediction_trial_v2 import storage_check

CORE = ("source-probe-161946", "source-boundary-165318", "source-dividend-165440",
        "publisher-review-162800", "publisher-008888-162834", "f01-inventory", "inventory-audit",
        "f01-bond-calendar", "f01-rating", "f01-overseas", "f01-overseas-probe", "f01-notices", "f01-huabo-notice")
UNITS = {
    "daily": "元/股，未复权，涨跌幅百分数", "daily_basic": "元/股，换手百分数",
    "fund_daily": "元/份，涨跌幅百分数", "fund_share": "万份", "index_daily": "指数点，涨跌幅百分数",
    "fund_nav": "人民币元/份，单位和累计分列", "fund_basic": "代码、名称、市场",
    "fund_manager": "任期日期", "fund_div": "人民币元/份，除息日", "fund_company": "管理人名称",
    "index_basic": "指数代码、名称、市场", "index_classify": "申万2021一级行业分类", "index_weight": "权重百分数",
}
# 结论指现行权限内的字段能力，不把单次成功写成稳定供应。
WINDOW = {"daily": "交易日15至16时通常入库", "daily_basic": "交易日15至17时通常更新",
          "index_daily": "交易日15至17时通常更新", "fund_div": "按事件，不固定"}


def load_reports():
    files, hashes = {}, {}
    for name in CORE:
        raw = small_file(BASE / (name + ".json"), 120_000)
        files[name] = json.loads(raw)
        hashes[name] = sha256(raw).hexdigest()
    require(all(files[k]["production_accepted"] == 0 for k in CORE if k.startswith("f01-")))
    require(files["f01-inventory"]["inventory_hash"] == digest(files["inventory-audit"]))
    return files, hashes


def history_index():
    folder = PROJECT / ".local-runs/daily-prediction-20261216-fund-008888"
    ledger, _ = read_proof(folder / "supplement-funds/008888.json")
    directory, ds = read_proof(folder / "worker-evidence/008888/observations/discovery.json")
    row, = [r for r in ledger["items"] if r["field"] == "CLOSE:980017.SZ"]
    src = row["observations"]["source"]
    raw = read_blob(src["raw_path"], src["raw_sha256"], ".json")
    body = json.loads(raw)
    case = next(c for c in CASES if c.code == "980017.SZ")
    require(assess(case, body)["status"] == "SAMPLE")
    values, = body["data"]["items"]
    index = dict(zip(body["data"]["fields"], values, strict=True))
    pub = directory["details"]["samples"]["index"]
    official, = [r for r in pub["rows"] if r["trade_date"] == "2026-12-15" and r["symbol"] == "980017"]
    amount = Decimal(str(index["close"]))
    require(amount == Decimal(str(row["observations"]["quote"]["close"])))
    need = Need(case.code, "close", date(2026, 12, 15), "点", CUTOFF,
                datetime.fromisoformat("2026-12-15T15:00:00+08:00"))
    # 目录仅可对照，即使同值也没有独立原始响应。备用源采用当时的实际收取时间。
    first = Sample("国证目录", "国证", "NEEDS_REVIEW", True, code=case.code,
                   observed=datetime.fromisoformat(pub["observed_at"]))
    second = Sample("index_daily", "国证", "SAMPLE", True, case.code, "close", need.day, "点", amount,
                    observed=datetime.fromisoformat(src["available_at"]), received_version=src["raw_sha256"],
                    checked_version=sha256(raw).hexdigest())
    decision = choose(need, first, second)
    require(decision["decision"] == "WAIT" and decision["checks"][1]["reason"] == "LATE")
    return {"symbol": case.code, "trade_date": str(need.day), "provider_version": second.checked_version,
            "directory_hash": ds, "directory_reported_version": pub["response_sha256"],
            "close_match": amount == Decimal(str(official["close"])),
            "observations": [pub["observed_at"], src["available_at"]], "historical_check": decision}


def sample_switches():
    """所有时间、值和散列均为隔离夹具，不向外发请求。"""
    day = date(2026, 12, 15)
    stamp = datetime.fromisoformat("2026-12-15T16:30:00+08:00")
    request = Need("008888", "unit_nav", day, "元/份", CUTOFF)
    primary = Sample("管理人样例", "issuer", "SAMPLE", True, request.code, request.field, day,
                     request.unit, Decimal("1.25"), observed=stamp, received_version="a"*64, checked_version="a"*64)
    backup = replace(primary, source="备用样例", origin="other", received_version="b"*64, checked_version="b"*64)
    notice = replace(request, field="notice", unit="公告")
    announcement = replace(primary, field="notice", unit="公告", code="T类", value="新增T类")
    nt = replace(backup, field="notice", unit="公告", value="适用C类")
    late = datetime.fromisoformat("2026-12-16T00:30:01+08:00")
    pair = dict(pages=(1, 2), last_page=2, total=3, unique_rows=3)
    tests = {
        "normal": (request, primary, None, "PRIMARY"),
        "denied": (request, replace(primary, status="DENIED"), backup, "FALLBACK"),
        "outage": (request, replace(primary, status="NETWORK_ERROR"), backup, "FALLBACK"),
        "empty": (request, replace(primary, status="EMPTY"), backup, "FALLBACK"),
        "limited": (request, replace(primary, status="RATE_LIMITED"), backup, "FALLBACK"),
        "no_rights": (request, replace(primary, allowed=False), replace(backup, allowed=False), "WAIT"),
        "tail": (request, replace(primary, **pair), backup, "PRIMARY"),
        "truncated": (request, replace(primary, **(pair | {"pages": (1,)})), backup, "FALLBACK"),
        "mismatch": (request, primary, replace(backup, value=Decimal("1.26")), "CONFLICT"),
        "share": (notice, announcement, nt, "FALLBACK"),
        "only_wrong_share": (notice, announcement, None, "WAIT"),
        "late": (request, replace(primary, observed=late), None, "WAIT"),
        "late_public": (request, replace(primary, observed=late, published=late, publication_version="a"*64),
                        None, "WAIT"),
        "early_version": (request, replace(primary, observed=late, published=stamp, publication_version="a"*64),
                          None, "PRIMARY"),
        "wrong_version": (request, replace(primary, observed=late, published=stamp, publication_version="c"*64),
                          None, "WAIT"),
        "correction": (request, replace(primary, revised=True), backup, "QUARANTINE"),
        "same_origin": (request, replace(primary, status="DENIED"), replace(backup, origin="issuer"),
                        "SAME_ORIGIN_REVIEW"),
        "suspended": (request, replace(primary, status="SUSPENDED"), None, "WAIT"),
        "missing_date": (request, replace(primary, day=date(2026, 12, 14)), None, "WAIT"),
        "parser_error": (request, replace(primary, status="FORMAT_CHANGED"), None, "WAIT"),
    }
    results = {}
    for key, (need, first, second, expected) in tests.items():
        outcome = choose(need, first, second)
        require(outcome["decision"] == expected, "F01_SWITCH_" + key)
        results[key] = outcome
    return results


def data_cards(files):
    past = files[CORE[0]]
    registry = past["registry"]
    require(past["live"] and registry["enabled"] and registry["verified"]
            and set(registry["apis"]) == set(UNITS) == {c.api for c in CASES})
    require(len(past["checks"]) == len(CASES))
    result = {}
    for api in sorted(UNITS):
        refs, success, fields, dates, subjects, exceptions = [], [], set(), set(), set(), []
        for f in CORE[:3]:
            source = files[f]
            require(source["live"] and source["registry"]["enabled"] and source["registry"]["verified"]
                    and api in source["registry"]["apis"])
            for pos, item in enumerate(source["checks"], 1):
                if item["api"] != api:
                    continue
                ref = f + "#" + str(pos)
                refs.append(ref)
                fields.update(item["fields"].split(","))
                if item["subject"]:
                    subjects.add(item["subject"])
                if item["status"] == "SAMPLE":
                    success.append(item["finished_at"])
                    dates.update(item.get("dates", []))
                else:
                    exceptions.append([ref, item["status"]])
        require(success and refs and fields)
        result[api] = {"refs": refs, "fields": sorted(fields), "symbols": sorted(subjects), "unit": UNITS[api],
                       "sample_success": [min(success), max(success)], "sample_dates": sorted(dates),
                       "usual": WINDOW.get(api), "observed_failures": exceptions,
                       "pages": "固定查询，未验证全量分页", "latest_guaranteed": None,
                       "role": "已登记接口内可按字段调用，逐次核权限、版本和可见时间",
                       "boundary": "test_each_query_valid_and_missing_each_requested_column/" + api}
    return {"endpoint": API, "local_registry": registry, "terms": "https://tushare.pro/document/1?doc_id=108",
            "scope": "本机个人研究，限登记范围。首次与最近成功仅指本批。未核最迟可用时刻或完整历史。",
            "zone": "Asia/Shanghai", "probe_rpm": min(registry["rate"], 45), "expiry": None,
            "recheck": "正式调用前重读登记。接口、许可、代码或结果异常时重新测试。",
            "interfaces": result}


def verify_samples(files):
    boundary, dividends = (files[k] for k in CORE[1:3])
    require(boundary["boundary"] and dividends["dividend"])
    by_api = {r["api"]: r for r in boundary["checks"]}
    require(len(boundary["checks"]) == len(by_api) == 3)
    require(by_api["daily"]["status"] == "EMPTY" and by_api["daily"]["params"]["start_date"] == "20261213")
    require(by_api["fund_nav"]["dates"] == ["2019-07-17"] and by_api["fund_div"]["status"] == "DUPLICATE")
    events, = dividends["checks"]
    require(events["status"] == "SAMPLE" and events["implemented_events"] == 5 and events["repeated_rows"] == 5
            and events["rows"] == 10 and events["cash_per_ten_match"] == {"2019-07-17": True, "2019-05-31": True})
    folder = PROJECT / ".local-runs/daily-prediction-20261216-fund-002112"
    directory, check = read_proof(folder / "worker-evidence/002112/observations/discovery.json")
    require(check == files["f01-inventory"]["receipts"]["002112"]["discovery_hash"])
    sample = directory["details"]["samples"]["fhsp_002112"]["rows"][0]
    require(sample["fund"] == "002112" and sample["rows"][0][3] == "每10份分红")
    require([r[2:4] for r in sample["rows"][1:3]] ==
            [["2019-07-17", "每10份派现金0.4000元"], ["2019-05-31", "每10份派现金0.1000元"]])
    require(sorted(r[2] for r in sample["rows"][1:]) == events["dates"])
    issues = files["f01-bond-calendar"]["rows"]
    require(issues[0]["code"] == "002112" and issues[0]["target_close"] is None
            and issues[0]["sample"]["indexid"] != issues[0]["sample"]["other_indexid"])
    require(issues[1]["code"] == "017437" and not issues[1]["verified_t20"])
    proof = files["f01-huabo-notice"]
    require(proof["code"] == "017437" and proof["comparison"]["normalized_body_matches"]
            and len(proof["comparison"]["notice_non_open_dates"]) == 9 and not proof["verified_t20"]
            and proof["comparison"]["notice_non_open_dates"] == issues[1]["notice_non_open_dates"])
    shares = {}
    for code, alternate in (("002112", "031931"), ("008888", "033193")):
        material = files["f01-notices"]["funds"][code]
        terms = material["terms"]
        index = files["f01-inventory"]["receipts"][code]["notices"]
        require(material["catalog_sha256"] == index["sha256"] and material["notice"]["article"] in index["t_class"]
                and terms["t_code"] == alternate and terms["t_terms_apply_to_c"] is False)
        shares[code] = {"excluded_share": alternate, "corrected_or_followup":
                        len(material["revision_or_followup_candidates"]), "all_pages_checked": index["complete"]}
    rates = files["f01-overseas-probe"]["comparison"]
    require(len(rates) == 2 and all(r["comparison"] == "MATCH" for r in rates))
    tracking = files["f01-rating"]["funds"]["008888"]["tracking"]
    require(tracking["matched"] == tracking["observations"] == 241 and tracking["missing"] == 38)
    require(files["f01-overseas"]["market"]["sessions_each"] == 26)
    publisher = files["publisher-review-162800"]
    require(publisher["public"]["000171.SH"]["status"] == "SAMPLE"
            and files["publisher-008888-162834"]["comparison"] == "MATCH")
    return {"dividends": {"dates_match": 5, "amounts_compared": 2, "repeats": 5, "counted": 5},
            "closed_sunday": "EMPTY_NOT_ZERO", "ex_date_nav": "SAMPLE", "share_checks": shares,
            "huabo_non_open_dates": len(proof["comparison"]["notice_non_open_dates"]),
            "holder_008888": "38_MISSING_BENCHMARK_DAYS", "fx_dates_match": len(rates),
            "blocked": ["CBA00203_ID_AND_LICENSE", "OVERSEAS_EXACT_TIMING", "OFFICIAL_T20_DATE"]}


def review():
    files, hashes = load_reports()
    trials = sample_switches()
    return {"day": DAY, "input_sha256": hashes, "provider_cards": data_cards(files),
            "sample_checks": verify_samples(files), "index_replay": history_index(),
            "synthetic": trials, "synthetic_counts": dict(Counter(r["decision"] for r in trials.values())),
            "issuer_sources": PAGES, "production_accepted": 0,
            "scope": "实测、旧轮观察和模拟异常分列。回执中的未核时间或权限不能当作可自动使用。"}


def crosscheck():
    """不登录、不联网、不写文件。复查原件关联及交接表全部索引，防止汇总对上但具体行指错。"""
    from app.commands.fund_daily_f01_inventory import review as replay

    files, hashes = load_reports()
    actual = json.loads(small_file(BASE / "f01-qualification.json"))
    require(actual["input_sha256"] == hashes and canonical(actual) == canonical(review()),
            "F01_QUALIFICATION_CHANGED")
    table = files["f01-inventory"]
    require(canonical(table) == canonical(replay()), "F01_INVENTORY_CHANGED")
    ratings = json.loads(small_file(BASE / "rating-dependencies.json"))
    require(files["f01-rating"]["previous_digest"] == digest(ratings)
            and ratings["inventory_digest"] == table["inventory_hash"])
    counts = Counter()
    keys = set()
    for topic, items in ((False, table["rows"]), (True, table["topics"])):
        for n in range(1, len(items) + 1):
            row = enriched(table, files["inventory-audit"], ratings, n, topic=topic)
            key = tuple(row["key"])
            require(key not in keys and row["next_step"] and len(row["effects"]) == 7)
            require(row["route_details"] and all(len(route["proposed_sources"]) == 2 for route in row["route_details"]))
            require(row["receipt"].split(".")[-1] in table["receipts"])
            require(row["evidence"].removesuffix(".json") in files or row["evidence"] in
                    {"candidate-integrity.json", "market-timing-review.json", "calendar-ledger-review.json"})
            keys.add(key)
            counts[row["previous"]] += 1
    require(counts.pop("新增") == 13 and counts == table["original_status"] and len(keys) == 216)
    return {"original": sum(counts.values()), "extra": 13, "linked_inputs": len(hashes),
            "scope": "F01 资料可得性及异常路径验证", "production_accepted": 0,
            "apis": len(actual["provider_cards"]["interfaces"]), "simulated": len(actual["synthetic"])}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true", help="离线核全部回执及 216 项索引，不写文件")
    if parser.parse_args().check:
        print(canonical(crosscheck()))
        return
    since = now().replace(hour=0, minute=0, second=0, microsecond=0).isoformat()
    storage_check(since)
    result = review()
    raw = canonical(result).encode("utf-8")
    path = BASE / "f01-qualification.json"
    require(path.resolve() == path)
    storage_check(since)
    if not path.exists():
        with path.open("xb") as stream:
            stream.write(raw)
    require(small_file(path) == raw, "F01_QUALIFICATION_CHANGED")
    print(canonical({"bytes": len(raw), "apis": len(result["provider_cards"]["interfaces"]),
                     "scenarios": result["synthetic_counts"], "accepted": result["production_accepted"]}))


if __name__ == "__main__":
    main()
