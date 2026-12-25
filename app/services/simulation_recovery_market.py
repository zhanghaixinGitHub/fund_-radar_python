"""模拟账户的逐份额行情恢复。账户范围由调用方绑定，不开启任何研究批次。"""

import re
from datetime import date, datetime, time, timedelta

from sqlalchemy import select, text
from sqlalchemy.orm import Session

from app.models.fund import FundProfile, FundShareClass, SimulationMarketRefresh, SourceRegistry
from app.services import fund_f03_nav as nav
from app.services.direction_1d_protocol import ZONE, calendar
from app.services.fund_exposure_common import PROJECT, now
from app.services.fund_f03_nav_source import PAID_DISABLED, Pages, Transport

RECEIPTS = PROJECT / ".local-runs" / "simulation-recovery" / "market-receipts"
DAY = timedelta(days=1)


def _overseas(session, code):
    # 目录中的标准类型可能只写“股票型”。同时核对本份额名称和供应商原始类型。
    share = session.execute(select(FundShareClass.fund_name, FundShareClass.fund_type).where(
        FundShareClass.fund_code == code, FundShareClass.source_code == nav.TS
    )).one()
    profile = session.scalar(select(FundProfile.source_fund_type).join(SourceRegistry).where(
        FundProfile.fund_code == code, SourceRegistry.source_code == nav.TS
    ))
    return code == "017437" or any("QDII" in (v or "").upper() for v in (*share, profile))


def _window(session, code, at, required_dates):
    overseas = _overseas(session, code)
    through = at.date() - DAY if overseas or at.time() < time(15) else at.date()
    required = {date.fromisoformat(str(d)) for d in required_dates}
    # 今天尚未收盘或未来才到期的订单不进入本轮缺口。
    due = {d for d in required if d <= through}
    start = min((through - 13 * DAY, *due))
    before = nav._snapshot(session, code, start, through)
    if before.last is not None and before.last < start:
        start = before.last
        before = nav._snapshot(session, code, start, through)
    # 离线很久时从原进度分段推进。不能直接跳到最近两周而丢掉早期订单。
    end = min(through, before.last + (14 if overseas else 90) * DAY) if before.last else through
    due = {d for d in due if d <= end}
    sessions = ()
    if not overseas:
        sessions, _ = calendar()
        if not sessions or not sessions[0].year <= start.year <= end.year <= sessions[-1].year:
            raise ValueError("CALENDAR_UNAVAILABLE")
        if not due.issubset(sessions):
            raise ValueError("PENDING_DATE_OUTSIDE_VERIFIED_SESSIONS")
        # 老订单只补指定日期，不因此把查询扩大到几年的所有交易日。
        recent = min(through - 13 * DAY, before.last + DAY) if before.last else through - 13 * DAY
        due.update(d for d in sessions if recent <= d <= end)
    days = tuple(sorted(due))
    ranges = nav._ranges(before, days, sessions, end, overseas=overseas)
    return before, start, through, end, days, ranges, overseas


def _statuses(item, written, more):
    attempts = item["nav_attempts"]
    missing = item["nav_missing"]
    denied = any(a["status"] not in {"AVAILABLE", "EMPTY", PAID_DISABLED} for a in attempts)
    if item["nav_conflicts"]:
        status = "FAILED"
    elif attempts and not written and all(a["status"] == PAID_DISABLED for a in attempts):
        status = PAID_DISABLED
    elif missing or not item["nav_dates"] or (attempts and not written):
        status = "PARTIAL" if written else ("FAILED" if denied else "WAITING")
    elif more:
        status = "PARTIAL"
    else:
        status = "SUCCEEDED"
    dividend = item["dividend"]["status"]
    if status == "SUCCEEDED" and dividend == "VERIFIED":
        overall = "SUCCEEDED"
    elif status in {"SUCCEEDED", "PARTIAL"} or written or dividend == "VERIFIED":
        overall = "PARTIAL"
    elif status == "WAITING" and dividend in {"EMPTY_UNRESOLVED", "DIVIDEND_PUBLICATION_UNVERIFIED", PAID_DISABLED}:
        overall = "WAITING"
    elif status == dividend == PAID_DISABLED:
        overall = PAID_DISABLED
    else:
        overall = "FAILED"
    return overall, status, dividend


def _refresh(engine, code, at, budget, required_dates, transport):
    with Session(engine) as session:
        before, start, through, end, days, ranges, overseas = _window(session, code, at, required_dates)
    selected, _ = nav._usable(before)
    requests = 0

    def download(grant, api, params):
        nonlocal requests
        requests += 1
        return transport(grant, api, params)

    pages = Pages(RECEIPTS, at, before.grants, download, budget)
    item, staged, dividends = nav._collect(before, pages, ranges, days, code, observed_on=at.date())
    # 始终核实已存分红事件的完整性，但只发送实际新增行给仓储层。
    existing = {r.source_event_key for r in before.dividends}
    dividends = tuple(r for r in dividends if r.source_event_key not in existing)
    dates = sorted({str(r.nav_date) for records in staged.values() for r in records})
    overall, nav_status, dividend_status = _statuses(item, dates, end < through)
    reasons = set((item["message"] or "").split(",")) - {""}
    if end < through:
        reasons.add("INCREMENTAL_WINDOW_REMAINING")
    if nav_status == "FAILED":
        reasons.update(a["status"] for a in item["nav_attempts"] if a["status"] not in {"AVAILABLE", "EMPTY"})
    # 原业务表只允许成功或失败。未齐时保留原因，分红空表不能提高旧水位。
    item["message"] = ",".join(sorted(reasons))[:256] or None
    item["status"] = "SUCCEEDED" if overall == "SUCCEEDED" else "FAILED"
    budget()
    skipped = nav.paid_only_skipped(item)
    nav._commit(engine, before, start, through, item, staged, dividends, at)
    # 事务中已核对内容摘要。提交后再从新会话读取日期与分红水位，避免把候选误报为写入。
    with Session(engine) as session:
        after = nav._snapshot(session, code, start, through)
        stored = session.get(SimulationMarketRefresh, code)
        verified = stored.dividends_verified_at if stored else None
        read_back, conflicts = nav._usable(after)
        if (not set(dates).issubset(map(str, read_back))
                or set(map(str, conflicts)) - set(item["nav_conflicts"])
                or (not skipped and (not stored or stored.status != item["status"]))
                or (item["dividends_verified_at"] and
                    (not verified or verified < datetime.fromisoformat(item["dividends_verified_at"])))):
            raise RuntimeError("MARKET_RECOVERY_READBACK_FAILED")
    return {
        "fund_code": code, "status": overall, "nav_status": nav_status, "dividend_status": dividend_status,
        "message": item["message"], "previous_nav_date": str(before.last) if before.last else None,
        "latest_nav_date": str(max(read_back)) if read_back else None,
        "candidate_dates": sorted(set(map(str, set(days) - set(selected))) | set(dates)),
        "requested_ranges": [[str(a), str(b)] for a, b in ranges],
        "written_dates": dates, "read_back_dates": sorted(map(str, read_back)),
        "nav_missing": item["nav_missing"], "nav_conflicts": item["nav_conflicts"],
        "nav_attempts": item["nav_attempts"], "calendar_basis": (
            "WATERMARK_AND_EXPLICIT_DATES" if overseas else "VERIFIED_CN_SESSIONS"
        ),
        "query_through": str(end), "more_pending": end < through,
        "dividends_verified_at": verified.isoformat() if verified else None,
        "dividend_checked_at": item["dividends_verified_at"], "new_dividend_events": len(dividends),
        "network_requests": requests, "receipts": [r["request_sha256"] for r in pages.receipts],
        **({"distribution_review": item["distribution_review"]} if "distribution_review" in item else {}),
        "read_back_at": now().isoformat(), "forecast_use": "REQUIRES_INDEPENDENT_CUTOFF_PROOF",
    }


def sync_one(code, at, *, budget, required_dates=()):
    """按调用方已验证的本人账户范围同步一个代码。预算、存储及读回异常由调用方中止本轮。"""
    budget()
    if not isinstance(code, str) or not re.fullmatch(r"[0-9]{6}", code):
        raise ValueError("INVALID_FUND_CODE")
    current = now()
    if (not isinstance(at, datetime) or at.utcoffset() is None or at > current
            or at.astimezone(ZONE).date() != current.date()):
        raise ValueError("CURRENT_MARKET_TIME_REQUIRED")
    at = at.astimezone(ZONE)
    nav.validate_registered_codes((code,))
    engine = nav.get_engine()
    with engine.connect() as connection:
        params = {"code": int(code)}
        if not connection.scalar(text("SELECT pg_try_advisory_lock(721104, :code)"), params):
            return {"fund_code": code, "status": "BUSY", "nav_status": "BUSY", "dividend_status": "BUSY",
                    "network_requests": 0, "message": "MARKET_REFRESH_IN_PROGRESS", "nav_missing": [],
                    "written_dates": [], "read_back_dates": [], "candidate_dates": [],
                    "previous_nav_date": None, "latest_nav_date": None, "dividends_verified_at": None}
        try:
            budget()
            transport = Transport(budget, verify_grant=lambda grant, api: nav._current_grant(engine, grant, api))
            try:
                return _refresh(engine, code, at, budget, required_dates, transport)
            finally:
                transport.close()
        finally:
            connection.execute(text("SELECT pg_advisory_unlock(721104, :code)"), params)
