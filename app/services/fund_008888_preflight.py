"""随原登录、收盘巡检核查下一次 008888 研究。只读本地证据，不预签正式查变。"""

import re
from dataclasses import replace
from datetime import date, datetime, time, timedelta

from app.core.service_version import verify_running_services
from app.integrations import tushare_access
from app.models.fund import SimulationMarketRefresh
from app.services import fund_close_recovery as close
from app.services import fund_f03_nav as nav
from app.services.direction_1d_protocol import ZONE, calendar, digest
from app.services.fund_008888_schedule import CODE, research_day
from app.services.fund_exposure_common import now
from app.services.fund_ready_account import _session
from app.services.fund_ready_account_rating import _coverage
from app.services.prediction_daily_guidance import scheduled_information_time
from app.services.simulation_recovery import SLOTS, Busy, _lock, check_storage

INVALID = (*close.REVIEW_ERRORS, AttributeError, ArithmeticError)


def _cutoff(at):
    day = at.astimezone(ZONE).date()
    if at >= datetime.combine(day, scheduled_information_time(day, CODE), ZONE):
        day += timedelta(days=1)
    return datetime.combine(day, scheduled_information_time(day, CODE), ZONE)


def _eid_access(grants, at):
    from app.services import fund_008888_eid as eid

    entry = grants.get(eid.SOURCE)
    allowed = bool(entry and entry.verified <= at and eid.access(entry, at))
    access = {api: allowed and api in entry.apis for api in ("fund_nav", "fund_div")}
    return dict(source=eid.SOURCE, **access)


def _market(day, at, cutoff):
    """开只读事务。先剔除检查时刻以后才可能看见的记录，再按正式截止日核净值。"""
    days = [d for d in calendar()[0] if d <= day][-6:]
    if len(days) != 6 or days[-1] != day:
        raise ValueError("PREFLIGHT_NAV_DATES")
    with _session() as session:
        snapshot = nav._snapshot(session, CODE, days[0], day)
        if snapshot.symbol != CODE + ".OF":
            raise ValueError("PREFLIGHT_SHARE")
        snapshot = replace(snapshot,
                           grants={k: g for k, g in snapshot.grants.items() if g.verified <= at},
                           navs=[(row, src) for row, src in snapshot.navs
                                 if max(row.created_at, row.updated_at, row.source_published_at or row.created_at) <= at
                                 and (not row.ann_date or row.ann_date <= at.date())])
        mark = session.get(SimulationMarketRefresh, CODE)
        dates, available = _coverage(snapshot, mark, cutoff, day, days)
        grant = snapshot.grants.get(nav.TS)
        apis = {api: bool(grant and api in grant.apis and tushare_access.is_free(api))
                for api in ("daily", "fund_nav", "fund_div")}
        eid = _eid_access(snapshot.grants, at)
        watermark = mark.dividends_verified_at if mark and mark.status == "SUCCEEDED" else None
        # 分红同步水位和空表都不证明本轮已查，也不能替代评分要求的全期分红凭据。
        dividend = dict(status="NOT_DUE", due_at=cutoff.isoformat(), coverage="UNVERIFIED",
                        eid_scope="ANNOUNCEMENT_LOOKUP_ONLY",
                        last_sync=watermark.isoformat() if watermark and watermark <= at else None)
        missing = [d for d in dates if d not in available["nav"]]
        # 本份额与 ETF 各有独立巡检。按本份额晚间同步档提示缺日，不等同于网站承诺披露时刻。
        due = datetime.combine(day, time(SLOTS[-1]), ZONE)
        status = "LOCAL_EVIDENCE" if not missing else "MISSING"
        if missing == [str(day)] and at < due:
            status = "NOT_DUE"
        prices = dict(status=status, through=str(day), expected=len(dates), verified=len(available["nav"]),
                      missing=missing, sync_hours_bjt=list(SLOTS), evening_check_at=due.isoformat())
        etf = dict(fund_code=close.exchange.TARGET,
                   rolling_nav_at=datetime.combine(day, time(22, 15), ZONE).isoformat())
        return dict(nav=prices, dividends=dividend, tushare=apis, eid=eid, target_etf=etf)


def _quotes(day, at, owner, root):
    start, limit = close.bounds(day)
    roster = close.exchange._roster(at)
    expected = [*close.sources.SYMBOLS[CODE], *roster["symbols"]]
    if len(set(expected)) != len(expected) or len(expected) != len(close.EXPECTED):
        raise ValueError("PREFLIGHT_ROSTER")
    result = dict(trade_date=str(day), opens_at=start.isoformat(), first_cutoff=limit.isoformat(),
                  expected=expected, roster=digest(roster))
    if at < start:
        return dict(result, status="NOT_DUE")
    # 周一通常检查周五的收盘和周六凌晨的首收时限，绝不重开采集窗口。
    evidence = close._audit(day, at)
    receipts, missing = evidence["receipts"], evidence["missing"]
    if (set(expected) != receipts.keys() | missing.keys() or receipts.keys() & missing.keys()
            or close._position() != (owner, True)):
        raise ValueError("PREFLIGHT_SCOPE")
    prior = close._prior(root, day)
    anchor = prior.get("first_receipt_set") or prior.get("receipt_set")
    if prior.get("owner_hash", owner) != owner or anchor and anchor != digest(receipts):
        raise ValueError("PREFLIGHT_BINDING")
    return dict(result, status="FIRST_RECEIPTS" if not missing else "INCOMPLETE", receipts=receipts, missing=missing)


def _access(at):
    access = {}
    for symbol in close.PUBLIC:
        try:
            access[symbol] = close._public().authorization(symbol, at=at) is True
        except INVALID:
            access[symbol] = None
    return access


def _ledger(owner_hash, at):
    """只核本人本份额是否已被结算系统标记。预检不代表完整账户验收。"""
    from sqlalchemy import text

    from app.services import fund_008888_account as account

    owner = close.sources.owner_id()
    if digest(owner) != owner_hash:
        raise ValueError("PREFLIGHT_OWNER_CHANGED")
    engine = account.core_engine()
    try:
        with engine.connect() as connection:
            connection.execute(text("SET TRANSACTION READ ONLY"))
            row = connection.execute(text("""
                SELECT issue, updated_at, snapshot->>'issue' AS snapshot_issue,
                       snapshot->'navDate' AS nav_day, snapshot->>'fundCode' AS code
                FROM sim_position WHERE user_id=:owner AND fund_code=:code AND (snapshot->>'shares')::numeric>0
            """), dict(owner=owner, code=CODE)).mappings().one()
            if row["code"] != CODE or row["updated_at"] > at:
                raise ValueError("PREFLIGHT_POSITION_CHANGED")
            reason = account.position_issue(dict(issue=row["issue"], snapshot=dict(issue=row["snapshot_issue"])))
            day = account._day(row["nav_day"]) if row["nav_day"] else None
            if not day or day > at.date():
                reason = reason or "POSITION_REVIEW"
            return dict(nav_date=day.isoformat() if day else None, issue=reason)
    finally:
        engine.dispose()


def inspect(at, *, root=close.ROOT):
    """只读实查，可单独用于排查。无开票、补件、模型调用、查变或业务写入。"""
    if at.tzinfo is None:
        raise ValueError("PREFLIGHT_CLOCK")
    at = at.astimezone(ZONE)
    cutoff = _cutoff(at)
    status, version = research_day(cutoff.date())
    blocked, gaps = [], []
    result = dict(fund_code=CODE, checked_at=at.isoformat(), cutoff=cutoff.isoformat(),
                  calendar=status, calendar_hash=version, blockers=blocked, gaps=gaps, formal=False)
    if status == "NON_TRADING_DAY":
        return dict(result, status="NON_TRADING_DAY")
    if status != "TRADING_DAY":
        return dict(result, status="BLOCKED", blockers=[status])
    try:
        owner, held = close._position()
    except INVALID:
        return dict(result, status="BLOCKED", blockers=["POSITION_UNVERIFIED"])
    if not held:
        return dict(result, status="NO_POSITION")
    # 账本异常会阻断建议验收，不阻断独立评分和预测。完整研究仍在原票上实时重核账户。
    try:
        ledger = _ledger(owner, at)
    except INVALID:
        ledger = dict(nav_date=None, issue="POSITION_UNVERIFIED")
    result["ledger"] = ledger
    result["advice_blockers"] = [ledger["issue"]] if ledger["issue"] else []
    result["change_check"] = dict(status="NOT_DUE", due_at=cutoff.isoformat())
    try:
        result["services"] = verify_running_services()
    except INVALID as exc:
        reason = str(exc)
        blocked.append(reason if re.fullmatch("DAILY_START_[A-Z_]+", reason) else "SERVICE_UNVERIFIED")
    try:
        day = date.fromisoformat(close.exchange.required_session(cutoff))
    except INVALID:
        return dict(result, status="BLOCKED", blockers=[*blocked, "CLOSE_DATE_UNVERIFIED"])
    try:
        result.update(_market(day, at, cutoff))
        if not result["tushare"]["daily"]:
            gaps.append("STOCK_ACCESS_REQUIRED")
        eid = result.get("eid", {})
        if not result["tushare"]["fund_nav"] and not eid.get("fund_nav"):
            gaps.append("NAV_ACCESS_REQUIRED")
        if not result["tushare"]["fund_div"] and not eid.get("fund_div"):
            gaps.append("DIVIDEND_ACCESS_REQUIRED")
        elif not result["tushare"]["fund_div"] and result["dividends"].get("coverage") == "UNVERIFIED":
            gaps.append("DIVIDEND_COVERAGE_UNVERIFIED")
        if result["nav"]["status"] == "MISSING":
            gaps.append("NAV_MISSING")
    except INVALID:
        gaps.append("NAV_DIVIDEND_UNVERIFIED")
    if day >= close.PUBLIC_FROM:
        access = result["public_access"] = _access(at)
        result["public_sources"] = {s: close.PUBLIC_SOURCES[s][0] for s in close.PUBLIC}
        if not all(access.values()):
            blocked.append("REFERENCE_ACCESS_REQUIRED")
    try:
        quotes = result["quotes"] = _quotes(day, at, owner, root)
        missing = quotes.get("missing", {})
        if public_missing := missing.keys() & set(close.PUBLIC):
            blocked.append("REFERENCE_PUBLICATION_PENDING" if all(
                missing[s] == "NOT_PUBLISHED" for s in public_missing) else "REFERENCE_RECEIPT_MISSING")
        if missing.keys() - set(close.PUBLIC):
            gaps.append("STOCK_RECEIPT_MISSING")
    except INVALID:
        blocked.append("QUOTE_EVIDENCE_UNVERIFIED")
    return dict(result, status="BLOCKED" if blocked else "PENDING_CUTOFF")


def _slot(at, cutoff):
    # 只随已有巡检复核。即使来源要求短时间重试，也不重复核查常驻版本和所有原件。
    for minutes in (10, 45, 135, 450):
        if at >= cutoff - timedelta(minutes=minutes):
            return str(minutes)
    return "daytime"


def after_close(result, started, *, root=close.ROOT):
    """原收盘和区间锁都已释放。保留原状态和重试时刻，只附简报与本地小回执。"""
    at = now().astimezone(ZONE)
    cutoff = _cutoff(at)
    slot = _slot(at, cutoff)
    folder = root / "preflight"
    path = folder / (str(cutoff.date()) + ".json")
    try:
        # 原子进程总等待 90 秒，Status 最多 30 秒，不抢占近期首收重试。
        next_check = datetime.fromisoformat(result["next_check_at"])
        if (at >= started + timedelta(seconds=40)
                or result["status"] == "WAITING_RETRY" and next_check <= at + timedelta(seconds=45)):
            result["preflight"] = dict(status="DEFERRED")
            result["next_check_at"] = min(next_check, at + timedelta(minutes=5), cutoff).isoformat()
            return
        with _lock(folder):
            history = close._load(path) or dict(fund_code=CODE, cutoff=cutoff.isoformat(), checks={})
            if history["fund_code"] != CODE or history["cutoff"] != cutoff.isoformat():
                raise ValueError("PREFLIGHT_DATE")
            checks = history["checks"]
            last = max(checks.values(), key=lambda item: item["checked_at"], default=None)
            if last and datetime.fromisoformat(last["checked_at"]) > at:
                raise ValueError("PREFLIGHT_CLOCK")
            key = digest(["EID_LEDGER_V3", slot, result["status"], result.get("observed")])
            current = checks.get(slot)
            if (not current or current["key"] != key
                    or "public_access" in current and current["public_access"] != _access(at)
                    or "eid" in current and current["eid"] != _registered_eid(at)):
                current = dict(inspect(at, root=root), key=key)
                checks[slot] = current
                check_storage()
                close._store(path, history)
                if set(current["blockers"]) - set(last["blockers"] if last else ()):
                    result["notify"] = True
                    result["message"] += " 008888 正式任务预检发现阻断，请核对预检回执。"
                advice = set(current.get("advice_blockers", []))
                if advice - set((last or {}).get("advice_blockers", [])):
                    result["notify"] = True
                    result["message"] += (" 008888 分红待核，账本尚未结算，影响建议验收。"
                                          if "POSITION_DIVIDEND_PENDING" in advice
                                          else " 008888 账本待核，影响建议验收。")
            result["preflight"] = {k: current[k] for k in ("status", "checked_at", "cutoff", "blockers", "gaps")}
            result["preflight"]["advice_blockers"] = current.get("advice_blockers", [])
    except Busy:
        result["preflight"] = dict(status="BUSY")
    except INVALID:
        result["preflight"] = dict(status="REVIEW")
        result["notify"] = True


def _registered_eid(at):
    from sqlalchemy import select

    from app.models.fund import SourceRegistry
    from app.services.fund_008888_eid import SOURCE

    with _session() as session:
        entry = nav._grant(session.scalar(select(SourceRegistry).where(SourceRegistry.source_code == SOURCE)))
    return _eid_access({SOURCE: entry}, at)
