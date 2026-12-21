"""授权的基金经理和同行分红按份额、月份、接口和许可版本读回原始分页。"""

import re
from collections import Counter
from datetime import date, datetime

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db.session import get_engine
from app.models.fund import FundShareClass, SourceRegistry
from app.repositories.fund_sync import TUSHARE_SOURCE_CODE as TS
from app.services.direction_1d_protocol import digest
from app.services.fund_exposure_common import read, save
from app.services.fund_f03_nav import _current_grant, _grant
from app.services.fund_f03_nav_source import FIELDS, Pages, SourceIssue, Transport, _ts_rows, fetch_dividends
from app.services.material_content import location_exists


def tenure(rows, symbol, end):
    """离任日为空或文本时，不解释为仍在任。有效任期仍需核对同份额原公告。"""
    issues, periods = Counter(), {}
    for row in rows:
        if row.get("ts_code") != symbol:
            raise SourceIssue("WRONG_SHARE")
        if not isinstance(row.get("name"), str) or not row["name"].strip():
            raise SourceIssue("MANAGER_NAME_MISSING")
        parsed = {}
        for key in ("ann_date", "begin_date", "end_date"):
            raw = row.get(key)
            if raw is None or raw == "":
                issues[key + "_missing"] += 1
                continue
            try:
                if not isinstance(raw, str) or not re.fullmatch("[0-9]{8}", raw):
                    raise ValueError
                parsed[key] = date.fromisoformat(raw)
            except ValueError:
                issues[key + "_invalid"] += 1
        if len(parsed) < 3:
            continue
        start, stop = parsed["begin_date"], parsed["end_date"]
        if start > stop:
            issues["date_order"] += 1
        elif parsed["ann_date"] > end or start > end or stop > end:
            issues["outside_month"] += 1
        else:
            key = (row["name"].strip(), start)
            if key in periods:
                issues["duplicate" if periods[key] == stop else "conflict"] += 1
            periods[key] = stop
    status = "EMPTY_UNRESOLVED" if not rows else "TENURE_REVIEW" if issues else "ANNOUNCEMENT_REQUIRED"
    return dict(status=status, rows=len(rows), issues=dict(issues), announcement_required=True)


def _read_pages(pages, api, symbol, plan, field):
    if api == "fund_manager":
        rows = _ts_rows(pages, api, dict(ts_code=symbol))
        return tenure(rows, symbol, date.fromisoformat(plan["as_of"]))
    if api != "fund_div":
        raise ValueError("RATING_API_NOT_SUPPORTED")
    # 供应商按份额给出公告全表。按除息日对照所需区间，不能拿公告日期范围冒充除息日范围。
    events, count = fetch_dividends(pages, symbol)
    dates = set(plan["missing_dates"][field])
    relevant = [e for e in events if str(e.ex_date) in dates and e.process_status == "实施"]
    return dict(status="INTERVAL_AND_NOTICE_REQUIRED" if count else "EMPTY_UNRESOLVED",
                rows=count, events_in_gap=len(relevant), requested_dates=digest(sorted(dates)),
                missing_implementation_date=sum(e.implementation_ann_date is None for e in relevant),
                zero_inferred=False)


def _registration(engine, code):
    with Session(engine) as session:
        symbol = session.scalar(select(FundShareClass.source_fund_code).where(
            FundShareClass.fund_code == code, FundShareClass.source_code == TS))
        grant = _grant(session.scalar(select(SourceRegistry).where(SourceRegistry.source_code == TS)))
    if symbol != code + ".OF":
        raise SourceIssue("SHARE_MAPPING_REQUIRED")
    return symbol, grant


def _never_fetch(*args):
    raise RuntimeError("RATING_CACHED_PAGE_MISSING")


def _one(engine, root, cutoff, plan, task, budget, clock, transport):
    field, api, code = task
    symbol, grant = _registration(engine, code)
    if not grant or api not in grant.apis or grant.verified > cutoff:
        raise SourceIssue("NO_PERMISSION")
    identity = digest([api, symbol, FIELDS[api], grant.fingerprint, plan["as_of"]])
    pointer = root / "monthly" / (identity + ".json")
    previous = read(pointer) if location_exists(pointer) else None
    first = datetime.fromisoformat(previous["cutoff"]) if previous else cutoff
    if first > cutoff or (previous and previous["identity"] != identity):
        raise SourceIssue("LATE_OR_WRONG_RECEIPT")
    pages = Pages(root, first, {TS: grant}, _never_fetch if previous else transport, budget)
    result = _read_pages(pages, api, symbol, plan, field)
    budget()
    if not _current_grant(engine, grant, api):
        raise SourceIssue("GRANT_CHANGED")
    times = [datetime.fromisoformat(p["received_at"]) for p in pages.receipts]
    if not times or max(times) > clock():
        raise ValueError("RATING_RECEIPT_TIME")
    # 索引只含原始分页回执的摘要。此前的空回包和文本占位只等公告或下月复核，不每日重拉。
    keys = [[p["request_sha256"], p["receipt_sha256"]] for p in pages.receipts]
    packet = dict(identity=identity, cutoff=first.isoformat(), pages=keys)
    if not previous:
        try:
            save(pointer, packet)
        except FileExistsError:
            pass
    if read(pointer) != packet:
        raise ValueError("RATING_RECEIPT_MISMATCH")
    return dict(result, receipt=identity, received_at=max(times).isoformat(),
                by_cutoff=max(times) <= cutoff, reused=all(p["reused"] for p in pages.receipts), accepted=False)


def collect(root, cutoff, plan, tasks, budget, clock):
    engine = get_engine()
    results = {}
    transport = Transport(budget, verify_grant=lambda grant, api: _current_grant(engine, grant, api))
    try:
        stopped = None
        for task in tasks:
            budget()
            try:
                if stopped:
                    raise SourceIssue(stopped)
                results[task[0]] = _one(engine, root, cutoff, plan, task, budget, clock, transport)
            except SourceIssue as exc:
                results[task[0]] = dict(status=str(exc), accepted=False)
                if str(exc) in {"RATE_LIMITED", "DENIED", "GRANT_CHANGED", "TRANSPORT_FAILED"}:
                    stopped = "SOURCE_PAUSED"
        return results
    finally:
        transport.close()
