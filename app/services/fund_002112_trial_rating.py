"""002112 月评实收核查。分红、任职与模拟账本同步进度相互独立。"""

from datetime import datetime
from time import monotonic

from app.db.session import get_engine
from app.services.direction_1d_protocol import ZONE, digest
from app.services.fund_evidence_index import stamp
from app.services.fund_exposure_common import PROJECT, now, read
from app.services.fund_f03_nav_source import FIELDS, TS, Pages, SourceIssue, _ts_rows, fetch_dividends
from app.services.fund_f03_rating import plan_rating
from app.services.fund_ready_account import _holdings
from app.services.fund_ready_index_precision import owner_id
from app.services.fund_stage4_rating_pages import _never_fetch, _registration, collect, tenure
from app.services.material_file_access import file_write_lock
from app.services.simulation_recovery import check_storage

CODE = "002112"
SINCE = datetime(2026, 12, 18, 18, 42, tzinfo=ZONE)
ROOT = PROJECT / ".local-runs" / "stage4-rating-receipts"
PAIRS = (("dividend", "fund_div", CODE), ("manager_history", "fund_manager", CODE))


def _require(condition, reason):
    if not condition:
        raise SourceIssue(reason)


def _dates(dates):
    if not dates or list(dates) != sorted(set(dates)):
        return []
    month = str(int(dates[-1][:4]) - 3) + dates[-1][4:7]
    start = max((d for d in dates if d.startswith(month)), default=None)
    return [d for d in dates if d >= start] if start else []


def _distribution(events, count, snapshot, dates, cutoff):
    # 全表含分红实施时的简版和完整版，沿用已有规则只合并内容完全相符的两条。
    through = dates[-1]
    known = {(str(v.ex_date), v.cash_dividend) for v in snapshot.dividends
             if v.process_status == "实施" and v.updated_at <= cutoff and v.ex_date and str(v.ex_date) <= through}
    completed = [e for e in events if e.process_status == "实施"]
    received = {(str(e.ex_date), e.cash_dividend) for e in completed if str(e.ex_date) <= through}
    affected = sorted(d for d, _ in received if dates[0] <= d <= through)
    status = "DISTRIBUTION_NOTICE_REVIEW" if count else "EMPTY_UNRESOLVED"
    if known != received:
        status = "DIVIDEND_CONFLICT"
    return dict(status=status, rows=count, distinct_events=len(completed), matched=len(known & received),
                missing_from_response=len(known - received), missing_from_database=len(received - known),
                in_period=len(affected), estimated_dates=False, approved_days=0, zero_inferred=False,
                interval_start=dates[0], interval_end=through, interval_days=len(dates))


def _one(snapshot, grant, cutoff, dates, api):
    symbol = snapshot.symbol
    _require(api in grant.apis and grant.verified <= cutoff, "NO_PERMISSION")
    identity = digest([api, symbol, FIELDS[api], grant.fingerprint, dates[-1]])
    path = ROOT / "monthly" / (identity + ".json")
    _require(path.is_file(), "NOT_COLLECTED")
    pointer = read(path)
    start = datetime.fromisoformat(pointer["cutoff"])
    _require(pointer["identity"] == identity and grant.verified <= start <= cutoff, "INVALID_SCOPE_OR_TIME")
    pages = Pages(ROOT, start, {TS: grant}, _never_fetch, lambda: None)
    if api == "fund_div":
        events, count = fetch_dividends(pages, symbol)
        result = _distribution(events, count, snapshot, dates, cutoff)
    else:
        rows = _ts_rows(pages, api, dict(ts_code=symbol))
        result = tenure(rows, symbol, datetime.fromisoformat(dates[-1]).date())
        # 空白离任日期保留为未知。当前官网列名不能证明完整的任职历史。
        result["blank_end"] = sum(isinstance(r.get("end_date"), str) and not r["end_date"].strip() for r in rows)
    proofs = [[p["request_sha256"], p["receipt_sha256"]] for p in pages.receipts]
    _require(proofs and pointer["pages"] == proofs and all(
        start <= datetime.fromisoformat(p["received_at"]) <= cutoff for p in pages.receipts), "PAGE_VERSION_OR_TIME")
    return dict(result, receipt=identity, proof=digest(pointer), accepted=False)


def apply_existing(snapshot, scope, cutoff, dates, available):
    if (scope.fund_code != CODE or cutoff < SINCE or not dates or snapshot.symbol != CODE + ".OF"
            or cutoff > now() or stamp(scope.cutoff) != stamp(cutoff) or scope.owner_hash != digest(owner_id())):
        return
    days = _dates(dates)
    grant = snapshot.grants.get(TS)
    available["_debon_review"] = "RECEIPTS_V1"
    checks = available.setdefault("_rating_checks", {})
    from app.services import fund_002112_authorized_nav as authorized
    from app.services import fund_rating_peer_frequency as frequency

    authorized.apply_existing(snapshot, scope, cutoff, days, available)
    if cutoff >= frequency.SINCE:
        # 只给原比较组核验任务增加分用途清单，不把 001728 冒充完整比较组，也不改旧批次。
        checks["peer_group"] = frequency.worklist(snapshot, scope, cutoff, days)
    for field, api, _ in PAIRS:
        try:
            _require(days, "CALENDAR_MISSING")
            _require(grant is not None, "NO_PERMISSION")
            checks[field] = _one(snapshot, grant, cutoff, days, api)
        except SourceIssue as exc:
            checks[field] = dict(status=str(exc), accepted=False)
        except (ValueError, RuntimeError, KeyError, TypeError, FileNotFoundError, AttributeError):
            checks[field] = dict(status="VERSION_REVIEW", accepted=False)


def acquire(reader, scope):
    """显式补收，复用原月评分页入口和去重键。任何新收材料仅供随后时刻核验。"""
    current = check_storage()
    owner = owner_id()
    _require(scope.fund_code == CODE and scope.owner_hash == digest(owner) and CODE in _holdings(owner, CODE)
             and stamp(SINCE) <= stamp(scope.cutoff) <= stamp(current)
             and datetime.fromisoformat(scope.cutoff).astimezone(ZONE).date() == current.date(), "WRONG_SCOPE")
    options = reader.rating_options(scope)
    plan = plan_rating(CODE, current.date(), **{k: v for k, v in options.items() if k != "dossier_ref"})
    _require(options.get("month_end") and "valuation_calendar" not in plan["missing"]
             and plan["as_of"] == options["month_end"] and _dates(options["sessions"]), "CALENDAR_MISSING")
    # 只取得本期未齐的原始接口，不以其他用途的旧查询占位。
    tasks = [p for p in PAIRS if p[0] in plan["missing"]]
    engine = get_engine()
    symbol, grant = _registration(engine, CODE)
    _require(symbol == CODE + ".OF" and grant and {"fund_div", "fund_manager"} <= grant.apis, "NO_PERMISSION")
    until = monotonic() + 45

    def guard():
        _require(monotonic() < until and owner_id() == owner and now().date() == current.date(), "CONTEXT_CHANGED")

    ROOT.mkdir(parents=True, exist_ok=True)
    with file_write_lock(ROOT / "002112-review.lock", timeout_error="BUSY"):
        result = collect(ROOT, current, plan, tasks, guard, now)
    check_storage()
    _require(owner_id() == owner and CODE in _holdings(owner, CODE), "WRONG_SCOPE")
    return result
