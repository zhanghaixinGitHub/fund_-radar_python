"""模拟账本的区间核对。只为价格和分红证据均可复核的期间出具凭证，不修改全局分红时间。"""

import re
from collections import defaultdict
from datetime import date, datetime, timedelta

from sqlalchemy import select, text
from sqlalchemy.orm import Session

from app.models.fund import FundDividend, SourceRegistry
from app.repositories.fund_sync import TUSHARE_SOURCE_CODE as TS
from app.services.direction_1d_protocol import calendar, digest
from app.services.fund_exposure_common import now
from app.services.fund_f03_nav_source import SourceIssue, Transport
from app.services.simulation_recovery import ROOT, _read, _save
from app.services.simulation_recovery_ledger import _owner, core_engine

BASIS = "TS_EX_DATE_RECONCILIATION_V1"
HOME = ROOT / "dividend-coverage"
DAY = timedelta(days=1)
ALLOWED = {"DIVIDEND_EMPTY_UNRESOLVED", "NAV_GAP_UNKNOWN", "NAV_PUBLICATION_UNVERIFIED"}


def _scope(ledger):
    """期初余额已含以前收益。没有期初的份额，从本人首笔有效订单开始。"""
    owner = _owner()
    if digest(owner) != ledger["owner_hash"]:
        raise ValueError("BINDING_CHANGED")
    engine = core_engine()
    try:
        with engine.connect() as conn:
            rows = conn.execute(text("""
                WITH starts AS (
                    SELECT fund_code,opening_balance->'startDate' AS opening FROM sim_position
                    WHERE user_id=:owner AND opening_balance IS NOT NULL
                ), trades AS (
                    SELECT fund_code,min(trade_date) AS first FROM sim_order
                    WHERE user_id=:owner AND status<>'CANCELLED' GROUP BY fund_code
                )
                SELECT fund_code,opening,first FROM starts FULL JOIN trades USING(fund_code)
                WHERE fund_code=ANY(:codes)
            """), dict(owner=owner, codes=ledger["codes"])).all()
            result = {}
            for code, opening, first in rows:
                if opening:
                    start = date(*opening) if isinstance(opening, list) else date.fromisoformat(opening)
                    if first and start > first:
                        continue
                    result[code] = start
                elif first:
                    result[code] = first
            return result
    finally:
        engine.dispose()


def _calendar_days(start, end):
    if start > end or (end - start).days > 3659:
        raise SourceIssue("ACCOUNT_WINDOW_INVALID")
    return [start + n * DAY for n in range((end - start).days + 1)]


def _nav_hash(rows):
    return digest([(r.fund_code, r.nav_date, r.ann_date, r.unit_nav, r.accumulated_nav, r.adjusted_nav,
                    r.accumulated_dividend, r.content_hash) for r in rows])


def _permitted(message):
    reasons = set((message or "").split(","))
    return "DIVIDEND_EMPTY_UNRESOLVED" in reasons and reasons <= ALLOWED


def _file(code):
    if not re.fullmatch(r"[0-9]{6}", code):
        raise ValueError("INVALID_FUND_CODE")
    return HOME / (code + ".json")


def _load(code):
    """当前指针与只增不改的证明分开。失效、损坏或没有证明都不能放行。"""
    try:
        key = _read(_file(code)).get("sha256", "")
        if not re.fullmatch("[0-9a-f]{64}", key):
            return None
        body = _read(HOME / "proofs" / (key + ".json"))
        if body["code"] != code or body["basis"] != BASIS or digest(body) != key:
            return None
        if not datetime.fromisoformat(body["observed_at"]) <= now() < datetime.fromisoformat(body["expires_at"]):
            return None
        return key, body
    except (KeyError, ValueError, OSError, AttributeError, TypeError):
        return None


def _publish(body):
    code = body["code"]
    key = digest(body)
    proofs = HOME / "proofs"
    proofs.mkdir(parents=True, exist_ok=True)
    path = proofs / (key + ".json")
    if not path.exists():
        _save(path, body)
    if _read(path) != body:
        raise OSError("DIVIDEND_PROOF_READBACK_FAILED")
    _save(_file(code), dict(sha256=key))
    if _load(code) != (key, body):
        raise OSError("DIVIDEND_POINTER_READBACK_FAILED")
    return key


def _grant(session):
    from app.services.fund_f03_nav import _grant as authorized

    grant = authorized(session.scalar(select(SourceRegistry).where(SourceRegistry.source_code == TS)))
    if not grant or not {"fund_nav", "fund_div"} <= grant.apis or grant.verified > now():
        return None
    return grant


def add_revisions(connection, items, rows):
    """签发、过期或撤销授权均唤醒原结算。研究标签及其版本保持原样。"""
    keys = {}
    for q in items:
        if q.kind == "SIMULATION":
            active = _load(q.fund_code)
            if active:
                keys[q.key] = active
    if not keys:
        return
    with Session(connection) as session:
        grant = _grant(session)
        if grant:
            for row in rows:
                pair = keys.get(row["key"])
                if pair and pair[1]["grant"] == grant.fingerprint:
                    row["interval_proof"] = pair[0]


def for_market(session, code, navs, dividends, state):
    """为模拟接口复核本次读取的完整价格版本。新价格或后来出现事件时旧凭证立即失效。"""
    if not navs or dividends or not state or state["status"] != "FAILED" or not _permitted(state["message"]):
        return None
    pair = _load(code)
    if not pair:
        return None
    key, body = pair
    grant = _grant(session)
    if not grant or grant.fingerprint != body["grant"]:
        return None
    start = date.fromisoformat(body["start"])
    rows = [r for r, src in navs if src == TS and r.nav_date >= start]
    if not rows or str(rows[-1].nav_date) != body["end"] or _nav_hash(rows) != body["nav_hash"]:
        return None
    if any(src != TS for _, src in navs):
        return None
    return dict(fund_code=code, start_date=start, end_date=rows[-1].nav_date,
                observed_at=datetime.fromisoformat(body["observed_at"]), evidence_sha256=key, basis=BASIS)


def _control(session, codes, at):
    # 用账本范围内已入库的真实实施事件检验按日查询。匿名空表或错页不能充当正对照。
    row = session.execute(
        select(FundDividend.fund_code, FundDividend.ex_date).join(SourceRegistry)
        .where(SourceRegistry.source_code == TS, FundDividend.fund_code.in_(codes),
               FundDividend.process_status == "实施", FundDividend.ex_date <= at.date(),
               FundDividend.cash_dividend > 0)
        .order_by(FundDividend.ex_date.desc(), FundDividend.fund_code).limit(1)
    ).first()
    if not row:
        raise SourceIssue("POSITIVE_CONTROL_MISSING")
    return row[0], row[1]


def _compare(code, start, end, rows, required, days, control, sessions):
    actual = {r.nav_date for r in rows}
    expected = {d for d in sessions if start <= d <= end}
    if not sessions or start.year < sessions[0].year or end.year > sessions[-1].year:
        raise SourceIssue("CALENDAR_UNAVAILABLE")
    if (not actual or len(rows) != len(actual) or max(actual) != end
            or not expected <= actual or not {d for d in required if d <= end} <= actual):
        raise SourceIssue("INTERVAL_NAV_GAP")
    control_code, control_date = control
    if control_code + ".OF" not in days[control_date]["symbols"]:
        raise SourceIssue("POSITIVE_CONTROL_FAILED")
    results = []
    for day in _calendar_days(start, end):
        evidence = days[day]
        if evidence["date"] != str(day) or evidence["status"] not in {"OK", "EMPTY"}:
            raise SourceIssue("DIVIDEND_DAY_MISMATCH")
        if any(s.split(".")[0] == code for s in evidence["symbols"]):
            raise SourceIssue("DIVIDEND_EVENT_FOUND")
        if (day in actual or day in expected) and (not evidence["symbols"] or evidence["status"] != "OK"):
            raise SourceIssue("VALUATION_DAY_EMPTY")
        results.append([str(day), evidence["proof_sha256"], evidence["count"]])
    return results


def _rows(snapshot, code):
    if snapshot.symbol != code + ".OF" or snapshot.dividends or any(s != TS for _, s in snapshot.navs):
        raise SourceIssue("SHARE_OR_EVENT_MISMATCH")
    return sorted((r for r, _ in snapshot.navs), key=lambda r: r.nav_date)


def _certify(engine, code, start, end, required, at, grant, control, day_for, transport, budget):
    from app.services import fund_f03_nav as nav
    from app.services.simulation_dividend_inputs import verify_inputs

    dates = _calendar_days(start, end)
    sessions, calendar_hash = calendar()
    with Session(engine) as session:
        before = nav._snapshot(session, code, start, end)
        stored = _rows(before, code)
    days = {day: day_for(day) for day in dict.fromkeys([control[1], *dates])}
    evidence = _compare(code, start, end, stored, required, days, control, sessions)
    inputs = verify_inputs(code, start, end, at, grant=grant, transport=transport, budget=budget, stored=stored)
    budget()
    with Session(engine) as session:
        after = nav._snapshot(session, code, start, end)
        if nav._identity(before) != nav._identity(after) or _grant(session) != grant:
            raise SourceIssue("BASELINE_CHANGED")
    observed = now()
    days_at = [datetime.fromisoformat(entry["received_at"]) for entry in days.values()]
    expiry = min(observed + timedelta(days=2), min(days_at) + timedelta(days=grant.retention))
    if min(days_at) < grant.verified or max(days_at) > observed or expiry <= observed:
        raise SourceIssue("INTERVAL_RECEIPT_TIME_INVALID")
    return dict(basis=BASIS, code=code, start=str(start), end=str(end), observed_at=observed.isoformat(),
                grant=grant.fingerprint, expires_at=expiry.isoformat(), calendar=calendar_hash,
                nav_hash=_nav_hash(stored), inputs=inputs, days=evidence,
                control=[control[0], str(control[1]), days[control[1]]["proof_sha256"]])


def reconcile(state, ledger, *, budget):
    """独立同步之后复查，按基金隔离。已完成的同日同区间不重复读取供应端。"""
    from app.services import fund_f03_nav as nav
    from app.services.simulation_dividend_days import day_evidence

    at = now()
    book = state["funds"]
    candidates = {}
    pending = defaultdict(set)
    for order in ledger["pending_orders"]:
        pending[order["fund_code"]].add(date.fromisoformat(order["trade_date"]))
    for code in ledger["codes"]:
        row = book.get(code, {})
        result = row.get("result", {})
        if not _permitted(result.get("message")) or result.get("dividend_status") != "EMPTY_UNRESOLVED":
            row.pop("interval", None)
            continue
        if not result.get("latest_nav_date"):
            continue
        end = date.fromisoformat(result["latest_nav_date"])
        old = row.get("interval", {})
        if old.get("end") == str(end) and old.get("day") == str(at.date()):
            if old.get("status") == "VERIFIED" and _load(code):
                continue
            if old.get("status") == "UNRESOLVED" and old.get("attempt") == row["at"]:
                continue
        candidates[code] = end
    report = dict(checked=[], network_requests=0)
    if not candidates:
        return report
    budget()
    scope = _scope(ledger)
    engine = nav.get_engine()
    with Session(engine) as session:
        grant = _grant(session)
        try:
            control = _control(session, ledger["codes"], at)
        except SourceIssue:
            control = None
    days = {}
    transport = Transport(budget, verify_grant=lambda g, api: nav._current_grant(engine, g, api))

    def day_for(day):
        if day not in days:
            days[day] = day_evidence(day, at, grant=grant, transport=transport, budget=budget)
            report["network_requests"] += days[day]["network_requests"]
        return days[day]

    try:
        for code, end in candidates.items():
            budget()
            item = book[code]
            outcome = dict(day=str(at.date()), end=str(end), attempt=item["at"])
            try:
                if not control or not grant or code not in scope:
                    raise SourceIssue("CONTROL_SCOPE_OR_GRANT_UNAVAILABLE")
                with engine.connect() as conn:
                    params = {"code": int(code)}
                    if not conn.scalar(text("SELECT pg_try_advisory_lock(721104, :code)"), params):
                        continue
                    try:
                        body = _certify(engine, code, scope[code], end, pending[code], at,
                                        grant, control, day_for, transport, budget)
                        budget()
                        report["network_requests"] += body["inputs"]["network_requests"]
                        outcome.update(status="VERIFIED", start=body["start"], evidence_sha256=_publish(body))
                    finally:
                        conn.execute(text("SELECT pg_advisory_unlock(721104, :code)"), params)
            except SourceIssue as error:
                outcome.update(status="UNRESOLVED", reason=str(error))
                if _file(code).exists():
                    _save(_file(code), {"status": "REVIEW"})
            report["checked"].append(code)
            item["interval"] = outcome
    finally:
        transport.close()
    return report
