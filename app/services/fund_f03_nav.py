"""单基金初始化的净值与分红增量。入口只由已确定持仓范围的准备流程显式调用。"""

import re
from collections import defaultdict
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path

from sqlalchemy import select, text
from sqlalchemy.orm import Session

from app.db.session import get_engine
from app.models.fund import FundDividend, FundShareClass, NavDaily, SimulationMarketRefresh, SourceRegistry
from app.repositories.fund_sync import TUSHARE_SOURCE_CODE as TS
from app.repositories.fund_sync import (
    TUSHARE_SOURCE_LICENSE_SCOPE,
    upsert_fund_dividends_batch,
    upsert_nav_daily_batch,
    valid_source_grant,
)
from app.services import fund_008888_eid as eid
from app.services.direction_1d_protocol import ZONE, calendar, digest
from app.services.fund_exposure_common import PROJECT, now, read, save
from app.services.fund_f03_nav_source import (
    PAID_DISABLED,
    Grant,
    Pages,
    SourceIssue,
    Transport,
    fetch_dividends,
    fetch_nav,
)
from app.services.fund_rating_period import last_completed_month
from app.services.material_content import location_exists
from app.services.nav_repair import contiguous_ranges
from app.services.official_fund_nav import DBFUND_LICENSE_SCOPE, OFFICIAL_NAV_CODES
from app.services.official_fund_nav import DBFUND_SOURCE_CODE as OFFICIAL
from app.services.simulation_market import merge_nav_sources, validate_registered_codes


@dataclass
class Snapshot:
    symbol: str
    grants: dict
    source_ids: dict
    navs: list
    dividends: tuple
    last: date | None


def _grant(item):
    scopes = {TS: TUSHARE_SOURCE_LICENSE_SCOPE, OFFICIAL: DBFUND_LICENSE_SCOPE}
    if item is not None and item.source_code == eid.SOURCE:
        if not eid.valid(item):
            return None
    elif item is None or item.source_code not in scopes or not valid_source_grant(
        item, code=item.source_code, scope=scopes[item.source_code]
    ):
        return None
    fingerprint = digest([item.source_code, item.source_id, item.license_scope, item.authorization_verified_at,
                          item.authorized_api_names, item.rate_limit_per_minute, item.retention_days])
    return Grant(item.source_code, frozenset(item.authorized_api_names), item.authorization_verified_at,
                 item.rate_limit_per_minute, item.retention_days, fingerprint)


def _current_grant(engine, grant, api):
    with Session(engine) as session:
        item = session.scalar(select(SourceRegistry).where(SourceRegistry.source_code == grant.source))
        return _grant(item) == grant and api in grant.apis


def _snapshot(session, code, start, end):
    symbol = session.scalar(select(FundShareClass.source_fund_code).where(
        FundShareClass.fund_code == code, FundShareClass.source_code == TS
    ))
    if not symbol or not re.fullmatch(code + r"\.(OF|SH|SZ)", symbol):
        raise ValueError("MARKET_REGISTERED_SHARE_MISMATCH")
    names = (TS, OFFICIAL) if code in OFFICIAL_NAV_CODES else (TS,)
    if code == eid.CODE:
        names += (eid.SOURCE,)
    grants, ids = {}, {}
    for item in session.scalars(select(SourceRegistry).where(SourceRegistry.source_code.in_(names))):
        grant = _grant(item)
        if item.source_code == eid.SOURCE and not grant:
            continue
        ids[item.source_code] = item.source_id
        if grant:
            grants[item.source_code] = grant
    available = select(NavDaily, SourceRegistry.source_code).join(SourceRegistry).where(
        NavDaily.fund_code == code, NavDaily.source_id.in_(tuple(ids.values())), NavDaily.nav_date <= end
    )
    navs = session.execute(available.where(NavDaily.nav_date >= start)).all()
    last = session.scalar(select(NavDaily.nav_date).where(
        NavDaily.fund_code == code, NavDaily.source_id.in_(tuple(ids.values())), NavDaily.nav_date <= end,
        NavDaily.unit_nav > 0,
    ).order_by(NavDaily.nav_date.desc()).limit(1))
    dividends = tuple(session.scalars(select(FundDividend).where(
        FundDividend.fund_code == code, FundDividend.source_id == ids.get(TS)
    ).limit(1001)))
    return Snapshot(symbol, grants, ids, navs, dividends, last)


def _usable(snapshot):
    rows, conflicts = defaultdict(list), set()
    for row, source in snapshot.navs:
        grant = snapshot.grants.get(source)
        if source == eid.SOURCE:
            received = row.source_published_at
            if (not grant or row.fund_code != eid.CODE or snapshot.symbol != eid.CODE + ".OF"
                    or row.source_id != snapshot.source_ids.get(source) or received is None
                    or not grant.verified <= received <= row.created_at <= row.updated_at <= now()
                    or received.astimezone(ZONE).date() < row.nav_date
                    or now() >= received + timedelta(days=grant.retention)):
                continue
        if (grant and "fund_nav" in grant.apis and grant.verified.tzinfo is not None
                and grant.verified <= now() and row.unit_nav and row.unit_nav > 0):
            rows[row.nav_date].append((row, source))
    selected = {}
    for day, values in rows.items():
        try:
            row, source = merge_nav_sources(values)[0]
            if row.accumulated_nav and row.accumulated_nav > 0:
                selected[day] = source
        except ValueError:
            conflicts.add(day)
    return selected, conflicts


def _ranges(snapshot, days, sessions, end, *, overseas):
    selected, conflict = _usable(snapshot)
    missing = sorted(set(days) - set(selected) - conflict)
    if not overseas:
        return contiguous_ranges(missing, sessions)
    # 境外只按已指定的估值日和原水位向前查询。不能用境内交易日、美国休市或申赎日推断停估。
    start = end - timedelta(days=13)
    if snapshot.last is not None:
        start = max(snapshot.last + timedelta(days=1), start)
    intervals = []
    for day in missing:
        if day >= start:
            break
        if intervals and day == intervals[-1][1] + timedelta(days=1) and (day - intervals[-1][0]).days <= 365:
            intervals[-1] = (intervals[-1][0], day)
        else:
            intervals.append((day, day))
    if start <= end:
        intervals.append((start, end))
    return tuple(intervals)


def _plan(pages, snapshot, days, sessions, end, calendar_hash):
    """保留原查询段，避免重启后把部分返回的同一段拆小再下载。数据库新缺口单独列出。"""
    requested = _ranges(snapshot, days, sessions, end, overseas=snapshot.symbol.startswith("017437."))
    identifier = digest(["nav-window-v1", snapshot.symbol, pages.cutoff, calendar_hash, days,
                         sorted((key, grant.fingerprint) for key, grant in snapshot.grants.items())])
    path = pages.root / ("plan-" + identifier + ".json")
    if not location_exists(path):
        save(path, {"identity": identifier, "ranges": [[str(a), str(b)] for a, b in requested]})
    saved = read(path)
    if saved["identity"] != identifier:
        raise RuntimeError("NAV_PLAN_MISMATCH")
    planned = tuple((date.fromisoformat(a), date.fromisoformat(b)) for a, b in saved["ranges"])
    if any(a > b or b > end or a < min((end - timedelta(days=13), *days)) for a, b in planned):
        raise RuntimeError("NAV_PLAN_OUT_OF_RANGE")
    if any(not any(a <= x and y <= b for a, b in planned) for x, y in requested):
        raise RuntimeError("NAV_BASELINE_CHANGED")
    return planned


def _collect(snapshot, pages, ranges, days, code, *, observed_on=None):
    selected, conflicts = _usable(snapshot)
    gathered, attempts, errors = defaultdict(list), [], set()
    sources = (OFFICIAL, TS) if code in OFFICIAL_NAV_CODES else (TS,)
    personal = code == eid.CODE and eid.SOURCE in snapshot.grants
    if personal:
        sources = (eid.SOURCE,)
        # 当日已由晚间巡检首次收取时，凌晨只核一次同日版本。修订保留冲突，禁止覆盖。
        if (observed_on is None and days and selected.get(days[-1]) == eid.SOURCE
                and not any(a <= days[-1] <= b for a, b in ranges)):
            ranges = (*ranges, (days[-1], days[-1]))
    for first, last in ranges:
        for source in sources:
            attempt = {"source": source, "start": str(first), "end": str(last)}
            attempts.append(attempt)
            try:
                rows = fetch_nav(pages, source, snapshot.symbol, first, last)
                if observed_on is not None:
                    # 模拟账户仅使用当前已经披露的值。供应商可能提前列出次日公告。
                    visible = tuple(row for row in rows if not row.ann_date or row.ann_date <= observed_on)
                    attempt["deferred"] = len(rows) - len(visible)
                    rows = visible
                attempt.update(status="AVAILABLE" if rows else "EMPTY", count=len(rows))
                for row in rows:
                    gathered[row.nav_date].append((row, source))
            except SourceIssue as error:
                attempt.update(status=str(error))
                if "CONFLICT" in str(error):
                    conflicts.update(day for day in days if first <= day <= last)
                    errors.add(str(error))
    staging = defaultdict(list)
    for day, values in sorted(gathered.items()):
        previous = [(row, src) for row, src in snapshot.navs if row.nav_date == day]
        try:
            _, preferred = merge_nav_sources(previous + values)[0]
        except ValueError:
            conflicts.add(day)
            continue
        if day in conflicts:
            continue
        selected[day] = preferred
        for row, source in values:
            old = next((record for record, src in previous if src == source), None)
            if old and old.content_hash != row.content_hash:
                errors.add("NAV_REVISION_PENDING")
                conflicts.add(day)
                break
        if day not in conflicts:
            for row, source in values:
                if source == eid.SOURCE and any(src == source for _, src in previous):
                    continue
                staging[source].append(row)
    for day in conflicts:
        selected.pop(day, None)
    if conflicts:
        errors.add("NAV_CONFLICT")
    missing = sorted(set(days) - set(selected))
    if missing or (not selected and not days):
        errors.add("NAV_GAP_UNKNOWN")
    if not days and ranges and not gathered:
        errors.add("NAV_PUBLICATION_UNVERIFIED")
    dividend_rows, verified, review = (), None, None
    try:
        if personal:
            # 公告目录与实施事件是两类证据。分红公告缺件不能用空事件、净值相等或旧水位代替。
            through = pages.cutoff.astimezone(ZONE).date()
            review = eid.check_dividends(pages, through)
            if review["status"] != "NO_MATCHING_NOTICE" or snapshot.dividends:
                raise SourceIssue("DIVIDEND_NOTICE_REVIEW")
            raise SourceIssue("EMPTY_UNRESOLVED")
        dividend_rows, row_count = fetch_dividends(pages, snapshot.symbol)
        if observed_on is not None and any(
            announced and announced > observed_on
            for row in dividend_rows for announced in (row.ann_date, row.implementation_ann_date)
        ):
            raise SourceIssue("DIVIDEND_PUBLICATION_UNVERIFIED")
        by_key = {row.source_event_key: row for row in dividend_rows}
        for old in snapshot.dividends:
            current = by_key.get(old.source_event_key)
            if current is None or current.content_hash != old.content_hash:
                raise SourceIssue("DIVIDEND_CONFLICT")
        if not row_count:
            # 查询成功但没有事件不等于全区间已核无分红，不能提升水位。
            raise SourceIssue("EMPTY_UNRESOLVED")
        verified = max(datetime.fromisoformat(r["received_at"]) for r in pages.receipts if r["api"] == "fund_div")
        dividend = {"status": "VERIFIED", "rows": row_count, "unique": len(dividend_rows),
                    "cash_unit": "CNY_PER_SHARE"}
    except SourceIssue as error:
        dividend_rows = ()
        dividend = {"status": str(error)}
        errors.add("DIVIDEND_" + str(error) if not str(error).startswith("DIVIDEND_") else str(error))
    result = {"fund_code": code, "status": "FAILED" if errors else "SUCCEEDED",
              "message": ",".join(sorted(errors)) or None, "source": "+".join(sorted(set(selected.values()))) or None,
              "nav_dates": sorted(map(str, selected)), "latest_nav_date": str(max(selected)) if selected else None,
              "nav_missing": list(map(str, missing)), "nav_conflicts": sorted(map(str, conflicts)),
              "nav_attempts": attempts, "dividends_verified_at": verified.isoformat() if verified else None,
              "dividend": dividend, "receipts": pages.receipts,
              "calendar_basis": "WATERMARK_AND_EXPLICIT_DATES" if code == "017437" else "VERIFIED_CN_SESSIONS",
              "forecast_use": "REQUIRES_INDEPENDENT_CUTOFF_PROOF"}
    if review:
        result["distribution_review"] = review
    return result, staging, dividend_rows


def _identity(snapshot):
    return digest([snapshot.symbol, sorted((name, grant.fingerprint) for name, grant in snapshot.grants.items()),
                   sorted((str(row.nav_date), src, row.content_hash) for row, src in snapshot.navs),
                   sorted((row.source_event_key, row.content_hash) for row in snapshot.dividends), snapshot.last])


def paid_only_skipped(result):
    """只有停用提示、没有新证据时，不能把原有行情/分红核验状态覆盖为一次失败。"""
    return (result.get("dividend", {}).get("status") == PAID_DISABLED
            and not result["receipts"] and not result["nav_conflicts"]
            and all(a["status"] == PAID_DISABLED for a in result["nav_attempts"]))


def _commit(engine, before, start, end, result, staged, dividends, checked_at):
    """事务内重验来源与基线。失败不提升分红水位，也不让一方先写入有冲突的估值日。"""
    code = result["fund_code"]
    with Session(engine) as session, session.begin():
        current = _snapshot(session, code, start, end)
        if _identity(before) != _identity(current):
            raise RuntimeError("NAV_SOURCE_OR_BASELINE_CHANGED")
        if paid_only_skipped(result):
            result["read_back_at"] = now().isoformat()
            return
        for source, values in staged.items():
            upsert_nav_daily_batch(session, source_id=current.source_ids[source], records=tuple(values))
            if source == eid.SOURCE:
                eid.bind_receipts(session, current, values, result)
        if dividends:
            upsert_fund_dividends_batch(session, source_id=current.source_ids[TS], records=dividends)
        state = session.get(SimulationMarketRefresh, code)
        if not state:
            state = SimulationMarketRefresh(fund_code=code)
            session.add(state)
        state.status = result["status"]
        state.attempted_at = checked_at
        state.message = result["message"]
        if result["dividends_verified_at"]:
            at = datetime.fromisoformat(result["dividends_verified_at"])
            if not state.dividends_verified_at or state.dividends_verified_at < at:
                state.dividends_verified_at = at
        session.flush()
        session.expire_all()
        after = _snapshot(session, code, start, end)
        stored = {(source, row.nav_date): row.content_hash for row, source in after.navs}
        recorded = {row.source_event_key: row.content_hash for row in after.dividends}
        if (any(stored.get((src, row.nav_date)) != row.content_hash for src, rows in staged.items() for row in rows)
                or any(recorded.get(row.source_event_key) != row.content_hash for row in dividends)
                or state.status != result["status"]):
            raise RuntimeError("NAV_REFRESH_READBACK_FAILED")
    result["read_back_at"] = now().isoformat()


def _run_one(engine, code, cutoff, pages, days, sessions, calendar_hash, checked_at):
    end = cutoff.date() - timedelta(days=1)
    start = min((end - timedelta(days=13), *days))
    with Session(engine) as session:
        snapshot = _snapshot(session, code, start, end)
    pages.grants = snapshot.grants
    ranges = _plan(pages, snapshot, days, sessions, end, calendar_hash)
    result, staged, dividends = _collect(snapshot, pages, ranges, days, code)
    pages.guard()
    _commit(engine, snapshot, start, end, result, staged, dividends, checked_at)
    return result


def prepare_market(scope, *, directory, cutoff, check_budget=None, required_dates=None):
    """以原计划时刻切分批次。只补已选份额，输出仍由每日入口按原格式保存和读回。"""
    cutoff = datetime.fromisoformat(cutoff) if isinstance(cutoff, str) else cutoff
    if cutoff.tzinfo is None or cutoff > now():
        raise ValueError("NAV_CUTOFF_INVALID")
    cutoff = cutoff.astimezone(ZONE)
    guard = check_budget or (lambda: None)
    guard()
    checked_at = now()
    codes = validate_registered_codes(tuple(scope))
    required_dates = required_dates or {}
    if set(required_dates) - set(codes):
        raise ValueError("NAV_DATE_SCOPE_MISMATCH")
    sessions, calendar_hash = calendar()
    end = cutoff.date() - timedelta(days=1)
    # 36 个月收益需要 37 个月末。月中运行时，首个基准日比从今天倒推三年更早。
    rating_end = last_completed_month(cutoff.date())
    earliest = rating_end.replace(year=rating_end.year - 3, day=1)
    planned = {}
    for code in codes:
        days = {date.fromisoformat(str(value)) for value in required_dates.get(code, ())}
        if (any(d > end or d < earliest for d in days)
                or (code != "017437" and not days.issubset(sessions))):
            raise ValueError("NAV_DATE_OUTSIDE_WINDOW")
        if code != "017437":
            if end.year > sessions[-1].year or end < sessions[0]:
                raise ValueError("CALENDAR_UNAVAILABLE")
            days.update(d for d in sessions if end - timedelta(days=13) <= d <= end)
        planned[code] = tuple(sorted(days))
    # 正式目录下同一批次的恢复、重跑共用逐页回执。临时测试目录不触碰正式回执。
    local = PROJECT / ".local-runs"
    directory = Path(directory).resolve()
    root = (local if directory.is_relative_to(local) else directory) / "f03-nav-receipts"
    engine, items = get_engine(), []
    for code in codes:
        guard()
        with engine.connect() as connection:
            if not connection.scalar(text("SELECT pg_try_advisory_lock(721104, :code)"), {"code": int(code)}):
                items.append({"fund_code": code, "status": "BUSY", "message": "MARKET_REFRESH_IN_PROGRESS",
                              "read_back_at": now().isoformat()})
                continue
            transport = Transport(guard, verify_grant=lambda grant, api: _current_grant(engine, grant, api))
            try:
                pages = Pages(root, cutoff, {}, transport, guard)
                items.append(_run_one(engine, code, cutoff, pages, planned[code], sessions, calendar_hash, checked_at))
            finally:
                transport.close()
                connection.execute(text("SELECT pg_advisory_unlock(721104, :code)"), {"code": int(code)})
    guard()
    return {"checked_at": checked_at.isoformat(), "scope": list(codes), "information_cutoff": cutoff.isoformat(),
            "status": "SUCCEEDED" if all(v["status"] == "SUCCEEDED" for v in items) else "PARTIAL_SUCCESS",
            "items": items}


def self_check():
    """T10 内存样例，演练分页、主备、同日冲突及相同分红去重。无需连接数据库或外部来源。"""
    from app.services.direction_1d_protocol import canonical
    from app.services.fund_f03_nav_source import FIELDS

    days = (date(2026, 12, 14), date(2026, 12, 15))
    snapshot = Snapshot("002112.OF", {}, {}, [], (), None)

    class Fixture:
        def __init__(self, scenario):
            self.scenario, self.receipts = scenario, []

        def get(self, source, api, params):
            self.receipts.append({"source": source, "api": api, "received_at": "2026-12-16T00:31:00+08:00"})
            if source == OFFICIAL:
                if self.scenario == "denied":
                    raise SourceIssue("DENIED")
                index = int(params["pages"].split("-")[0])
                item = {"date": str(days[index - 1]), "fundcode": "002112", "netvalue": 1, "totalnetvalue": 2}
                return canonical({"currentPage": index, "totalCount": 2, "totalPage": 2,
                                  "dataList": [] if self.scenario == "truncated" and index == 2 else [item]}).encode()
            fields = FIELDS[api].split(",")
            if api == "fund_nav":
                rows = [{"ts_code": "002112.OF", "nav_date": day.strftime("%Y%m%d"), "accum_nav": 2,
                         "unit_nav": 3 if day == days[0] and self.scenario == "conflict" else 1} for day in days]
            else:
                rows = [{"ts_code": "002112.OF", "div_proc": "实施", "ann_date": "20261201", "div_cash": "0.1",
                         "record_date": "20261202", "ex_date": "20261202", "pay_date": "20261203"}] * 2
            return canonical({"code": 0, "data": {"fields": fields, "has_more": False,
                                                    "items": [[r.get(f) for f in fields] for r in rows]}}).encode()

    samples = {}
    for scenario in ("normal", "denied", "truncated", "conflict"):
        item, staged, dividends = _collect(snapshot, Fixture(scenario), (days,), days, "002112")
        if (len(dividends) != 1 or item["dividend"]["rows"] != 2
                or (scenario == "conflict") != (item["status"] == "FAILED")
                or (scenario == "conflict" and any(r.nav_date == days[0] for rs in staged.values() for r in rs))
                or (scenario != "conflict" and item["source"] != (OFFICIAL if scenario == "normal" else TS))):
            raise RuntimeError("NAV_SELF_CHECK_FAILED")
        samples[scenario] = {"status": item["status"], "source": item["source"], "conflicts": item["nav_conflicts"],
                             "dividend": item["dividend"], "primary": item["nav_attempts"][0]["status"]}
    return {"fixture_only": True, "production_accepted": 0, "samples": samples}
