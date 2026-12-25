"""008888 模拟账本区间证明。独立重取官方净值和公告，绝不修改全局分红水位或研究证据。"""

import argparse
import json
import re
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import Decimal
from hashlib import sha256

from sqlalchemy import select, text
from sqlalchemy.orm import Session

from app.integrations import fund_008888_eid_div as div
from app.integrations import fund_008888_eid_nav as price
from app.models.fund import FundDividend, SimulationMarketRefresh
from app.services import fund_008888_eid as eid
from app.services import fund_f03_nav as nav
from app.services import simulation_recovery as recovery
from app.services.direction_1d_protocol import ZONE, calendar, digest
from app.services.fund_exposure_common import now
from app.services.fund_f03_nav_source import Pages, SourceIssue, Transport
from app.services.simulation_recovery_ledger import _owner, core_engine
from app.services.simulation_recovery_market import RECEIPTS

BASIS = "CSRC_EID_008888_INTERVAL_V1"
CODE = eid.CODE
HOME = recovery.ROOT / "dividend-coverage" / "eid-008888"
MAX_AGE = timedelta(days=2)
REVIEW_ERRORS = (SourceIssue, ValueError, LookupError, TypeError, ArithmeticError, AttributeError,
                 FileNotFoundError, RuntimeError)


@dataclass(frozen=True)
class Point:
    nav_date: date
    unit_nav: Decimal
    accumulated_nav: Decimal
    content_hash: str
    source_published_at: datetime  # 原件实收上界，不等于披露日。
    fund_code: str = CODE
    ann_date: None = None


def _require(ok, issue):
    if not ok:
        raise SourceIssue("EID_INTERVAL_" + issue)


def _account():
    """只读已绑定的本人正份额，不传出金额、交易或持仓明细。"""
    owner = _owner()
    engine = core_engine()
    try:
        with engine.connect() as conn:
            conn.execute(text("SET TRANSACTION READ ONLY"))
            row = conn.execute(text("""
                SELECT p.opening_balance->'startDate' AS opening,
                       (SELECT min(trade_date) FROM sim_order
                        WHERE user_id=:owner AND fund_code=:code AND status<>'CANCELLED') AS first,
                       (SELECT array_agg(DISTINCT trade_date ORDER BY trade_date) FROM sim_order
                        WHERE user_id=:owner AND fund_code=:code AND status='PENDING') AS pending
                FROM sim_position p JOIN sim_account a ON a.user_id=p.user_id
                  JOIN user_account u ON u.user_id=a.user_id AND u.status='ACTIVE'
                WHERE p.user_id=:owner AND p.fund_code=:code
                  AND p.snapshot->>'fundCode'=:code AND (p.snapshot->>'shares')::numeric>0
            """), dict(owner=owner, code=CODE)).mappings().one_or_none()
    finally:
        engine.dispose()
    _require(row and owner == _owner(), "OWNER")
    opening = row["opening"]
    start = date(*opening) if isinstance(opening, list) else date.fromisoformat(opening) if opening else row["first"]
    _require(start and (not row["first"] or start <= row["first"]), "START")
    return digest(owner), start, set(row["pending"] or [])


def _dates(start, end):
    sessions, version = calendar()
    _require(sessions and sessions[0] <= start <= end <= sessions[-1]
             and end <= now().astimezone(ZONE).date(), "CALENDAR")
    expected = [d for d in sessions if start <= d <= end]
    _require(expected and expected[-1] == end, "CALENDAR")
    return expected, version


def _baseline(session, start):
    """重查原库所有版本，只作冲突和变更检测。区间内传给账本的每个净值另取自 EID 原件。"""
    mark = session.get(SimulationMarketRefresh, CODE)
    _require(mark and mark.status == "FAILED" and mark.message == "DIVIDEND_EMPTY_UNRESOLVED", "SYNC")
    snapshot = nav._snapshot(session, CODE, start, now().astimezone(ZONE).date())
    grant = snapshot.grants.get(eid.SOURCE)
    _require(grant and grant.source == eid.SOURCE and {"fund_nav", "fund_div"} <= grant.apis
             and grant.verified <= now() and eid.access(grant, now()), "GRANT")
    _require(snapshot.symbol == CODE + ".OF" and snapshot.last and not snapshot.dividends
             and session.scalar(select(FundDividend.fund_code).where(FundDividend.fund_code == CODE).limit(1))
             is None, "EVENT")
    usable, conflicts = nav._usable(snapshot)
    expected, version = _dates(start, snapshot.last)
    _require(not conflicts and sorted(usable) == expected and usable[snapshot.last] == eid.SOURCE, "LOCAL_DATES")
    _require(len({(r.nav_date, src) for r, src in snapshot.navs}) == len(snapshot.navs), "DUPLICATE")
    local = []
    for row, src in snapshot.navs:
        _require(row.fund_code == CODE and row.nav_date in usable and src in (eid.SOURCE, nav.TS)
                 and row.source_id == snapshot.source_ids[src] and row.unit_nav == row.accumulated_nav
                 and row.unit_nav > 0 and row.adjusted_nav in (None, row.unit_nav)
                 and row.accumulated_dividend in (None, 0) and re.fullmatch("[0-9a-f]{64}", row.content_hash)
                 and (src != eid.SOURCE or row.ann_date is None and row.source_published_at is not None),
                 "LOCAL_VALUES")
        local.append((row.nav_date, src, row.content_hash, row.unit_nav, row.accumulated_nav,
                      row.adjusted_nav, row.accumulated_dividend, row.ann_date, row.source_published_at))
    return grant, snapshot, expected, version, digest(sorted(local))


def _wire_hash(points):
    rows = (f"{p.nav_date}|{p.unit_nav.normalize():f}|{p.accumulated_nav.normalize():f}|"
            f"{p.content_hash}|{int(p.source_published_at.timestamp())}\n" for p in points)
    return sha256("".join(rows).encode("utf-8")).hexdigest()


def _prices(pages, start, end, expected):
    """每 28 天最多 20 个开市日。分页、份额和日期由原官网解析器复核。"""
    points = []
    ids = set()
    while start <= end:
        last = min(end, start + timedelta(days=27))
        args = price.params(start, last, 0)
        raw, seen = eid._page(pages, "fund_nav", args)
        rows, count = price.parse(raw, start, last, 0, seen)
        _require(len(rows) == count, "NAV_PAGE")
        for row, item in zip(rows, json.loads(raw)["aaData"], strict=True):
            _require(not item["memo"].strip() and item["idStr"] not in ids
                     and not any(item.get(k) for k in ("splitRatio", "cashDividend", "exDate", "dividend",
                                                        "shareReferencNetValue", "shareReferencNetValueTotal"))
                     and row.unit_nav == row.accumulated_nav and row.fund_code == CODE, "PRICE_CHANGE")
            ids.add(item["idStr"])
            points.append(Point(row.nav_date, row.unit_nav, row.accumulated_nav, row.content_hash, seen))
        start = last + timedelta(days=1)
    points.sort(key=lambda p: p.nav_date)
    _require([p.nav_date for p in points] == expected, "MISSING_OR_EXTRA_DAY")
    return points


def _off():
    raise SourceIssue("EID_INTERVAL_ORIGINAL_MISSING")


def _evidence(baseline, start, cutoff, *, transport=None, budget=lambda: None):
    grant, snapshot, expected, version, local_hash = baseline
    end = expected[-1]
    _require(grant.verified <= cutoff <= now() and cutoff.astimezone(ZONE).date() >= end, "TIME")
    pages = Pages(RECEIPTS, cutoff, {eid.SOURCE: grant}, transport or (lambda *_: _off()), budget)
    review = eid.check_dividends(pages, cutoff.astimezone(ZONE).date())
    reports = review["reports"]
    _require(eid.notice_summary(review, pages.receipts, cutoff.isoformat())
             and reports["status"] == "NO_DISTRIBUTION_IN_REPORTS" and reports["count"] == 3
             and reports["start"] == str(div.INCEPTION) and reports["through"] == "2026-06-30"
             and set(r["announcement_id"] for r in review["notices"]) == set(div.ANCHORS)
             and review["identity"]["announcement_id"] == div.CONTROL_ID, "NOTICE")
    points = _prices(pages, start, end, expected)
    lookup = {p.nav_date: p for p in points}
    for row, src in snapshot.navs:
        point = lookup[row.nav_date]
        _require(point.unit_nav == row.unit_nav and point.accumulated_nav == row.accumulated_nav
                 and (src != eid.SOURCE or point.content_hash == row.content_hash), "NAV_CONFLICT")
    receipts = pages.receipts
    times = [datetime.fromisoformat(r["received_at"]) for r in receipts]
    observed = max(times)
    _require(all(cutoff <= t <= now() and t.astimezone(ZONE).date() == cutoff.astimezone(ZONE).date() for t in times)
             and observed - cutoff <= timedelta(minutes=15), "RECEIPT_TIME")
    _require(len(set(r["request_sha256"] for r in receipts)) == len(receipts), "REPEATED_REQUEST")
    expires = min(observed + MAX_AGE, min(times) + timedelta(days=grant.retention))
    _require(observed <= now() < expires, "EXPIRED")
    proof = dict(basis=BASIS, code=CODE, source=eid.SOURCE, owner=digest(_owner()), start=str(start), end=str(end),
                 cutoff=cutoff.isoformat(), observed_at=observed.isoformat(), expires_at=expires.isoformat(),
                 calendar=version, days=len(points), grant=grant.fingerprint, local=local_hash, review=digest(review),
                 reports=reports["proof"], navs_sha256=_wire_hash(points),
                 receipts=[[r["request_sha256"], r["receipt_sha256"], r["sha256"]] for r in receipts])
    return proof, points


def _load():
    key = recovery._read(HOME / "current.json").get("sha256", "")
    if not key:
        return None
    _require(re.fullmatch(r"[0-9a-f]{64}", key), "POINTER")
    body = recovery._read(HOME / (key + ".json"))
    _require(digest(body) == key and body["basis"] == BASIS and body["source"] == eid.SOURCE and body["code"] == CODE
             and body["owner"] == digest(_owner()) and datetime.fromisoformat(body["observed_at"]) <= now()
             < datetime.fromisoformat(body["expires_at"]), "PROOF")
    return key, body


def _publish(proof):
    key = digest(proof)
    HOME.mkdir(parents=True, exist_ok=True)
    path = HOME / (key + ".json")
    if not path.exists():
        recovery._save(path, proof)
    if recovery._read(path) != proof:
        raise OSError("EID_INTERVAL_PROOF_READBACK")
    recovery._save(HOME / "current.json", {"sha256": key})
    if _load() != (key, proof):
        raise OSError("EID_INTERVAL_POINTER_READBACK")
    return key


def _revoke(reason):
    """仅撤下可用指针。原件、原证明和首次失效原因都保留，重复巡检不再改写。"""
    path = HOME / "current.json"
    previous = recovery._read(path).get("sha256")
    if previous:
        recovery._save(path, dict(status="REVIEW", reason=reason, at=now().isoformat(),
                                  previous_sha256=previous))


def current_pointer(interval):
    """巡检摘要也不能继续展示已过期或已撤下的证明。实际结算另需重放全部原件。"""
    try:
        pair = _load()
        return bool(pair and pair[0] == interval["evidence_sha256"] and pair[1]["end"] == interval["end"])
    except REVIEW_ERRORS:
        return False


def _restore(session):
    pair = _load()
    if not pair:
        return None
    key, saved = pair
    start = date.fromisoformat(saved["start"])
    baseline = _baseline(session, start)
    owner, current_start, pending = _account()
    _require(current_start == start and owner == saved["owner"], "ACCOUNT_CHANGED")
    _require({d for d in pending if d <= baseline[2][-1]} <= set(baseline[2]), "PENDING_DATES")
    proof, points = _evidence(baseline, start, datetime.fromisoformat(saved["cutoff"]))
    _require(proof == saved and _load() == pair, "CHANGED")
    return key, saved, points


def signed_revision(session):
    """仅让当前模拟结算版本感知凭证，永远不影响研究标签。"""
    try:
        active = _restore(session)
        return active[0] if active else None
    except REVIEW_ERRORS:
        return None


def for_market(session, code, navs, dividends, state):
    """Java 只接收逐日重读的原始 EID 披露。查询区间不足或出现后续新日则不得用旧凭证。"""
    if (code != CODE or not navs or dividends or not state or state["status"] != "FAILED"
            or state["message"] != "DIVIDEND_EMPTY_UNRESOLVED"):
        return None
    try:
        active = _restore(session)
        if not active:
            return None
        key, proof, points = active
        start, end = (date.fromisoformat(proof[k]) for k in ("start", "end"))
        visible = [r for r, src in navs if r.nav_date >= start]
        _require(len(visible) == len(points) and all(
            row.fund_code == CODE and row.nav_date == p.nav_date and row.unit_nav == p.unit_nav
            and row.accumulated_nav == p.accumulated_nav for row, p in zip(visible, points, strict=True)),
            "MARKET_MISMATCH")
        before = [(r, src) for r, src in navs if r.nav_date < start]
        evidence = dict(fund_code=CODE, start_date=start, end_date=end, basis=BASIS, evidence_sha256=key,
                        observed_at=datetime.fromisoformat(proof["observed_at"]),
                        expires_at=datetime.fromisoformat(proof["expires_at"]), navs_sha256=proof["navs_sha256"])
        return evidence, [*before, *((p, eid.SOURCE) for p in points)]
    except REVIEW_ERRORS:
        return None


def _certify(engine, cutoff, budget, transport):
    owner, start, required = _account()
    with Session(engine) as session:
        before = _baseline(session, start)
    _require({d for d in required if d <= before[2][-1]} <= set(before[2]), "PENDING_DATES")
    proof, _ = _evidence(before, start, cutoff, transport=transport, budget=budget)
    budget()
    with Session(engine) as session:
        checked, _ = _evidence(_baseline(session, start), start, cutoff, budget=budget)
    _require(checked == proof and _account() == (owner, start, required) and owner == proof["owner"],
             "BASELINE_CHANGED")
    budget()
    return proof, _publish(proof)


def collect(*, cutoff=None, budget=lambda: None):
    """与正式同步共用每基金锁。仅由本人巡检或明确的 008888 核查入口调用。"""
    engine = nav.get_engine()
    requests = 0
    cutoff = cutoff or now()
    transport = Transport(budget, verify_grant=lambda g, api: nav._current_grant(engine, g, api))

    def download(grant, api, params):
        nonlocal requests
        _require(grant.source == eid.SOURCE and api in eid.APIS, "SOURCE")
        requests += 1
        return transport(grant, api, params)

    try:
        budget()
        with engine.connect() as conn:
            params = {"code": int(CODE)}
            if not conn.scalar(text("SELECT pg_try_advisory_lock(721104, :code)"), params):
                return dict(status="BUSY", network_requests=0)
            try:
                body, key = _certify(engine, cutoff, budget, download)
                return dict(status="VERIFIED", start=body["start"], end=body["end"], days=body["days"],
                            basis=BASIS, evidence_sha256=key, observed_at=body["observed_at"],
                            expires_at=body["expires_at"], network_requests=requests)
            except REVIEW_ERRORS as exc:
                reason = str(exc) if isinstance(exc, SourceIssue) else type(exc).__name__
                _revoke(reason)
                return dict(status="UNRESOLVED", reason=reason, network_requests=requests)
            finally:
                conn.execute(text("SELECT pg_advisory_unlock(721104, :code)"), params)
    finally:
        transport.close()


def after_sync(state, ledger, run, budget):
    """同一次本人后台巡检内复用六组公告回执，只为该基金新增区间核价。"""
    if CODE not in run.get("attempted", []) or CODE not in ledger["codes"]:
        return
    _require(digest(_owner()) == ledger["owner_hash"] == state["owner_hash"], "OWNER")
    row = state["funds"][CODE]
    result = row["result"]
    review = result.get("distribution_review") or {}
    if (result.get("fund_code") != CODE or result.get("nav_status") != "SUCCEEDED"
            or result.get("dividend_status") != "EMPTY_UNRESOLVED"
            or result.get("message") != "DIVIDEND_EMPTY_UNRESOLVED" or result.get("new_dividend_events") != 0
            or review.get("status") != "NO_MATCHING_NOTICE" or review.get("flags") != []
            or review.get("through") != row["at"][:10]
            or not result.get("read_back_at") or not result.get("latest_nav_date")
            or result.get("more_pending") or row.get("gaps")
            or result.get("nav_missing") or result.get("nav_conflicts")):
        interval = dict(status="UNRESOLVED", reason="EID_INTERVAL_SYNC_UNVERIFIED", network_requests=0)
    else:
        try:
            interval = collect(cutoff=datetime.fromisoformat(row["at"]), budget=budget)
        except recovery.BudgetReached:
            _revoke("EID_INTERVAL_TIME_LIMIT")
            raise
    if interval["status"] != "VERIFIED":
        _revoke(interval.get("reason", "EID_INTERVAL_SYNC_BUSY"))
    row["interval"] = dict(interval, day=row["at"][:10], attempt=row["at"])
    run.setdefault("intervals_checked", []).append(CODE)
    if run["network_requests"] is not None:
        run["network_requests"] += interval["network_requests"]


def inspect():
    owner, start, pending = _account()
    with Session(nav.get_engine()) as session:
        grant, _, dates, *_ = _baseline(session, start)
        return dict(status="VERIFIED" if signed_revision(session) else "UNRESOLVED",
                    start=str(start), end=str(dates[-1]),
                    days=len(dates), owner_matches=owner == digest(_owner()), grant=grant.source,
                    pending_dates_covered={d for d in pending if d <= dates[-1]} <= set(dates))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--collect", action="store_true")
    args = parser.parse_args()
    if args.collect:
        recovery.check_storage()
        with recovery._lock(recovery.ROOT):
            result = collect(budget=recovery._guard(digest(_owner()), recovery.time.monotonic(), recovery.ROOT))
    else:
        result = inspect()
    print(json.dumps(result, ensure_ascii=False))
    return 0 if result["status"] == "VERIFIED" else 1


if __name__ == "__main__":
    raise SystemExit(main())
