"""只核查 002112 冻结名单中 001728 的日净值缺口，不扩大名单、不填充缺日。"""

from datetime import date, datetime
from time import monotonic

from sqlalchemy import select

from app.db.session import get_engine
from app.integrations.tushare import TushareIntegrationError, _to_fund_basic, _to_fund_nav
from app.models.fund import SourceRegistry
from app.services.direction_1d_protocol import ZONE, calendar, digest
from app.services.fund_exposure_common import PROJECT, now, read, save
from app.services.fund_f03_nav import _current_grant, _grant
from app.services.fund_f03_nav_source import FIELDS, TS, Pages, SourceIssue, _ts_rows
from app.services.fund_rating_period import last_completed_month
from app.services.fund_ready_account import _holdings, _session
from app.services.fund_ready_account_rating import dossier
from app.services.fund_ready_index_precision import owner_id
from app.services.material_file_access import file_write_lock
from app.services.simulation_recovery import check_storage
from app.services.tushare_fund_sync import TushareFundSyncService

CODE, PEER, SYMBOL = "002112", "001728", "001728.OF"
START, END = "2023-11-30", "2026-11-30"
OLD_ENDS = ["2024-01-31", "2024-07-31", "2024-10-31", "2025-07-31"]
ORIGINAL = "e43ecd0461cc009a6b5120c3c36014970f77a412455e5d376d79bfe69540bbb7"
ROOT = PROJECT / ".local-runs/f03-nav-receipts"
APIS = ("fund_basic", "fund_nav")


def _check(value, reason):
    if not value:
        raise SourceIssue(reason)


def _owner():
    owner = owner_id()
    _check(CODE in _holdings(owner, CODE), "NO_POSITIVE_POSITION")
    return digest(owner)


def _context(at):
    _check(at.tzinfo and at <= now() and str(last_completed_month(at.astimezone(ZONE).date())) == END, "WRONG_MONTH")
    ref, stored = dossier(CODE, at)
    _check(ref and ref["sha256"] == ORIGINAL and stored["as_of"] == END, "WRONG_DOSSIER")
    inputs = stored["bundle"]["active_r5_partial_calculation"]["inputs"]
    issues = inputs["missing_dimensions"]
    _check(inputs["fund_code"] == CODE and inputs["share_class"] == "C" and inputs["as_of_date"] == END
           and all(s in issues["risk"] for s in (PEER, "726", "212"))
           and all(s in issues["stability"] for s in (PEER, *OLD_ENDS)), "WRONG_PEER")
    days = [str(d) for d in calendar()[0] if START <= str(d) <= END]
    _check(len(days) == 726 and days[0] == START and days[-1] == END and days == sorted(set(days)), "CALENDAR")
    with _session() as session:
        grant = _grant(session.scalar(select(SourceRegistry).where(SourceRegistry.source_code == TS)))
    _check(grant and set(APIS) <= grant.apis and grant.verified <= at, "NO_PERMISSION")
    binding = dict(owner_hash=_owner(), fund_code=CODE, as_of=END, dossier=ORIGINAL, purpose="RATING",
                   field="nav:" + PEER, symbol=SYMBOL, grant=grant.fingerprint, calendar=digest(days),
                   fields=digest({api: FIELDS[api] for api in APIS}))
    return grant, binding, days


def _paths(binding):
    key = digest(binding)
    return ROOT / ("002112-peer-start-" + key + ".json"), ROOT / ("002112-peer-coverage-" + key + ".json")


def _fetch(pages):
    catalog = _ts_rows(pages, "fund_basic", dict(ts_code=SYMBOL), limit=2)
    _check(len(catalog) == 1, "AMBIGUOUS_PROFILE")
    entry = _to_fund_basic(catalog[0])
    _check(entry.ts_code == SYMBOL and entry.market == "O" and entry.status == "L"
           and entry.management and "银华" in entry.management and "银华" in entry.name and "战略新兴" in entry.name
           and entry.found_date and entry.found_date <= date.fromisoformat(START), "WRONG_FUND")
    records = _ts_rows(pages, "fund_nav", dict(ts_code=SYMBOL, start_date=START.replace("-", ""),
                                               end_date=END.replace("-", "")), limit=1000)
    table = {}
    for raw in records:
        row = _to_fund_nav(raw)
        key = str(row.nav_date)
        _check(row.ts_code == SYMBOL and START <= key <= END and key not in table, "DATE_OR_SYMBOL")
        _check(row.unit_nav.is_finite() and row.unit_nav > 0, "NAV_INVALID")
        table[key] = row
    _check(len(pages.receipts) == 2, "PAGINATION_REVIEW")
    proofs = [{k: r[k] for k in ("api", "received_at", "receipt_sha256", "request_sha256", "sha256")}
              for r in pages.receipts]
    return table, proofs


def _summary(table, days, at):
    # 季末休市报告点与前后日期均不能补齐缺失的估值日。公告当日未知时分不予计入。
    visible = {d for d, row in table.items() if row.ann_date and row.nav_date <= row.ann_date < at.date()}
    seen = sorted(set(days) & visible)
    gaps = sorted(set(days) - visible)
    ends = sorted({d[:7]: d for d in days}.values())
    _check(len(ends) == 37 and set(OLD_ENDS) <= set(ends), "MONTH_END_CALENDAR")
    missing = sorted(set(ends) - visible)
    dates_without_proof = sorted(set(days).intersection(table) - visible)
    return dict(expected=len(days), observed=len(seen), missing=len(gaps), missing_hash=digest(gaps),
                month_ends=len(ends), observed_month_ends=len(ends) - len(missing), missing_month_ends=missing,
                off_calendar=sorted(set(table) - set(days)), unverified_dates=dates_without_proof,
                old_month_ends_recovered=sorted(set(OLD_ENDS) & visible), raw_rows=len(table),
                first=seen[0] if seen else None, last=seen[-1] if seen else None,
                status="INCOMPLETE_HISTORY" if gaps else "COVERAGE_REVIEW",
                days_vs_prior_count=len(seen) - 212, ready=False, interpolated=0)


def _no_network(*args):
    raise SourceIssue("MISSING_ORIGINAL")


def _review(grant, binding, days, at, *, with_table=False):
    first, seal = _paths(binding)
    _check(first.is_file() and seal.is_file(), "NOT_COLLECTED")
    head, body = read(first), read(seal)
    start = datetime.fromisoformat(head["started_at"])
    checked = datetime.fromisoformat(body["checked_at"])
    _check(head["binding"] == binding and body["anchor"] == digest(head)
           and grant.verified <= start <= checked <= at <= now(), "VERSION_OR_TIME")
    pages = Pages(ROOT, start, {TS: grant}, _no_network, lambda: None)
    table, proofs = _fetch(pages)
    _check(proofs == body["proofs"] and all(start <= datetime.fromisoformat(p["received_at"]) <= checked
                                             for p in proofs), "PROOF_CHANGED")
    result = _summary(table, days, at.astimezone(ZONE))
    _check(_owner() == binding["owner_hash"], "OWNER_CHANGED")
    _check(all(_current_grant(get_engine(), grant, api) for api in APIS), "GRANT_CHANGED")
    verified = dict(result, anchor=digest(head), proof=digest(body), checked_at=body["checked_at"],
                    receipts=proofs, original_start=START, original_end=END, dossier=ORIGINAL)
    # 同次核查的下游频率分析只在内存接收已验真的实点，不重新读取分页，也不写进原回执。
    return (verified, table) if with_table else verified


def review(at):
    """只读复查本月冻结包，原件或权限已变更时不报告旧覆盖率。"""
    base = dict(fund_code=CODE, peer=PEER, as_of=END, network_requests=0, production_writes=0,
                expected=None, observed=None, missing=None, month_ends=None, missing_month_ends=None,
                ready=False, recalculated=False, published=False)
    try:
        return {**base, **_review(*_context(at), at)}
    except SourceIssue as exc:
        return dict(base, status=str(exc))
    except (ValueError, TypeError, LookupError, ArithmeticError, RuntimeError, FileNotFoundError,
            TushareIntegrationError):
        return dict(base, status="INPUT_REVIEW")


def acquire():
    """显式收取单只同类的目录和一页历史。业务库、名单和原评分均不改动。"""
    start = check_storage()
    grant, binding, days = _context(start)
    first, seal = _paths(binding)
    requests = 0
    end = monotonic() + 45

    def guard():
        _check(monotonic() < end and str(last_completed_month(now().date())) == END, "LIMIT_OR_MONTH")

    def verify(api):
        guard()
        _check(api in APIS and _owner() == binding["owner_hash"] and _current_grant(get_engine(), grant, api),
               "BINDING_CHANGED")

    with file_write_lock(ROOT / "002112-peer.lock", timeout_error="PEER_BUSY"):
        _check(first.is_file() or not seal.is_file(), "MISSING_ANCHOR")
        if not first.is_file():
            save(first, dict(binding=binding, started_at=now().isoformat()), share_materials=False)
        head = read(first)
        instant = datetime.fromisoformat(head["started_at"])
        _check(head["binding"] == binding and grant.verified <= instant <= now(), "SCOPE_OR_GRANT")
        if not seal.is_file():
            client = TushareFundSyncService()

            def send(g, api, params):
                def before():
                    nonlocal requests
                    _check(requests < 2 and g == grant and params["ts_code"] == SYMBOL, "REQUEST_LIMIT")
                    verify(api)
                    requests += 1
                answer = client.read_market_page(api, params, rate=min(g.rate, 200), before_request=before)
                verify(api)
                return answer

            try:
                pages = Pages(ROOT, instant, {TS: grant}, send, guard)
                _, proofs = _fetch(pages)
            finally:
                client.close()
            _check(all(instant <= datetime.fromisoformat(p["received_at"]) <= now() for p in proofs), "RECEIPT_TIME")
            check_storage()
            save(seal, dict(anchor=digest(head), checked_at=now().isoformat(), proofs=proofs), share_materials=False)
        result = _review(grant, binding, days, now())
    check_storage()
    return dict(result, network_requests=requests, production_writes=0, fund_code=CODE, peer=PEER)
