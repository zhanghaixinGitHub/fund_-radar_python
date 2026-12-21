"""017437 旧审阅去重后按原请求定位。仅查看已存在的证据，不重跑、不回填。"""

import json
from collections import Counter
from datetime import datetime
from hashlib import sha256

from app.commands import fund_daily_f01_huabo_notice as huabo
from app.commands import fund_daily_f01_overseas as overseas
from app.commands import fund_daily_f01_overseas_probe as probe
from app.services.direction_1d_protocol import ZONE, canonical
from app.services.fund_daily_evidence import validate_reading_evidence
from app.services.fund_daily_market_clock import latest_us_close
from app.services.fund_exposure_common import PROJECT, now
from app.services.fund_f04_history import _load
from app.services.fund_ready_overseas import overseas_tasks
from app.services.fund_ready_overseas_access import registry_coverage
from app.services.original_downloads import lookup_original

TARGET = PROJECT / ".local-runs/daily-recovery/reports/2026-12-17/ready-overseas.json"


def _original(sample, xml):
    """按原 URL 和格式查共用下载登记。目录中的摘要只能帮助定位原件。"""
    try:
        found = lookup_original(sample["url"], "xml" if xml else "json", 512 * 1024)
    except ValueError as exc:
        if str(exc) == "ORIGINAL_DOWNLOAD_VERSION_REQUIRED":
            return "AMBIGUOUS"
        raise
    if found is None:
        return "NO_SHARED_RECEIPT"
    raw, receipt = found
    if sha256(raw).hexdigest() != receipt["sha256"] or len(raw) != receipt["byte_count"]:
        raise ValueError("OVERSEAS_ORIGINAL_CHANGED")
    return "RECHECK_REQUIRED" if receipt["sha256"] == sample["response_sha256"] else "DIFFERENT_VERSION"


def _observation(doc, samples):
    body = json.loads(doc["body"])
    if doc["id"].startswith("close:"):
        key, period, check = "price_" + body["symbol"], body["trade_date"], body
        group = "US_CLOSE"
    elif doc["id"].startswith("fx:"):
        key, period, check = "fx", body["date"], {"usd_cny": body["USD_CNY"]}
        group = "USD_CNY"
    elif doc["id"] == "real-yield-dec14":
        key, period, check, group = "real_yield", body["trade_date"], body, "TIPS_10Y"
    else:
        raise ValueError("OVERSEAS_UNKNOWN_OBSERVATION")
    sample = samples[key]
    raw, = [r for r in sample["rows"] if r["trade_date"] == period]
    if (doc["url"] != sample["url"] or doc["raw_sha256"] != overseas.INPUTS[overseas.DISCOVERY]
            or not check.items() <= raw.items()):
        raise ValueError("OVERSEAS_OBSERVATION_CHANGED")
    return key, group, period


def inspect_history():
    data, _, reviews, gaps, _ = _load("017437")
    original = overseas.review()
    limits = probe.review()
    notice = huabo.review()
    if not (data["information_cutoff"] == original["cutoff"] == limits["historical_cutoff"] == notice["cutoff"]):
        raise ValueError("OVERSEAS_CUTOFF_CHANGED")
    cutoff = datetime.fromisoformat(data["information_cutoff"])
    details = overseas._load(overseas.DISCOVERY, overseas.INPUTS[overseas.DISCOVERY])["details"]
    samples = details["samples"]
    documents = {doc["id"]: doc for doc in data["documents"]}
    readings = {(r["kind"], r["ref"]): r for review in reviews for r in review["reading"]}
    requests, unavailable = {}, []
    for (_, ref), row in sorted(readings.items()):
        try:
            validate_reading_evidence(data, [row], cutoff)
        except ValueError as exc:
            if str(exc) != "COMMANDER_DIRECTORY_IS_NOT_VERIFIED_EVIDENCE":
                raise
            key, group, period = _observation(documents[ref], samples)
            if key not in requests:
                requests[key] = _original(samples[key], key == "real_yield")
            unavailable.append(dict(ref=ref, field=group, period=period, original=requests[key]))
    new_cutoff = datetime(2026, 12, 17, 7, tzinfo=ZONE)
    from app.services.fund_evidence_index import Scope

    planned = overseas_tasks(Scope("0" * 64, "017437", "read-only-example", new_cutoff.isoformat()),
                             details["portfolio"], include_rule=False)
    return dict(
        fund_code="017437", historical_cutoff=cutoff.isoformat(), reviewed_unique=len(readings),
        original_rules_passed=len(readings) - len(unavailable), directory_only=unavailable,
        by_field=dict(Counter(r["field"] for r in unavailable)), request_checks=dict(Counter(requests.values())),
        historical_session=original["last_close"], legacy_gaps=gaps, market_samples=len(original["market"]["samples"]),
        historical_fx_matches=[v["day"] for v in limits["comparison"] if v["comparison"] == "MATCH"],
        permissions={item["fields"][0]: item["status"] for item in limits["restrictions"]},
        sec_size_difference=original["filing"]["index_size_difference"],
        huabo=dict(non_open_dates=notice["comparison"]["notice_non_open_dates"],
                   original_sha256=notice["official"]["sha256"], share_sha256=notice["product_summary"]["sha256"],
                   normalized_copy_matches=notice["comparison"]["normalized_body_matches"],
                   verified_t20=notice["verified_t20"]),
        scheduled_example=dict(cutoff=new_cutoff.isoformat(), scheduled_close=latest_us_close(new_cutoff).isoformat(),
                               planned_fields=len(planned), disclosed_symbols=len(details["portfolio"]["watch"]),
                               by_day=dict(Counter(task["required_date"] for task in planned)),
                               actual_close_verified=False, publication_verified=False),
        production_accepted=0, network_requests=0,
        limits="原轮只核固定版本与同请求登记，缺回执不能证明未公开。开放日公告不证明估值日。"
               "新截点按计划交易日历示例，须另核实际停市、公开时间、授权及当轮版本。",
    )


def write_report():
    from app.db.session import get_engine
    from app.services.prediction_trial_v2 import storage_check

    storage_check(now().replace(hour=0, minute=0, second=0, microsecond=0).isoformat())
    result = inspect_history()
    with get_engine().connect() as connection:
        connection.exec_driver_sql("SET TRANSACTION READ ONLY")
        coverage = registry_coverage(connection)
        result["registry_candidates"] = {field: coverage[field]
                                         for field in ("CLOSE:NDX.US", "FX", "US_REAL_YIELD", "OVERSEAS_NAV")}
    raw = canonical(result).encode()
    if TARGET.resolve() != TARGET or not 0 < len(raw) < 12_288:
        raise ValueError("OVERSEAS_REPORT_PATH_OR_SIZE")
    TARGET.parent.mkdir(parents=True, exist_ok=True)
    if not TARGET.exists():
        with TARGET.open("xb") as report:
            report.write(raw)
    if TARGET.stat().st_size != len(raw) or TARGET.read_bytes() != raw:
        raise ValueError("OVERSEAS_REPORT_CHANGED")
    return dict(bytes=len(raw), sha256=sha256(raw).hexdigest(), by_field=result["by_field"],
                request_checks=result["request_checks"], production_accepted=0)


if __name__ == "__main__":
    print(canonical(write_report()))
