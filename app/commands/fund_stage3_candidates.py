"""阶段 3 / T09。按 12 月 16 日的原键做只读追溯。不能作为新批次的发布凭据。"""

import json
import re
from collections import Counter
from datetime import datetime
from hashlib import sha256
from pathlib import Path

from sqlalchemy import select

from app.commands import fund_daily_f01_notices as notices
from app.commands import fund_daily_f02_replay as replay
from app.commands.fund_daily_inventory_audit import DAY, PROJECT, _load
from app.commands.fund_daily_market_timing import CUTOFF, MARKET, ROOT, _timing
from app.db.session import get_nav_sample_storage_engine
from app.integrations.public_fund_reports import BODY_URL, announcement_params
from app.models.fund import SourceRegistry
from app.repositories.fund_sync import TUSHARE_SOURCE_CODE as TS
from app.repositories.fund_sync import TUSHARE_SOURCE_LICENSE_SCOPE as LICENSE
from app.services.direction_1d_protocol import ZONE, canonical, digest
from app.services.fund_exposure_common import now
from app.services.fund_ready_sources_receipts import DEFAULT_DIRECTORY
from app.services.prediction_daily_guidance import scheduled_information_cutoff
from app.services.prediction_trial_v2 import storage_check

PRIOR_HASH = "7f7d1e6ab70e4b8b6cac39c82ee3c84ec626f9f7069a7ecba2a53d3fa6d9c919"
OUT = replay.BASE.parent / "2026-12-17" / "stage3-candidates.json"
NOTICE = "EASTMONEY_NOTICE"
VERSION = "STAGE3_CANDIDATES_V1"
KEY = ("fund_code", "field", "required_date")
KINDS = {"QUOTE": 100, "REPORT": 3, "CALENDAR": 2, "ACCOUNT": 4}


def _require(test, reason):
    if not test:
        raise ValueError("STAGE3_" + reason)


def _stamp(value):
    at = datetime.fromisoformat(value)
    _require(at.tzinfo is not None, "TIMEZONE")
    return at


def _key(row):
    return tuple(row[k] for k in KEY)


def _seal(row):
    return {**row, "receipt_id": digest(row)}


def _small(path, maximum, expected=None):
    _require(path.resolve() == path and 0 < path.stat().st_size <= maximum, "SOURCE_PATH_OR_LIMIT")
    raw = path.read_bytes()
    _require(len(raw) <= maximum and (not expected or sha256(raw).hexdigest() == expected), "SOURCE_HASH")
    return json.loads(raw)


def _registry():
    # 只取两个确定来源的必要字段。核验时间不是合约生效时刻，不能据此倒推历史许可。
    c = SourceRegistry.__table__.c
    query = select(c.source_code, c.enabled, c.authorization_verified_at, c.authorized_api_names,
                   c.license_scope, c.retention_days, c.rate_limit_per_minute).where(c.source_code.in_([TS, NOTICE]))
    with replay._readonly(get_nav_sample_storage_engine()) as conn:
        return {row["source_code"]: dict(row) for row in conn.execute(query).mappings()}


def _access(source, registry, at):
    grant = registry.get(source["source"])
    if not grant:
        return {"state": "NO_MATCHING_REGISTRY", "cutoff_grant": "NOT_PROVEN"}
    checked = grant["authorization_verified_at"]
    apis = grant["authorized_api_names"]
    valid = (source["source"] == TS and grant["source_code"] == TS and grant["enabled"] is True
             and isinstance(apis, list) and source["api"] in apis and grant["license_scope"] == LICENSE
             and checked is not None and checked.tzinfo is not None and checked <= at
             and min(grant["retention_days"], grant["rate_limit_per_minute"]) > 0)
    cutoff = ("REGISTRY_AFTER_CUTOFF" if valid and checked > CUTOFF else
              "NEEDS_FIELD_SCOPE" if valid else "NOT_PROVEN")
    return {"state": "CURRENT_API_REGISTERED" if valid else "SCOPE_UNVERIFIED",
            "registry_hash": digest(grant), "cutoff_grant": cutoff,
            "checked_at": checked.astimezone(ZONE).isoformat() if checked and checked.tzinfo else None,
            "retention_days": grant["retention_days"]}


def _market(source):
    # 只读原请求号对应的指针，不扫描回执目录。旧 daily 的 received_at 实际是请求前计时。
    key = source["request_hash"]
    _require(re.fullmatch("[0-9a-f]{64}", key), "REQUEST_HASH")
    stock = source["api"] == "daily"
    root = MARKET / "queries" if stock else ROOT / "quote-receipts"
    path = root / (key + ".json")
    item = _load(path) if path.exists() else None
    same = bool(item and digest(item) == source["receipt_hash"] and item["sha256"] == source["sha256"])
    result = {"pointer": "SAME_VERSION" if same else "DIFFERENT_VERSION" if item else "ABSENT",
              "first_receipt": "NO_INDEX_PREFETCH_ROUTE"}
    if same:
        times = _timing(item)
        _require(times["received_at"] == source["received_at"]
                 and times.get("pre_request_recorded_at") == source["pre_request_at"], "RECEIPT_CLOCK")
    if source["api"] == "index_daily":
        first = DEFAULT_DIRECTORY / "first" / (key + ".json")
        result["first_receipt"] = "ABSENT"
        if first.exists():
            locator = _load(first)["locator"]
            _require(re.fullmatch("[0-9a-f]{64}", locator), "PREFETCH_LOCATOR")
            proof = _load(ROOT / "quote-receipt-versions" / (locator + ".json"))
            expected = {k: proof[k] for k in ("api", "params", "fields")}
            _require(digest(proof) == locator and digest(expected) == key, "PREFETCH_BINDING")
            result["first_receipt"] = ("DIFFERENT_BODY" if proof["sha256"] != source["sha256"] else
                                       "EARLY_CANDIDATE" if _stamp(proof["received_at"]) <= CUTOFF else "LATE")
            result["prefetch_hash"] = locator
    return result


def _notice_receipt(source, ref):
    article = source["article_id"]
    _require(ref["url"] == BODY_URL == source["url"] and ref["params"] == announcement_params(article)
             and digest([ref["url"], ref["params"]]) == source["request_hash"], "NOTICE_REQUEST")
    if ref["sha256"] != source["sha256"]:
        return {"same_request": "CHANGED_VERSION", "receipt_hash": digest(ref)}
    _require(ref["file"] == "sources/" + source["sha256"] + ".json", "NOTICE_SOURCE")
    return {"same_request": "SAME_HASH", "receipt_hash": digest(ref), "received_at": ref["received_at"],
            "earlier_than_ledger": _stamp(ref["received_at"]) < _stamp(source["received_at"])}


def _report(source, directories):
    subject = source["subject"]
    code = "008888" if subject == "159995" else subject
    article = source["article_id"]
    _require(subject in {"002112", "008888", "159995"} and re.fullmatch(r"AN\d{18}", article), "NOTICE_KEY")
    sample = directories[code]["details"]["samples"]["notice_catalog_" + subject]
    _require(len(sample["rows"]) <= 100 and all(r["fund"] == subject for r in sample["rows"]), "NOTICE_CATALOG")
    after = [r for r in sample["rows"] if source["published_on"] <= r["published_date"] <= DAY]
    changes = [r["article_id"] for r in after if re.search(
        "更正|勘误|撤销|修正|澄清|补充公告|取消|重新披露", r["title_hint"])]
    path = notices.NEWS / "body-receipts" / subject / (article + ".json")
    extra = _notice_receipt(source, _load(path)) if path.exists() else {"same_request": "NO_LOCAL_POINTER"}
    # 同请求早期回执只核其指向的摘要，报告原文由 replay 在允许位置独立读回，不复制同版正文。
    return {"additional_receipt": extra, "catalog_version": sample["response_sha256"],
            "catalog_seen_at": sample["observed_at"], "sample_entries": len(after),
            "possible_corrections": changes, "correction_coverage": "SAMPLED_TITLES_ONLY"}


def _source_checks(rechecked, directories, registry, at):
    result = {}
    for sha, item in rechecked["sources"].items():
        is_quote = item["source"] == TS
        _require(is_quote or item["source"] == NOTICE, "PROVIDER")
        proof = _market(item) if is_quote else _report(item, directories)
        base = {k: item[k] for k in ("source", "size", "request_hash", "receipt_hash", "received_at",
                                    "published_at", "expires_at")}
        result[sha] = _seal({**base, "sha256": sha, "api": item.get("api"), "subject": item.get("subject"),
                             "pre_request_at": item.get("pre_request_at"), "published_day": item.get("published_on"),
                             "current_access": _access(item, registry, at), "follow_up": proof,
                             "storage_at_review": ("UNKNOWN" if not item.get("expires_at") else
                                                   "WITHIN" if at < _stamp(item["expires_at"]) else "EXPIRED")})
    return result


def _decision(row):
    kind = row["type"]
    if kind == "QUOTE":
        status, reason = (("REQUEST_ONLY_AFTER_CUTOFF", "旧记录只有截点后的请求前计时，缺实收时刻。")
                          if row["time"] == "LATE_PRE_REQUEST_ONLY" else
                          ("RECEIVED_AFTER_CUTOFF", "同版回执晚于截点，缺当时已公开及已收取的证据。"))
        return status, reason, "出现同请求同版本的早期凭据、原用途授权及查变记录时再核。"
    if kind == "REPORT":
        return ("REPORT_SCOPE_ONLY", "正文、报告期和份额或目标基金相符，缺准确公开时刻、适用许可和完整更正排查。",
                "取得发布方时间证据、对应期间许可及完整更正链时再核。")
    if kind == "CALENDAR":
        return ("WINDOW_ONLY", "原窗口与境内日历一致，未证实临时调整。",
                "出现本基金当日生效的估值或暂停安排时复核。")
    if row["field"] == "advice_funding":
        return ("FUNDING_VERSION_ONLY", "本人原资金安排版本匹配，仅供该账户核查。",
                "下一获准批次按当时有效的资金版本重核。")
    conflict = row["verification"]["archive_current_flag"] == "CONFLICT"
    return ("ACCOUNT_ARCHIVE_CONFLICT" if conflict else "ACCOUNT_SNAPSHOT_AFTER_CUTOFF",
            "同版快照的有效标记冲突，原建议晚于截点。" if conflict else "原账户建议快照匹配，报告晚于截点。",
            "只按原账户、有效时间及不可变版本复核，不用最新指针倒推。")


def _candidate(row, sources):
    status, reason, action = _decision(row)
    kind = "ACCOUNT" if row["type"] == "PRIVATE_VERSION" else row["type"]
    checks = {"scope": row.get("scope", "ORIGINAL_ACCOUNT" if kind == "ACCOUNT" else "ORIGINAL_WINDOW"),
              "time": row.get("time", "ORIGINAL_VERSION"), "fact_hash": row["fact_hash"]}
    if "sha256" in row:
        source = sources[row["sha256"]]
        checks.update(source_sha256=row["sha256"], receipt=source["receipt_id"],
                      permission=source["current_access"]["cutoff_grant"], exact_public_time=False,
                      matching_bytes=True, corrections_verified=False)
    else:
        checks.update(verification=row["verification"],
                      permission="ACCOUNT_ONLY" if kind == "ACCOUNT" else "LOCAL_ONLY")
    return _seal({**{k: row[k] for k in KEY}, "ordinal": row["ordinal"], "old_status": "REUSED_VERIFIED",
                  "kind": kind, "checks": checks, "status": status, "reason": reason,
                  "next_check": action, "accepted": False})


def _other_row(row, index, ordinal, ledger, folder, directory):
    code = row["fund_code"]
    ref = Path(row["evidence_ref"])
    _require(_key(row) == _key(index) and row["status"] == index["old_status"], "OLD_ROW")
    base = {**{k: row[k] for k in KEY}, "ordinal": ordinal, "old_status": row["status"], "accepted": False}
    if not ref.is_absolute():
        ref = PROJECT / ref
    if not row.get("evidence_sha256"):
        _require(ref == folder / "supplement-funds" / (code + ".json")
                 and index["self_ref"] and not index["top_hash"], "SELF_REFERENCE")
        return _seal({**base, "evidence": "SELF_ONLY", "public_count": 0, "exact_public_times": 0,
                      "reason": "台账自指，不构成独立查证记录。"})
    same = (directory["fund_code"] == code and directory["cutoff"] == CUTOFF.isoformat()
            and index["top_hash"] and not index["self_ref"])
    if code != "017437":
        _require(same and ref == folder / "worker-evidence" / code / "observations/discovery.json"
                 and directory["evidence_eligible"] is False, "DISCOVERY_SCOPE")
        evidence, reason = "DIRECTORY_ONLY", "目录观察记录可读，仅作线索。"
    else:
        _require(same and ref == folder / "worker-evidence" / code / "derived/cutoff-source-and-business-review.json"
                 and directory["job_id"] == ledger["job_id"], "DERIVED_SCOPE")
        expected = directory["results_by_field"][row["field"]]
        _require({"status", "public_sources", "summary", "next_source"} <= expected.keys()
                 and all(row.get(k) == v for k, v in expected.items()), "DERIVED_BINDING")
        evidence, reason = "DERIVED_ONLY", "同批汇总文件及条目相符，未据此认定底层原件、许可或截点通过。"
    public = row.get("public_sources", [])
    exact = [s["published_at"] for s in public if s.get("published_at")]
    return _seal({**base, "evidence": evidence, "source_sha256": row["evidence_sha256"], "public_count": len(public),
                  "exact_public_times": len(exact), "stated_by_cutoff": sum(_stamp(v) <= CUTOFF for v in exact),
                  "reason": reason})


def _remaining(inventory):
    directories, other, proofs = {}, [], {}
    rows = {_key(r): (n, r) for n, r in enumerate(inventory["rows"], 1)}
    _require(len(rows) == 203, "ROW_SET")
    for code in ("002112", "008888", "017437"):
        folder = PROJECT / ".local-runs" / ("daily-prediction-20261216-fund-" + code)
        ledger = _load(folder / "supplement-funds" / (code + ".json"))
        _require(ledger["fund_code"] == code and ledger["day"] == DAY
                 and digest(ledger) == inventory["inputs"][code]["receipt_hash"]
                 and scheduled_information_cutoff(ledger["window"], code) == CUTOFF, "LEDGER_SCOPE")
        items = [r for r in ledger["items"] if r["status"] != "REUSED_VERIFIED"]
        hashes = {r["evidence_sha256"] for r in items if r.get("evidence_sha256")}
        _require(len(hashes) == 1, "DERIVED_SET")
        checksum = hashes.pop()
        suffix = "derived/cutoff-source-and-business-review.json" if code == "017437" else "observations/discovery.json"
        path = folder / "worker-evidence" / code / suffix
        directory = replay._pinned(path, checksum)
        directories[code] = directory
        proofs[code] = dict(ledger=digest(ledger), evidence=checksum, cutoff=directory["cutoff"])
        for item in items:
            ordinal, index = rows[_key(item)]
            _require(item["fund_code"] == code, "LEDGER_FUND")
            other.append(_other_row(item, index, ordinal, ledger, folder, directory))
    return directories, other, proofs


def _recheck(previous, current):
    # F02 的读回包含 8 份原件、5 份不可变行情回执、基金观察名单以及账号和日历版本。
    # 复查沿用只读事务。核查时刻和对应的诊断摘要会变化，不借用上次回执冒充本次读取。
    replay.verify(previous)
    replay.verify(current)
    _require(previous["sources"] == current["sources"], "HISTORICAL_SOURCE_CHANGED")

    def facts(report):
        return [{k: v for k, v in r.items() if k not in {"evidence_sha256", "context_hash"}} for r in report["rows"]]

    _require(facts(previous) == facts(current), "HISTORICAL_ROW_CHANGED")


def verify(report, inventory):
    rows, other = report["rows"], report["other_rows"]
    _require(report["version"] == VERSION and report["production_accepted"] == 0
             and report["input_sha256"] == {**replay.AUDITS, "f02-replay": PRIOR_HASH}
             and report["cutoff"] == CUTOFF.isoformat() and _stamp(report["checked_at"]) > CUTOFF,
             "HEADER")
    _require(len(rows) == 109 and len(other) == 94 and Counter(r["kind"] for r in rows) == KINDS
             and Counter(r["status"] for r in rows) == report["counts"], "COUNTS")
    expected = inventory["rows"]
    combined = sorted(rows + other, key=lambda r: r["ordinal"])
    _require(len(expected) == len({_key(x) for x in combined}) == 203, "ROW_SET")
    for ordinal, (r, original) in enumerate(zip(combined, expected, strict=True), 1):
        _require(_key(r) == _key(original) and r["ordinal"] == ordinal and r["old_status"] == original["old_status"]
                 and r["accepted"] is False and r["receipt_id"] == digest({k: v for k, v in r.items()
                                                                          if k != "receipt_id"}), "ROW_RECEIPT")
    sources = report["sources"]
    _require(len(sources) == 8 and {r["checks"]["source_sha256"] for r in rows
                                   if r["kind"] in {"QUOTE", "REPORT"}} == sources.keys(), "SOURCE_SET")
    for h, source in sources.items():
        _require(h == source["sha256"] and source["receipt_id"] == digest({k: v for k, v in source.items()
                                                                         if k != "receipt_id"}), "SOURCE_RECEIPT")
    for r in rows:
        checks = r["checks"]
        if r["kind"] in {"QUOTE", "REPORT"}:
            src = sources[checks["source_sha256"]]
            _require(src["receipt_id"] == checks["receipt"] and checks["matching_bytes"] is True
                     and checks["permission"] == src["current_access"]["cutoff_grant"]
                     and checks["exact_public_time"] is False and checks["corrections_verified"] is False,
                     "SOURCE_BINDING")
    _require(report["report_id"] == digest({k: v for k, v in report.items() if k != "report_id"}), "REPORT_HASH")
    return True


def review():
    inventory = replay._audit("inventory-audit")
    previous = _small(replay.BASE / "f02-replay.json", 100_000, PRIOR_HASH)
    current = replay.review()
    _recheck(previous, current)
    directories, other, proofs = _remaining(inventory)
    at = now()
    sources = _source_checks(current, directories, _registry(), at)
    rows = sorted((_candidate(row, sources) for row in current["rows"]), key=lambda r: r["ordinal"])
    result = {"version": VERSION, "checked_at": at.isoformat(), "day": DAY, "cutoff": CUTOFF.isoformat(),
              "input_sha256": {**replay.AUDITS, "f02-replay": PRIOR_HASH}, "file_checks": proofs,
              "replay_sha256": digest(current), "sources": sources, "rows": rows,
              "other_rows": sorted(other, key=lambda r: r["ordinal"]), "production_accepted": 0,
              "counts": dict(Counter(r["status"] for r in rows)),
              "evidence_counts": dict(Counter(r["evidence"] for r in other)),
              "scope": "旧批次只读核实。仅核登记用途及指定位置，当前登记不倒推旧授权。"
                       "目录按固定样本检查标题，不能排除全部更正。历史证据不可写回业务结果。"}
    result["report_id"] = digest(result)
    verify(result, inventory)
    return result


def main():
    since = now().replace(hour=0, minute=0, second=0, microsecond=0).isoformat()
    storage_check(since)
    result = review()
    raw = canonical(result).encode()
    _require(len(raw) <= 256 * 1024 and OUT.resolve() == OUT, "OUTPUT_BOUNDARY")
    storage_check(since)
    if not OUT.exists():
        with OUT.open("xb") as stream:
            stream.write(raw)
    saved = _small(OUT, 256 * 1024)
    verify(saved, replay._audit("inventory-audit"))
    # 日内可重复核查，不覆盖首份诊断。不忽略登记、证据或结论的变化。
    volatile = {"checked_at", "report_id", "replay_sha256"}
    _require({k: v for k, v in saved.items() if k not in volatile}
             == {k: v for k, v in result.items() if k not in volatile}, "DIAGNOSTIC_CHANGED")
    print(canonical({"report_id": saved["report_id"], "rechecked_at": result["checked_at"],
                     "counts": saved["counts"], "other": saved["evidence_counts"], "production_accepted": 0}))


if __name__ == "__main__":
    main()
