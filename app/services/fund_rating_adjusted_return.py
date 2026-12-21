"""008888 当月比较组。复权收益和现金事件分开验，不用空分红表证明没有分红。"""

from calendar import monthrange
from datetime import date, datetime, timedelta
from decimal import Decimal, localcontext

from sqlalchemy import select

from app.models.fund import FundDividend
from app.services import fund_008888_history as history
from app.services import fund_008888_rating_documents as documents
from app.services import fund_008888_rating_series as events
from app.services import fund_rating_price_metrics as metrics
from app.services.direction_1d_protocol import ZONE, digest
from app.services.fund_evidence_index import stamp
from app.services.fund_exposure_common import now, read
from app.services.fund_f03_nav_source import SourceIssue
from app.services.fund_rating_chip_composite import REVISION, WEIGHTS, _performance
from app.services.fund_ready_account import _holdings, _owner, _session

SINCE = datetime(2026, 12, 19, 9, 40, tzinfo=ZONE)
METHOD = "TS_ADJ_NAV_COHORT_V1"
GROUP = (history.CODE, *history.PEERS)
FAILURES = (SourceIssue, ValueError, KeyError, TypeError, ArithmeticError, FileNotFoundError, RuntimeError)


def _require(ok, reason):
    if not ok:
        raise SourceIssue(reason)


def _series(code, days, table, cutoff):
    _require(set(days) <= table.keys(), "INCOMPLETE_NAV")
    levels = {}
    for day, row in table.items():
        if not days[0] <= day <= days[-1]:
            continue
        d = date.fromisoformat(day)
        _require(row.nav_date == d and row.ts_code == history.SYMBOLS[code]
                 and history._visible(row, cutoff), "WRONG_SHARE_OR_DATE")
        if day not in days:
            _require(d.weekday() >= 5 and d.month % 3 == 0 and d.day == monthrange(d.year, d.month)[1],
                     "UNEXPECTED_NAV")
        # 首版只核没有拆分、分配冲突的三条曲线。非零事件必须另核复权因子与实施日。
        value = row.adjusted_nav
        _require(isinstance(value, Decimal) and value.is_finite() and value > 0
                 and value == row.unit_nav == row.accumulated_nav
                 and row.accumulated_dividend in (None, Decimal(0)), "ADJUSTMENT_REVIEW")
        if day in days:
            levels[day] = value
    return levels


def _calculate(levels, days):
    ends = metrics._month_ends(days)
    values, windows = {}, {}
    _require(set(levels) == set(GROUP), "WRONG_COHORT")
    for key, n, start in (("one_year", 1, ends[-13]), ("three_year", 3, ends[0])):
        interval = days[days.index(start):]
        values[key] = dict(start_date=start, scope="同指数联接 C 类复权净值", peers=[
            dict(code=c, name="C", start=str(levels[c][start]), end=str(levels[c][ends[-1]])) for c in GROUP])
        windows[key] = metrics._window(levels[history.CODE], interval, n)
    with localcontext() as ctx:
        ctx.prec = 42
        score, items = _performance(values, ends[-1])
    return dict(score=str(score), weight_pct=WEIGHTS["return"], windows=windows, endpoints=values,
                ranks=[i["value"] for i in items if i["name"].endswith("排名")])


def _originals(session, scope, cutoff, days, available):
    grant, binding = events._scope(session, cutoff)
    _require(scope.fund_code == history.CODE and stamp(scope.cutoff) == stamp(cutoff)
             and binding["owner_hash"] == scope.owner_hash
             and SINCE <= cutoff <= now() < history.NEXT_MONTH, "WRONG_SCOPE")
    position = _holdings(_owner(scope), history.CODE).get(history.CODE)
    _require(position, "NO_POSITION")
    checks = available["_rating_checks"]
    cohort = checks["peer_eligibility"]
    _require(available.get("peer_eligibility") is True and cohort["status"] == "CHECKED"
             and cohort["grant"] == grant.fingerprint and cohort["members"] == list(GROUP)
             and cohort["as_of"] == history.AS_OF and cohort["days"] == len(days), "COHORT_REVIEW")
    _require(not session.scalar(select(FundDividend.fund_code).where(
        FundDividend.fund_code.in_(GROUP), FundDividend.updated_at <= cutoff,
        FundDividend.ex_date.between(date.fromisoformat(days[0]), date.fromisoformat(days[-1]))
    ).limit(1)), "REGISTERED_EVENT_REVIEW")
    control = events._control(session, events._days(), cutoff)
    catalog = events._catalogue(binding, grant, cutoff, control, read(events._seal_path(binding)))
    _require(not catalog["empty"] and not any(catalog["hits"][c] for c in GROUP), "DISTRIBUTION_REVIEW")
    # 对旧库只查冲突，计算的三个序列一律来自当期已授权的原文。
    previous = history._old(history._inputs(cutoff)["r5_inputs"], cutoff, days)
    saved = history._saved(session, cutoff)
    proofs, levels = {}, {}
    for code in GROUP:
        key = "nav" if code == history.CODE else "nav:" + code
        _require(set(days) <= set(available.get(key, ())) and not set(days).intersection(
            available.get("_observations", {}).get(key, {}).get("dates", ())), "NAV_REVIEW")
        table, nav = history._read_back(grant, code, "fund_nav", cutoff)
        eligible, conflicts = history._compare(table, previous[code], saved if code == history.CODE else {},
                                               days, cutoff)
        _require(not conflicts and eligible == days, "NAV_CONFLICT")
        (actions, count), div = history._read_back(grant, code, "fund_div", cutoff)
        _require(not actions and not count, "DISTRIBUTION_REVIEW")
        for row in (nav, div):
            received = datetime.fromisoformat(row["received_at"])
            _require(grant.verified <= received <= cutoff and now() < received + timedelta(days=grant.retention),
                     "EXPIRED")
        values = levels[code] = _series(code, days, table, cutoff)
        proofs[code] = dict(nav=nav["receipt"], events=div["receipt"],
                            curve=digest([[d, str(values[d])] for d in days]))
    _require(position == _holdings(_owner(scope), history.CODE).get(history.CODE), "POSITION_CHANGED")
    return dict(status="CHECKED", method=METHOD, as_of=history.AS_OF, source=history.TS, field="fund_nav.adj_nav",
                position=digest(position), conflicts_checked=digest([history.MONTHLY, saved]),
                revision=REVISION, scope=digest(scope.keys()), grant=grant.fingerprint, cohort=digest(cohort),
                calendar=digest(days), days=len(days), receipts=proofs, directory=catalog["proof"],
                directory_period=[catalog["days"][0], catalog["days"][-1]], directory_days=len(catalog["days"]),
                result=_calculate(levels, days), published=False, event_coverage=False, zero_inferred=False)


def apply_existing(session, scope, cutoff, dates, available):
    if not (scope.fund_code == history.CODE and SINCE <= cutoff < history.NEXT_MONTH):
        return
    checks = available.setdefault("_rating_checks", {})
    checks.pop("adjusted_return", None)
    try:
        days = history._calendar()
        _require([d for d in dates if d >= history.START] == days, "CALENDAR_REVIEW")
        checks["adjusted_return"] = _originals(session, scope, cutoff, days, available)
    except FAILURES as exc:
        checks["adjusted_return"] = dict(status="REVIEW_REQUIRED", method=METHOD,
                                         reason=str(exc) if isinstance(exc, SourceIssue) else "EVIDENCE_REVIEW")


def applicable(proof, peers, dates, available):
    # 这里只用于安排工单。实际通过前须再从原件独立复算。
    cohort = available.get("_rating_checks", {}).get("peer_eligibility", {})
    return (tuple(peers) == history.PEERS and proof.get("method") == METHOD and proof.get("status") == "CHECKED"
            and proof.get("revision") == REVISION and proof.get("calendar") == digest(dates)
            and proof.get("days") == len(dates) == 726 and proof.get("as_of") == dates[-1] == history.AS_OF
            and available.get("peer_eligibility") is True and cohort.get("status") == "CHECKED"
            and proof.get("grant") == cohort.get("grant") and proof.get("event_coverage") is False
            and proof.get("zero_inferred") is False and proof.get("published") is False
            and proof.get("cohort") == digest(cohort) and set(proof.get("receipts", {})) == set(GROUP)
            and all(set(dates) <= set(available.get(k, [])) and not set(dates).intersection(
                available.get("_observations", {}).get(k, {}).get("dates", ()))
                for k in ("nav", *("nav:" + c for c in peers))))


def replay(scope, options, expected):
    """独立回读授权、比较组和原件。不能凭任务附带的小结或旧分数关闭补件。"""
    cutoff = datetime.fromisoformat(scope.cutoff).astimezone(ZONE)
    available = options["available"]
    days = history._calendar()
    _require(options["month_end"] == history.AS_OF and applicable(expected, options["peers"], days, available)
             and [d for d in options["sessions"] if d >= history.START] == days
             and expected["scope"] == digest(scope.keys()), "INPUT_CHANGED")
    with _session() as session:
        documents._cohort(cutoff)
        peer = documents._outcomes(session, scope, cutoff, days, available)["peer_eligibility"]
        _require(digest(peer) == expected["cohort"], "COHORT_CHANGED")
        actual = _originals(session, scope, cutoff, days, available)
    with _session() as session:
        grant, binding = events._scope(session, cutoff)
        _require(actual == expected and grant.fingerprint == actual["grant"]
                 and binding["owner_hash"] == scope.owner_hash and now() < history.NEXT_MONTH, "VERSION_CHANGED")
    return actual
