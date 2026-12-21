"""只读复查 12 月 16 日原批次的四条账本、两条境内日历及一条境外未决记录。"""

import json
from collections import Counter
from datetime import datetime
from hashlib import sha256
from pathlib import Path

from sqlalchemy import text

from app.commands.fund_daily_inventory_audit import DAY, PROJECT, _load
from app.commands.holding_advice_inventory import core_engine
from app.services.direction_1d_protocol import ZONE, canonical, digest
from app.services.fund_exposure_common import now
from app.services.prediction_daily_guidance import scheduled_information_cutoff
from app.services.prediction_trial_v2 import storage_check
from app.services.prediction_window_v2 import window
from app.services.qdii_valuation_contract import POLICY

BASE = PROJECT / ".local-runs/daily-recovery/reports" / DAY
CODES = ("002112", "008888", "017437")
CALENDAR = "VALUATION_CALENDAR"
DOMESTIC = "现有沪深官方日历规则"

# 只返回布尔值。在库内核本报告固化的持仓和资金版本，禁止回查当前持仓或偏好。
# 原资金摘要是按键排序的紧凑 JSON。日期可能为整数数组，仅对该数组消除分隔空格。
QUERY = """
WITH report AS (
    SELECT generated_at, payload, payload->'personalSnapshot' AS personal
    FROM portfolio_decision_report
    WHERE user_id=:owner AND fund_code=:code AND report_id=:report LIMIT 1
), funding AS (
    SELECT preference_id, confirmed_at, status, payload FROM account_funding_preference
    WHERE user_id=:owner AND confirmed_at <= :attempt
    ORDER BY confirmed_at DESC, revision DESC, scope DESC, preference_id DESC LIMIT 1
)
SELECT payload->>'reportId' = CAST(:report AS text) AND payload->>'fundCode' = :code
       AND payload->>'generatedAt' = :generated AND generated_at <= :ledger_attempt
       AND personal->'portfolioComplete' = 'true'::jsonb
       AND personal#>>'{position,fundCode}' = :code
       AND (personal#>>'{position,shares}')::numeric > 0
       AND personal#>>'{position,availableShares}' IS NOT NULL
       AND personal#>>'{position,frozenShares}' IS NOT NULL
       AND personal#>>'{position,cost}' IS NOT NULL AND personal#>>'{position,holdingGain}' IS NOT NULL
       AND personal->>'knownWeightPct' IS NOT NULL
       AND jsonb_typeof(personal->'orders') = 'array' AND jsonb_typeof(personal->'plans') = 'array'
       AS ledger_match,
       generated_at <= :cutoff AS report_by_cutoff,
       personal->>'preference' IN ('SHORT','BALANCED','LONG') AS preference_in_report,
       (SELECT f.status = 'ACTIVE' AND f.confirmed_at = :confirmed
        AND personal#>>'{funding,preferenceId}' = f.preference_id::text
        AND personal#>>'{funding,status}' = f.status AND personal#>'{funding,input}' = f.payload
        AND (f.payload->>'reviewIntervalDays')::integer > 0
        AND (f.confirmed_at AT TIME ZONE 'Asia/Shanghai')::date
          + (f.payload->>'reviewIntervalDays')::integer = CAST(:due AS date)
        AND (SELECT encode(sha256(convert_to('{' || string_agg(to_json(k)::text || ':' ||
                CASE WHEN k='useDate' AND jsonb_typeof(v)='array' THEN replace(v::text, ', ', ',')
                     ELSE v::text END, ',' ORDER BY k COLLATE "C") || '}', 'UTF8')), 'hex')
             FROM jsonb_each(f.payload) e(k,v)) = :version FROM funding f) AS funding_match
FROM report
"""


def _row(receipt, field, status="REUSED_VERIFIED"):
    rows = [i for i in receipt["items"] if i["field"] == field]
    if (len(rows) != 1 or rows[0]["fund_code"] != receipt["fund_code"]
            or rows[0]["required_date"] != DAY or rows[0]["status"] != status):
        raise ValueError("REVIEW_ROW_MISMATCH")
    attempted = datetime.fromisoformat(rows[0]["attempted_at"])
    if attempted.tzinfo is None or str(attempted.astimezone(ZONE).date()) != DAY:
        raise ValueError("REVIEW_WRONG_DAY")
    return rows[0]


def _archive(folder, code, item):
    """当前建议文件可换版。仅在原目录的限量小索引中，按原编号找补件前已读回的报告。"""
    source = item["observations"]
    if Path(source["readback"]) != folder / "advice-status.json" or not source["report_id"]:
        raise ValueError("REVIEW_ADVICE_PATH")
    latest = _load(folder / "advice-status.json")
    if latest["scope"] != [code] or len(latest["items"]) != 1 or latest["items"][0]["fund_code"] != code:
        raise ValueError("REVIEW_ADVICE_SCOPE")
    files = [p for p in (folder / "versions").glob("*.json") if p.stat().st_size <= 4096]
    if len(files) > 48:
        raise ValueError("REVIEW_INDEX_LIMIT")
    matches = []
    for path in files:
        record = _load(path)
        if digest(record) != path.stem:
            raise ValueError("REVIEW_ARCHIVE_CHANGED")
        if record.get("source_file") != "advice-status.json":
            continue
        value = record["value"]
        if value["scope"] != [code] or len(value["items"]) != 1:
            raise ValueError("REVIEW_ARCHIVE_SCOPE")
        row = value["items"][0]
        if row.get("report_id") != source["report_id"]:
            continue
        checked = datetime.fromisoformat(row["checked_at"])
        if (row["fund_code"] == code and row["read_back"] is True and "advice_ledger" in row["checklist_verified"]
                and checked.tzinfo and str(checked.astimezone(ZONE).date()) == DAY
                and checked <= datetime.fromisoformat(item["attempted_at"])):
            matches.append(row)
    if len({r["generated_at"] for r in matches}) != 1:
        raise ValueError("REVIEW_ORIGINAL_NOT_BOUND")
    flags = {r.get("inputs_current") for r in matches}
    return matches[0]["generated_at"], {
        "matching_archive_versions": len(matches),
        "latest_pointer_changed": latest["items"][0]["report_id"] != source["report_id"],
        "archive_current_flag": "CONFLICT" if flags == {True, False} else "TRUE_ONLY" if flags == {True} else "UNKNOWN",
    }


def _query(conn, params):
    plan = conn.execute(text("EXPLAIN (FORMAT JSON) " + QUERY), params).scalar_one()
    if "Seq Scan" in str(plan):
        raise ValueError("REVIEW_INDEX_REQUIRED")
    return conn.execute(text(QUERY), params).mappings().one_or_none() or {}


def _internal(conn, folder, receipt, owner, cutoff):
    code = receipt["fund_code"]
    ledger = _row(receipt, "advice_ledger")
    funding = _row(receipt, "advice_funding")
    generated, checks = _archive(folder, code, ledger)
    obs = funding["observations"]
    confirmed = datetime.fromisoformat(obs["confirmed_at"])
    attempted = datetime.fromisoformat(funding["attempted_at"])
    if not confirmed.tzinfo or confirmed > attempted or obs["review_due"] <= DAY:
        raise ValueError("REVIEW_FUNDING_TIME")
    db = _query(conn, dict(owner=owner, code=code, report=ledger["observations"]["report_id"],
                           generated=generated, ledger_attempt=datetime.fromisoformat(ledger["attempted_at"]),
                           cutoff=cutoff, confirmed=confirmed, attempt=attempted, due=obs["review_due"],
                           version=obs["funding_version"]))
    return [
        dict(code=code, field="advice_ledger", **checks, report_by_cutoff=db.get("report_by_cutoff"),
             result="REPORT_SNAPSHOT_MATCH" if db.get("ledger_match") else "REPORT_UNRESOLVED"),
        dict(code=code, field="advice_funding", confirmed_by_cutoff=confirmed <= cutoff,
             preference_in_report=db.get("preference_in_report"),
             result="FUNDING_VERSION_MATCH" if db.get("funding_match") else "FUNDING_UNRESOLVED"),
    ]


def _calendar(folder, receipt, profile, business, cutoff):
    code = receipt["fund_code"]
    if code != "017437":
        obs = _row(receipt, CALENDAR)["observations"]
        matched = (profile["template"] == "domestic" and profile["valuation_policy"] == obs["profile"] == DOMESTIC
                   and obs["calendar_version"] == receipt["window"]["calendar_version"])
        return dict(code=code, field=CALENDAR, result="CN_WINDOW_MATCH" if matched else "CN_UNRESOLVED")
    row = _row(receipt, CALENDAR, "REVIEW_REQUIRED")
    obs = row["observations"]
    path = folder / "worker-evidence/017437/derived/cutoff-source-and-business-review.json"
    if Path(row["evidence_ref"]) != path or Path(obs["record"]) != path:
        raise ValueError("REVIEW_CROSS_MARKET_PATH")
    original = _load(path)
    if (profile["template"] != "overseas" or profile["valuation_policy"] != POLICY
            or sha256(path.read_bytes()).hexdigest() != row["evidence_sha256"]
            or obs["field"] != CALENDAR or any(
                obj["fund_code"] != code or obj["job_id"] != receipt["job_id"] or obj["cutoff"] != cutoff.isoformat()
                for obj in (obs, original)
            ) or original["results_by_field"][CALENDAR] != {
                key: row[key] for key in ("summary", "status", "next_source", "public_sources")
            }):
        raise ValueError("REVIEW_CROSS_MARKET_EVIDENCE")
    estimates = {p["horizon"]: p["estimated_end_date"] for p in business["periods"]
                 if p["status"] == "ESTIMATED_SAVED" and not p["counts_as_dated_forecast"]}
    return dict(code=code, field=CALENDAR, result="CROSS_MARKET_PENDING", recorded_estimates=estimates,
                next_step="核实覆盖跨年区间的本基金估值日。开放日公告不能代替估值安排。")


def review(conn, index):
    rows = []
    owner = None
    for code in CODES:
        folder = PROJECT / ".local-runs" / f"daily-prediction-20261216-fund-{code}"
        receipt = _load(folder / "supplement-funds" / f"{code}.json")
        run = _load(folder / "run.json")
        profile = _load(folder / "fund-profiles.json")[code]
        business = _load(folder / "fund-business" / code / "business-status.json")
        cutoff = scheduled_information_cutoff(run["window"], code)
        owner = owner or run["owner_user_id"]
        identity = dict(day=DAY, scope=[code], job_id=run["supplement_run_id"], owner_hash=digest(owner),
                        window=window(cutoff))
        if (not owner or owner != run["owner_user_id"] or run["scope"] != [code] or run["scope_hash"] != digest([code])
                or business["identity"] != identity or business["fund_code"] != code or receipt["fund_code"] != code
                or receipt["day"] != DAY or receipt["job_id"] != identity["job_id"]
                or receipt["window"] != run["window"] or receipt["window"] != identity["window"]
                or index["day"] != DAY or digest(receipt) != index["inputs"][code]["receipt_hash"]):
            raise ValueError("REVIEW_BATCH_MISMATCH")
        rows.append(_calendar(folder, receipt, profile, business, cutoff))
        if code != "017437":
            rows.extend(_internal(conn, folder, receipt, owner, cutoff))
    return dict(day=DAY, cutoff=cutoff.isoformat(), base=identity["window"]["base_nav_date"],
                target=identity["window"]["target_nav_date"], calendar_version=identity["window"]["calendar_version"],
                rows=rows, counts=Counter(r["result"] for r in rows), production_accepted=0,
                scope="账本只核原建议快照和补件时的资金版本。报告生成晚于截点，不能证明截点持仓或偏好。"
                      "归档有效标记冲突时不推断先后。沪深日历只复算原计划窗口，未另核基金临时调整和跨市原件。")


def main():
    since = now().replace(hour=0, minute=0, second=0, microsecond=0).isoformat()
    storage_check(since)
    index = BASE / "inventory-audit.json"
    if index.absolute() != index.resolve() or index.stat().st_size > 200_000:
        raise ValueError("REVIEW_INDEX_PATH")
    engine = core_engine()
    try:
        with engine.connect() as conn:
            conn.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
            conn.execute(text("SET LOCAL statement_timeout = 1000"))
            conn.execute(text("SET LOCAL lock_timeout = 250"))
            conn.execute(text("SET LOCAL enable_seqscan = off"))
            if conn.execute(text("SHOW transaction_read_only")).scalar_one() != "on":
                raise ValueError("REVIEW_READ_ONLY_REQUIRED")
            result = review(conn, json.loads(index.read_bytes()))
            conn.rollback()
    finally:
        engine.dispose()
    path = BASE / "calendar-ledger-review.json"
    raw = canonical(result).encode("utf-8")
    if path.absolute() != path.resolve():
        raise ValueError("REVIEW_OUTPUT_PATH")
    storage_check(since)
    if not path.exists():
        with path.open("xb") as stream:
            stream.write(raw)
    if path.read_bytes() != raw:
        raise ValueError("REVIEW_OUTPUT_CHANGED")
    print(canonical(result["counts"]))


if __name__ == "__main__":
    main()
