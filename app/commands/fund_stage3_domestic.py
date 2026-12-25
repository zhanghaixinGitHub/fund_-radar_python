"""阶段 3 个人研究来源核查。显式单次小样本，无后台任务、入库或业务通过项。"""

import argparse
import json
import time
from collections import Counter
from dataclasses import replace
from datetime import date, datetime
from decimal import Decimal
from hashlib import sha256

import httpx
from sqlalchemy import select, text

from app.commands import fund_daily_source_probe as probe
from app.commands.fund_daily_f01_qualification import UNITS, WINDOW, sample_switches
from app.commands.fund_daily_publisher_review import compare
from app.core.config import get_settings
from app.db.session import get_nav_preview_engine
from app.integrations import tushare_access
from app.integrations.dbfund_supplement import NAV_URL, PRODUCT
from app.integrations.fund_pilot_markets import CHIPS, index_quotes
from app.integrations.fund_publisher_samples import PAGES, csindex_000171, publisher_nav
from app.models.fund import SourceRegistry
from app.repositories.fund_sync import TUSHARE_AUTHORIZED_API_NAMES as APIS
from app.repositories.fund_sync import TUSHARE_SOURCE_CODE as TS
from app.repositories.fund_sync import TUSHARE_SOURCE_LICENSE_SCOPE as SCOPE
from app.services.direction_1d_protocol import calendar, canonical, digest
from app.services.fund_daily_budget import GATE_ROOT
from app.services.fund_exposure_common import now
from app.services.official_fund_nav import DBFUND_SOURCE_CODE as DB
from app.services.official_fund_nav import official_nav_pages
from app.services.prediction_trial_v2 import storage_check

DAY = date(2026, 12, 17)
PREVIOUS = date(2026, 12, 15)
TARGET = date(2026, 12, 16)
WEEKEND = date(2026, 12, 13)
REPORT = GATE_ROOT / "reports" / str(DAY) / "stage3-domestic.json"
DB_SCOPE = "德邦基金官网公开基金份额净值；仅用于本机基金雷达展示、分析和模拟账本。"
INDEXES = ("000300.SH", "000905.SH", "000171.SH", "980017.SZ")
FUNDS = ("002112", "008888", "017437")
PEERS = ("012630", "012970")
PUBLISHERS = {"002112": NAV_URL, **PAGES, "980017.SZ": CHIPS}
STOP = {"AUTH_FAILED", "RATE_LIMITED", "HTTP_DENIED", "REQUEST_BUDGET_BUSY"}
LIMIT = 512 * 1024
SCOPE_NOTE = "限本机个人研究诊断，不改登记，不留整份响应，不补历史时点，不作当日正式收取或授权凭据。"


def cases():
    # 13 项每项至少一例。保留四只指数和三只基金的同日对照，单列同类分红、休市日。
    selected = []
    for case in probe.CASES:
        if case.api == "fund_basic" and case.code != "002112.OF":
            continue
        if case.api == "fund_div":
            case = probe.DIVIDEND_DETAIL
        elif case.api == "fund_nav":
            case = replace(case, start="20261214", end="20261216", max_rows=3)
        elif case.start == case.end == probe.SAMPLE_DAY:
            case = replace(case, start="20261216", end="20261216")
        selected.append(case)
    selected.extend(replace(probe.DIVIDEND_DETAIL, code=code + ".OF", max_rows=100) for code in PEERS)
    selected.append(probe.BOUNDARIES[-1])
    if len(selected) != 21 or {c.api for c in selected} != set(APIS):
        raise ValueError("DOMESTIC_SAMPLE_BUDGET_OR_SCOPE_CHANGED")
    return selected


def registry(at):
    with get_nav_preview_engine().connect() as conn:
        conn.execute(text("SET TRANSACTION READ ONLY"))
        conn.execute(text("SET LOCAL statement_timeout=1200"))
        if conn.scalar(text("SHOW transaction_read_only")) != "on":
            raise ValueError("DOMESTIC_READ_ONLY_REQUIRED")
        rows = conn.execute(select(SourceRegistry.__table__).where(
            SourceRegistry.source_code.in_([TS, DB]))).mappings().all()
        conn.rollback()
    return {code: grant(next((r for r in rows if r["source_code"] == code), {}), code, at)
            for code in (TS, DB)}


def grant(row, code, at):
    verified = row.get("authorization_verified_at")
    names = row.get("authorized_api_names")
    rate = row.get("rate_limit_per_minute")
    retention = row.get("retention_days")
    ok = (row.get("source_code") == code and row.get("enabled") is True
          and row.get("license_scope") == {TS: SCOPE, DB: DB_SCOPE}[code]
          and isinstance(verified, datetime) and verified.tzinfo is not None and verified <= at
          and type(rate) is int and rate > 0 and type(retention) is int and retention > 0
          and isinstance(names, list) and all(isinstance(n, str) for n in names))
    allowed = set(names) & (set(APIS) if code == TS else {"fund_nav"}) if ok else set()
    return {"status": "REGISTERED" if allowed else "NO_PERMISSION", "apis": sorted(allowed),
            "verified_at": verified.isoformat() if verified else None,
            "valid_until": None, "rate_per_minute": rate, "retention_days": retention,
            "version": digest([code, row.get("source_id"), row.get("license_scope"), verified, names, rate, retention]),
            "allowed_use": "本机基金雷达，限登记接口和用途。保留天数不代表许可截止日期。"}


def bounded(http, url, deadline, *, payload=None, params=None, referer=None, rate=45):
    cap = probe.LIMIT_BYTES if payload else LIMIT
    method = "POST" if payload else "GET"
    if time.monotonic() >= deadline:
        return {"status": "BUDGET_REACHED"}, None
    if payload:
        if url != probe.API:
            return {"status": "NO_PERMISSION"}, None
        try:
            tushare_access.reserve_free(payload["api_name"], payload["params"], min(45, rate))
        except tushare_access.TushareAccessDenied as error:
            return {"status": str(error)}, None
        if time.monotonic() >= deadline:
            return {"status": "BUDGET_REACHED"}, None
    record = {"started_at": now().isoformat()}
    try:
        with http.stream(method, url, json=payload, params=params,
                         headers={"Referer": referer} if referer else None) as response:
            record["http"] = response.status_code
            if response.status_code != 200:
                reason = {401: "HTTP_DENIED", 403: "HTTP_DENIED", 429: "RATE_LIMITED"}.get(
                    response.status_code, "HTTP_ERROR")
                return {**record, "status": reason, "finished_at": now().isoformat()}, None
            raw = bytearray()
            for chunk in response.iter_bytes(chunk_size=8192):
                if len(raw) + len(chunk) > cap or time.monotonic() >= deadline:
                    reason = "RESPONSE_LIMIT" if len(raw) + len(chunk) > cap else "BUDGET_REACHED"
                    return {**record, "status": reason, "finished_at": now().isoformat()}, None
                raw.extend(chunk)
    except httpx.HTTPError:
        return {**record, "status": "NETWORK_ERROR", "finished_at": now().isoformat()}, None
    record.update(received_at=now().isoformat(), response_sha256=sha256(raw).hexdigest(),
                  response_bytes=len(raw), published_at=None)
    if record["received_at"] < record["started_at"]:
        return {**record, "status": "CLOCK_REVERSED"}, None
    return record, bytes(raw)


def vendor_sample(case, raw):
    try:
        body = json.loads(raw)
        result = probe.assess(case, body)
        if result["status"] != "SAMPLE":
            return result, {}
        rows = [dict(zip(body["data"]["fields"], values, strict=True)) for values in body["data"]["items"]]
        if case.api == "fund_nav":
            nav = {}
            for row in rows:
                day = date.fromisoformat(row["nav_date"]).isoformat()
                nav[day] = dict(fund_code=case.code[:6], nav_date=day, unit_nav=row["unit_nav"],
                                accumulated_nav=row["accum_nav"])
            return result, nav
        if case.api == "index_daily":
            row, = rows
            close, previous, change = (Decimal(str(row[k])) for k in ("close", "pre_close", "pct_chg"))
            if abs((close - previous) * 100 / previous - change) > Decimal("0.01"):
                return {"status": "INCONSISTENT_CHANGE"}, {}
            return result, {"close": close}
        if case.api == "fund_div" and case.code[:6] in PEERS:
            for row in rows:
                if row["div_proc"] != "实施" or any(not row.get(k) for k in ("ann_date", "record_date", "pay_date")):
                    return {"status": "PROCESS_REVIEW"}, {}
                for key in ("ann_date", "record_date", "pay_date"):
                    date.fromisoformat(row[key])
        return result, {}
    except (KeyError, TypeError, ValueError, ArithmeticError):
        return {"status": "FORMAT_CHANGED"}, {}


def publisher_sample(subject, raw):
    try:
        if subject == "002112":
            def get_page(params):
                if params["pages"] != "1-100":
                    raise ValueError("TRUNCATED")
                return raw

            rows = official_nav_pages(subject, date(2026, 12, 14), TARGET, get_page)
            values = {str(row.nav_date): dict(fund_code=subject, nav_date=str(row.nav_date),
                                             unit_nav=str(row.unit_nav), accumulated_nav=str(row.accumulated_nav))
                      for row in rows}
            return {"status": "SAMPLE" if values else "EMPTY", "dates": sorted(values), "pages": 1}, values
        if subject in FUNDS:
            row = publisher_nav(raw, subject)
            if date.fromisoformat(row["nav_date"]) > DAY:
                return {"status": "FUTURE_NAV_DATE"}, {}
            return {"status": "SAMPLE", "dates": [row["nav_date"]]}, {row["nav_date"]: row}
        if subject == "000171.SH":
            data = csindex_000171(raw, PREVIOUS, TARGET)
            close = Decimal(data["close"])
        elif subject == "980017.SZ":
            rows = index_quotes(raw, datetime.fromisoformat("2026-12-17T00:30:00+08:00"))
            same = [r for r in rows if r["trade_date"] == str(TARGET)]
            if len(same) != 1:
                return {"status": "DUPLICATE" if same else "DATE_MISSING"}, {}
            close = Decimal(str(same[0]["close"]))
            if not close.is_finite() or close <= 0:
                raise ValueError("INVALID_CLOSE")
        else:
            raise ValueError("INVALID_SCOPE")
        return {"status": "SAMPLE", "dates": [str(TARGET)]}, {"close": close}
    except (KeyError, TypeError, AttributeError, IndexError, ValueError, ArithmeticError, OSError) as err:
        return {"status": "TRUNCATED" if str(err) == "TRUNCATED" else "FORMAT_CHANGED"}, {}


def sample_id(case):
    return f"{case.api}/{case.code or 'directory'}" + ("/weekend" if case == probe.BOUNDARIES[-1] else "")


def collect(grants, live, settings, http):
    deadline = time.monotonic() + probe.MAX_SECONDS
    samples, values = {}, {}
    authority = grants[TS]
    configured = settings.tushare_api_url.rstrip("/") == probe.API == "https://api.tushare.pro"
    token = settings.tushare_token.get_secret_value() if configured and live and authority["apis"] else ""
    failures = 0
    halted = None
    for case in cases():
        key = sample_id(case)
        row = {"source": TS, "api": case.api, "subject": case.code, "params": case.params(),
               "fields": case.fields, "unit": UNITS[case.api], "grant_version": authority["version"]}
        samples[key] = row
        if case.api not in authority["apis"]:
            row["status"] = "NO_PERMISSION"
        elif not live:
            row["status"] = "NOT_TESTED"
        elif not token:
            row["status"] = "CONFIG_UNAVAILABLE"
        elif halted or time.monotonic() >= deadline:
            row["status"] = halted or "BUDGET_REACHED"
        else:
            try:
                response, raw = bounded(http, probe.API, deadline, rate=authority["rate_per_minute"], payload={
                    "api_name": case.api, "fields": case.fields, "params": case.params(), "token": token})
                row.update(response)
                if raw is not None:
                    outcome, values[key] = vendor_sample(case, raw)
                    row.update(outcome)
            except RuntimeError:
                row["status"] = "REQUEST_BUDGET_BUSY"
            if row["status"] in STOP:
                halted = "STOPPED_AFTER_REJECTION"
            failures = failures + 1 if row["status"] in {"NETWORK_ERROR", "HTTP_ERROR"} else 0
            if failures >= 2:
                halted = "STOPPED_AFTER_FAILURES"
    params = {"002112": {"fundcode": "002112", "from": "2026-12-14", "to": "2026-12-16", "pages": "1-100"},
              "000171.SH": {"indexCode": "000171", "startDate": "20261215", "endDate": "20261216"}}
    for subject, url in PUBLISHERS.items():
        key = "official/" + subject
        row = {"source": DB if subject == "002112" else "MANUAL_PUBLIC_CHECK", "url": url, "subject": subject,
               "params": params.get(subject, {}), "unit": UNITS["fund_nav" if subject in FUNDS else "index_daily"]}
        samples[key] = row
        if subject == "002112" and "fund_nav" not in grants[DB]["apis"]:
            row["status"] = "NO_PERMISSION"
        elif not live:
            row["status"] = "NOT_TESTED"
        else:
            response, raw = bounded(http, url, deadline, params=params.get(subject),
                                    referer=PRODUCT if subject == "002112" else None)
            row.update(response)
            if raw is not None:
                outcome, values[key] = publisher_sample(subject, raw)
                row.update(outcome)
    return samples, values


def summarize(samples, values):
    nav, indexes, peers, apis = {}, {}, {}, {}
    for code in FUNDS:
        official, vendor = "official/" + code, "fund_nav/" + code + ".OF"
        primary, secondary = values.get(official, {}), values.get(vendor, {})
        days = sorted(set(primary) | set(secondary) | {str(TARGET)})
        by_day = {day: compare(code, day, primary.get(day), secondary.get(day)) for day in days}
        nav[code] = {"sample_ids": [official, vendor], "checks": by_day, "status": by_day[str(TARGET)],
                     "same_origin": True, "latest_compared": max(set(primary) & set(secondary), default=None),
                     "production_route": "REGISTERED_PRIMARY_AND_BACKUP" if code == "002112" else "TS_MANUAL_OFFICIAL",
                     "recheck": "净值或公告日变化后按同日同份额核单位及累计净值。冲突隔离，官网访问不授予自动保存权。"}
    for code in INDEXES:
        official, vendor = "official/" + code, "index_daily/" + code
        first, second = values.get(official, {}).get("close"), values.get(vendor, {}).get("close")
        status = "NOT_VERIFIED"
        if first is not None and second is not None:
            status = "MATCH" if first == second else "CONFLICT"
        elif second is not None:
            status = "VENDOR_SAMPLE"
        elif first is not None:
            status = "MANUAL_ONLY"
        indexes[code] = {"sample_ids": [k for k in (official, vendor) if k in samples], "status": status,
                         "receipts_before_cutoff": False, "independent_confirmations": 0,
                         "recheck": "需下一次交易日 17 时后、基金计划时刻前实际收取。发布方与转发同源，冲突隔离。"}
    for code in PEERS:
        key = f"fund_div/{code}.OF"
        sample = samples[key]
        peers[code] = {"sample_ids": [key], "status": sample["status"], "zero_inferred": False,
                       "recheck": "同份额实施公告和除息明细逐项复核。空表须另核管理人完整分红区间，不能作零。"}
    for api in sorted(APIS):
        ids = [k for k, v in samples.items() if v.get("api") == api]
        statuses = Counter(samples[k]["status"] for k in ids)
        apis[api] = {"sample_ids": ids, "status": "SAMPLE" if statuses["SAMPLE"] else "NOT_CONFIRMED",
                     "counts": dict(statuses), "normal_window": NORMAL_TIMES.get(api, "未核准点"),
                     "latest_window": None}
    return dict(apis=apis, nav_checks=nav, index_checks=indexes, peer_dividends=peers)


def run(live=False, *, transport=None):
    checked = now()
    if checked.date() != DAY and live:
        raise ValueError("STAGE3_NEW_DATED_PLAN_REQUIRED")
    sessions, version = calendar()
    if [d for d in sessions if WEEKEND <= d <= TARGET] != [date(2026, 12, 14), PREVIOUS, TARGET]:
        raise ValueError("DOMESTIC_SESSION_MISMATCH")
    grants = registry(checked)
    with httpx.Client(transport=transport, follow_redirects=False, timeout=httpx.Timeout(5.0, connect=3.0)) as http:
        samples, values = collect(grants, live, get_settings(), http)
    if live and registry(now()) != grants:
        raise ValueError("DOMESTIC_REGISTRATION_CHANGED")
    summary = summarize(samples, values)
    samples_seen = sum(row["status"] == "SAMPLE" for row in summary["apis"].values())
    return {"status": "CHECKED_WITH_LIMITS" if live else "PLAN", "checked_at": checked.isoformat(),
            "finished_at": now().isoformat(), "period": str(TARGET), "calendar_hash": version,
            "network_requests": sum("started_at" in r for r in samples.values()), "scope": SCOPE_NOTE,
            "grants": grants, "apis_with_sample": samples_seen, "samples": samples, **summary,
            "boundaries": {"real": ["daily/000988.SZ/weekend", "fund_div/002112.OF", "official/002112"],
                           "isolated": {key: result["decision"] for key, result in sample_switches().items()}},
            "timezone": "Asia/Shanghai", "production_accepted": 0, "production_writes": False,
            "limits": {"vendor_rate_per_minute": 45, "vendor_bytes": probe.LIMIT_BYTES, "official_bytes": LIMIT,
                       "vendor_requests": 21, "manual_publisher_requests": 5,
                       "start_budget_seconds": probe.MAX_SECONDS},
            "official_docs": {"fund_div": "https://tushare.pro/document/2?doc_id=120",
                              "fund_nav": "https://tushare.pro/document/2?doc_id=119",
                              "index_daily": "https://tushare.pro/document/2?doc_id=95"}}


FOLLOW = REPORT.with_name("stage3-domestic-followup.json")
FIRST_HASH = "063b905edca32410355c0d823ee48186b4fb09d209cf01d2f11fedaec4f50589"
RATING_HASH = "88e338ace43833fef7930efaa9c60db2558dbe601e993e2cf4fcd14676d543dc"
HISTORY = probe.Case("fund_nav", "002112.OF", "ts_code,ann_date,nav_date,unit_nav,accum_nav,adj_nav",
                     "20261125", "20261130", 30)
MANAGER = next(c for c in probe.CASES if c.api == "fund_manager")
INDEX_NAME = "中国战略新兴产业成份指数"


def old_range():
    from app.commands import fund_daily_f01_rating as prior

    initial = REPORT.read_bytes()
    raw = (GATE_ROOT / "reports/2026-12-16/f01-rating.json").read_bytes()
    if sha256(initial).hexdigest() != FIRST_HASH or sha256(raw).hexdigest() != RATING_HASH:
        raise ValueError("STAGE3_RECEIPT_CHANGED")
    evidence = json.loads(raw)["funds"]["002112"]
    packet = prior.review("002112")
    ref = packet["sources"][packet["target_nav_ref"]]
    doc = prior._archive(ref)
    if (ref["sha256"] != evidence["original"] or evidence["status"] != "QUARANTINE_RANGE"
            or ref["params"] != HISTORY.params() or doc["data"]["fields"] != HISTORY.fields.split(",")):
        raise ValueError("STAGE3_RANGE_EVIDENCE_CHANGED")
    inside, outside = prior.split_nav(prior.table(doc, ref, "fund_nav"), HISTORY.params())
    if len(inside) != 4 or len(outside) != 20:
        raise ValueError("STAGE3_RANGE_SIZE_CHANGED")
    return inside, json.loads(initial)


def detail(case, raw, old=None, market=None):
    from app.commands.fund_daily_f01_rating import split_nav

    basic, _ = vendor_sample(case, raw)
    if basic["status"] not in {"SAMPLE", "WRONG_DATE", "FORMAT_CHANGED", "OUTSIDE_SAMPLE"}:
        return basic
    try:
        body = json.loads(raw)
        data = body["data"]
        if (body["code"] != 0 or data.get("has_more") is not False
                or data["fields"] != case.fields.split(",") or len(data["items"]) > case.max_rows):
            return {**basic, "status": "INCOMPLETE_OR_COLUMNS_CHANGED",
                    "fields_match": data["fields"] == case.fields.split(","),
                    "column_count": len(data["fields"]), "rows": len(data["items"])}
        rows = [dict(zip(data["fields"], v, strict=True)) for v in data["items"]]
        if not rows or any(row["ts_code"] != case.code for row in rows):
            return {"status": "WRONG_CODE"}
        if case.api == "index_basic":
            row, = rows
            same = row["fullname"] == INDEX_NAME and row["market"] == market
            return {"status": "IDENTITY_MATCH" if same else "IDENTITY_UNCONFIRMED", "rows": 1,
                    "exact_fullname": row["fullname"] == INDEX_NAME, "exact_market": row["market"] == market,
                    "fullname_present": bool(row["fullname"])}
        if case.api == "fund_manager":
            reasons = Counter()
            for row in rows:
                dates = {}
                for field in ("begin_date", "end_date"):
                    value = row[field]
                    if not value:
                        reasons[field + "_missing"] += 1
                    elif not isinstance(value, str):
                        reasons[field + "_type"] += 1
                    else:
                        try:
                            dates[field] = probe._date(value)
                        except ValueError:
                            reasons[field + "_invalid"] += 1
                if len(dates) == 2 and dates["begin_date"] > dates["end_date"]:
                    reasons["date_order"] += 1
            return {**basic, "rows": len(rows), "fields_match": True, "field_checks": dict(reasons)}
        if case != HISTORY:
            return basic
        inside, outside = split_nav(rows, case.params())
        same = {day: inside.get(day) == old[day] for day in sorted(old)}
        aligned = not outside and set(inside) == set(old) and all(same.values())
        return {"status": "SAME_FOUR_IN_RANGE" if aligned else "QUARANTINE_RANGE_OR_VALUE",
                "rows": len(rows), "days": sorted(inside), "outside_count": len(outside),
                "matched_all_requested_values": same, "missing_dates": sorted(set(old) - set(inside))}
    except (KeyError, ValueError, TypeError, ArithmeticError, AttributeError, AssertionError):
        return {"status": "FORMAT_CHANGED"}


def follow_up():
    at = now()
    if at.date() != DAY:
        raise ValueError("STAGE3_NEW_DATED_PLAN_REQUIRED")
    old, first = old_range()
    grants = registry(at)
    grant_ts = grants[TS]
    settings = get_settings()
    if grants != first["grants"] or settings.tushare_api_url.rstrip("/") != probe.API or probe.API != (
            "https://api.tushare.pro"):
        raise ValueError("STAGE3_REGISTRATION_OR_ENDPOINT_CHANGED")
    token = settings.tushare_token.get_secret_value()
    items = {}
    start = time.monotonic()
    queries = [(MANAGER, None), (HISTORY, None)]
    queries.extend((probe.Case("index_basic", code, "ts_code,name,fullname,market"), market)
                   for code, market in (("000171.SH", "SSE"), ("000171.CSI", "CSI")))
    with httpx.Client(timeout=httpx.Timeout(5.0, connect=3.0), follow_redirects=False) as http:
        for case, market in queries:
            key = sample_id(case)
            if not token or case.api not in grant_ts["apis"]:
                items[key] = {"status": "NOT_AUTHORIZED"}
                continue
            payload = {"api_name": case.api, "params": case.params(), "fields": case.fields}
            if market:
                payload["params"]["market"] = market
            response, raw = bounded(http, probe.API, start + 35, payload=dict(payload, token=token),
                                    rate=grant_ts["rate_per_minute"])
            items[key] = {**response, **payload, "request_sha256_without_credentials": digest(payload)}
            if raw is not None:
                items[key].update(detail(case, raw, old, market))
            if items[key]["status"] in STOP | {"NETWORK_ERROR", "HTTP_ERROR", "BUDGET_REACHED"}:
                break
            if case.code == "000171.CSI" and items[key]["status"] == "IDENTITY_MATCH":
                # 只在当次目录的市场与官方完整名称均精确吻合时，才问这一别名的一天行情。
                queries.append((probe.Case("index_daily", case.code, probe.QUOTES, "20261216", "20261216"), None))
    if registry(now()) != grants:
        raise ValueError("STAGE3_REGISTRATION_CHANGED")
    manager = items.get(sample_id(MANAGER), {})
    before = first["samples"][sample_id(MANAGER)]
    same = manager.get("response_sha256") == before["response_sha256"]
    return {"status": "REVIEW_ONLY", "checked_at": at.isoformat(), "finished_at": now().isoformat(),
            "grants": grants, "first_report_sha256": FIRST_HASH, "prior_rating_sha256": RATING_HASH,
            "samples": items, "network_requests": sum("started_at" in i for i in items.values()),
            "manager_response_same_version": same, "prior_range_status": "QUARANTINE_RANGE",
            "prior_outside_rows": 20, "historical_quarantine_lifted": False,
            "production_accepted": 0, "production_writes": False,
            "notes": ["旧记录的传输归属仍待核，复查相符也不能倒推历史请求成功。",
                      "同码不同市场不能互代。只有管理方全名与市场匹配才可列入后续交叉核对。",
                      "按供应商文档，日线指数通常约18时更新，部分次日下午。公募净值标注20时30分更新，"
                      "均不能替代逐日实际收取和公开时刻。"],
            "official_docs": {name: f"https://tushare.pro/document/2?doc_id={doc}" for name, doc in
                              (("fund_manager", 208), ("index_codes", 93), ("index_basic", 94),
                               ("index_daily", 95), ("fund_nav", 119))}}



MATCH = REPORT.with_name("stage3-domestic-crosscheck.json")
FOLLOW_HASH = "365f52bcb951807bbe893be3b2c9574da8ef236fdf6585b078ea88f9b06252ca"


def compare_prices(vendor, official):
    from app.services.fund_evidence_quotes import parse_index_response

    try:
        entry, = parse_index_response(vendor).values()
        reference = csindex_000171(official, PREVIOUS, TARGET)
        if entry["ts_code"] != "000171.CSI" or entry["trade_date"] != TARGET.strftime("%Y%m%d"):
            return {"status": "WRONG_IDENTITY"}
        checks = {}
        for name in ("close", "pre_close", "pct_chg"):
            a, b = Decimal(entry[name]), Decimal(reference[name])
            step = Decimal(1).scaleb(max(a.as_tuple().exponent, b.as_tuple().exponent))
            checks[name] = {"identical": a == b, "coarser_decimals": -step.as_tuple().exponent,
                            "within_half_last_digit": abs(a - b) <= step / 2}
        verdict = "MATCH" if all(item["identical"] for item in checks.values()) else (
            "ROUNDING_REVIEW" if all(item["within_half_last_digit"] for item in checks.values()) else "CONFLICT")
        return {"status": verdict, "checks": checks, "strict_index_parser": True}
    except (KeyError, TypeError, ValueError, ArithmeticError, AttributeError):
        return {"status": "FORMAT_OR_BASIS_REVIEW"}


def manager_format(raw, columns):
    try:
        data = json.loads(raw)["data"]
        if (data.get("has_more") is not False or data["fields"] != columns.split(",")
                or not 0 < len(data["items"]) <= 60):
            return {"status": "UNVERIFIED"}
        types = Counter()
        for item in data["items"]:
            row = dict(zip(data["fields"], item, strict=True))
            if row["ts_code"] != MANAGER.code:
                return {"status": "WRONG_CODE"}
            end = row["end_date"]
            if end is None:
                types["null"] += 1
            elif not isinstance(end, str):
                types["other_type"] += 1
            elif end.strip().lower() in ("", "null", "none", "nan", "--", "-", "n/a", "00000000"):
                types["text_placeholder"] += 1
            elif end.strip() in ("在任", "至今", "现任"):
                types["status_text"] += 1
            else:
                try:
                    probe._date(end)
                    types["date"] += 1
                except ValueError:
                    types["invalid_day" if end.isdigit() and len(end) == 8 else "other_text"] += 1
        return {"status": "MANUAL_REVIEW", "rows": len(data["items"]), "end_date_types": dict(types),
                "note": "不把非日期当作仍在任或已经离任。核管理人公告和任职变动后再用。"}
    except (ValueError, TypeError, AttributeError, KeyError):
        return {"status": "FORMAT_CHANGED"}


def cross_check():
    from app.services.fund_evidence_quotes import FIELDS

    at = now()
    evidence = FOLLOW.read_bytes()
    if at.date() != DAY or sha256(evidence).hexdigest() != FOLLOW_HASH:
        raise ValueError("STAGE3_ALIAS_SAMPLE_CHANGED")
    prior = json.loads(evidence)
    grants = registry(at)
    authority = grants[TS]
    config = get_settings()
    if (prior["grants"] != grants or prior["samples"]["index_basic/000171.CSI"]["status"] != "IDENTITY_MATCH"
            or config.tushare_api_url.rstrip("/") != probe.API or probe.API != "https://api.tushare.pro"
            or not {"index_daily", "fund_manager"} <= set(authority["apis"])):
        raise ValueError("STAGE3_NO_CROSSCHECK_PERMISSION")
    token = config.tushare_token.get_secret_value()
    if not token:
        raise ValueError("STAGE3_MISSING_CONFIGURATION")
    queries = [
        dict(api_name="index_daily", params=dict(ts_code="000171.CSI", trade_date="20261216"),
             fields=",".join(FIELDS)),
        dict(api_name="fund_manager", params=MANAGER.params(), fields="ts_code,ann_date,begin_date,end_date"),
    ]
    samples, details = {}, {}
    deadline = time.monotonic() + 22
    with httpx.Client(timeout=httpx.Timeout(5.0, connect=3.0), follow_redirects=False) as http:
        for query in queries:
            response, raw = bounded(http, probe.API, deadline, payload=dict(query, token=token),
                                    rate=authority["rate_per_minute"])
            key = query["api_name"]
            item = {**response, **query, "request_sha256_without_credentials": digest(query)}
            samples[key] = item
            if raw is None:
                break
            try:
                obj = json.loads(raw)
                if obj.get("code") != 0:
                    item["status"] = probe._provider_status(obj)
                    break
                if not obj.get("data", {}).get("items"):
                    item["status"] = "EMPTY"
                    continue
            except (ValueError, AttributeError):
                item["status"] = "FORMAT_CHANGED"
                break
            if key == "fund_manager":
                item.update(manager_format(raw, query["fields"]))
                continue
            item["status"] = "RECEIVED"
            request = {"indexCode": "000171", "startDate": "20261215", "endDate": "20261216"}
            info, public = bounded(http, PAGES["000171.SH"], deadline, params=request)
            samples["csindex"] = {**info, "url": PAGES["000171.SH"], "params": request}
            if public is not None:
                samples["csindex"]["status"] = "RECEIVED"
                details = compare_prices(raw, public)
    if grants != registry(now()):
        raise ValueError("STAGE3_REGISTRATION_CHANGED")
    return {"status": "REVIEW_ONLY", "checked_at": at.isoformat(), "finished_at": now().isoformat(),
            "followup_sha256": FOLLOW_HASH, "grant_version": authority["version"], "samples": samples,
            "index_000171": details or {"status": "NOT_VERIFIED"}, "production_accepted": 0,
            "network_requests": sum("started_at" in row for row in samples.values()),
            "production_writes": False, "new_authorization": False, "timely_receipt_proven": False,
            "note": "同指数发布和转发不构成独立双源。只在授权用途内核字段与映射，正式接入需另核当版及时间。"}


MATCH_HASH = "afebbf3608152fac9e394ce811618f5c3e925cacad3727d1a41cfcd701c687d8"
NORMAL_TIMES = {**WINDOW, "fund_nav": "供应商标注20时30分更新，不保证每只均有当日净值",
                "index_daily": "供应商说明通常约18时，部分指数次日下午，不作最迟时刻"}


def _saved(path, signature):
    if path.resolve() != path.absolute() or not 0 < path.stat().st_size <= 32768:
        raise ValueError("STAGE3_RECEIPT_PATH_OR_SIZE")
    raw = path.read_bytes()
    if sha256(raw).hexdigest() != signature:
        raise ValueError("STAGE3_RECEIPT_CHANGED")
    evidence = json.loads(raw)
    first, last = (datetime.fromisoformat(evidence[k]) for k in ("checked_at", "finished_at"))
    if (first.tzinfo is None or last.tzinfo is None or first.date() != DAY or last.date() != DAY
            or first > last or evidence["production_writes"] is not False or evidence["production_accepted"] != 0):
        raise ValueError("STAGE3_RECEIPT_SCOPE")
    for item in evidence["samples"].values():
        if "started_at" not in item:
            continue
        start = datetime.fromisoformat(item["started_at"])
        end = datetime.fromisoformat(item.get("received_at") or item["finished_at"])
        if not first <= start <= end <= last:
            raise ValueError("STAGE3_RECEIPT_CLOCK")
    return evidence


def review():
    """离线核三个动态查询回执。保留初次判断，另报新取得的目录身份和正常更新规则。"""
    original = _saved(REPORT, FIRST_HASH)
    follow = _saved(FOLLOW, FOLLOW_HASH)
    cross = _saved(MATCH, MATCH_HASH)
    if (follow["first_report_sha256"] != FIRST_HASH or cross["followup_sha256"] != FOLLOW_HASH
            or original["grants"] != follow["grants"] or original["grants"][TS]["version"] != cross["grant_version"]
            or not original["finished_at"] <= follow["checked_at"] <= follow["finished_at"] <= cross["checked_at"]
            or set(original["apis"]) != set(APIS) or follow["historical_quarantine_lifted"] is not False):
        raise ValueError("STAGE3_RECEIPT_LINK")
    return dict(status="REPLAYED_RECEIPTS_ONLY", replay_requests=0,
                observed_requests=sum(item["network_requests"] for item in (original, follow, cross)),
                registered=len(original["apis"]), with_sample=original["apis_with_sample"],
                index_identity=follow["samples"]["index_basic/000171.CSI"]["status"],
                index_comparison=cross["index_000171"]["status"],
                manager_end_types=cross["samples"]["fund_manager"]["end_date_types"],
                old_range=follow["prior_range_status"],
                new_range=follow["samples"][sample_id(HISTORY)]["status"],
                normal_windows={k: NORMAL_TIMES[k] for k in ("fund_nav", "index_daily")},
                timely_receipt_proven=False, production_accepted=0)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--probe", action="store_true", help="限定日期手工核定登记接口和公开动态数据，一次，不重试。")
    mode.add_argument("--follow-up", action="store_true", help="仅核经理、历史请求区间及指数代码。")
    mode.add_argument("--cross-check", action="store_true", help="仅核已证别名的同日价格及任职字段形态。")
    mode.add_argument("--review", action="store_true", help="仅校验三个既有回执，不联网、不查业务库。")
    args = parser.parse_args()
    if args.review:
        print(canonical(review()))
        return
    if ((args.probe and REPORT.exists()) or (args.follow_up and FOLLOW.exists())
            or (args.cross_check and MATCH.exists())):
        parser.error("当次样本已存在，禁止重复收取。")
    since = now().replace(hour=0, minute=0, second=0, microsecond=0).isoformat()
    storage_check(since)
    if args.cross_check:
        result = cross_check()
        storage_check(since)
        probe.save_report(result, MATCH)
        print(canonical(result["index_000171"]))
        return
    if args.follow_up:
        result = follow_up()
        storage_check(since)
        probe.save_report(result, FOLLOW)
        print(canonical({k: r["status"] for k, r in result["samples"].items()}))
        return
    report = run(args.probe)
    storage_check(since)
    if args.probe:
        probe.save_report(report, REPORT)
    print(canonical({"status": report["status"], "apis": report["apis_with_sample"],
                     "requests": report["network_requests"], "samples": dict(Counter(
                         row["status"] for row in report["samples"].values()))}))


if __name__ == "__main__":
    main()
