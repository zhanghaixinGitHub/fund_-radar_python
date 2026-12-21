"""002112 C 类本月授权后的三年净值原件。仅补一次单页，不向业务库写入。"""

from datetime import date, datetime
from decimal import ROUND_HALF_UP, Decimal, localcontext
from time import monotonic

from app.integrations.tushare import TushareIntegrationError, _to_fund_nav
from app.services import fund_002112_peer_trial as peer
from app.services.direction_1d_protocol import ZONE, digest
from app.services.fund_exposure_common import now, read, save
from app.services.fund_f03_nav import _snapshot
from app.services.fund_f03_nav_source import FIELDS, TS, Pages, SourceIssue, _ts_rows
from app.services.fund_ready_account import _session
from app.services.material_file_access import file_write_lock
from app.services.simulation_recovery import check_storage
from app.services.tushare_fund_sync import TushareFundSyncService

CODE, SYMBOL, API = peer.CODE, "002112.OF", "fund_nav"
SINCE = datetime(2026, 12, 19, 9, 55, tzinfo=ZONE)
QUERY = dict(ts_code=SYMBOL, start_date=peer.START.replace("-", ""), end_date=peer.END.replace("-", ""))
ERRORS = (ValueError, TypeError, LookupError, AttributeError, ArithmeticError, RuntimeError, FileNotFoundError,
          TushareIntegrationError)


def _context(at):
    grant, group, days = peer._context(at)
    binding = dict(group, field="nav", symbol=SYMBOL, fields=digest(FIELDS[API]), start=peer.START,
                   source=TS, api=API, purpose="RATING", share_class="C", query=digest(QUERY))
    return grant, binding, days


def _paths(binding):
    key = digest(binding)
    return tuple(peer.ROOT / ("002112-nav-" + label + "-" + key + ".json") for label in ("start", "attempt", "seal"))


def _fetch(pages):
    records = _ts_rows(pages, API, QUERY, limit=1000)
    peer._check(len(pages.receipts) == 1 and records, "INCOMPLETE_PAGE")
    table = {}
    for r in records:
        row = _to_fund_nav(r)
        d = str(row.nav_date)
        peer._check(row.ts_code == SYMBOL and peer.START <= d <= peer.END and d not in table, "DATE_OR_SYMBOL")
        peer._check(all(v is not None and v.is_finite() and v > 0 for v in (row.unit_nav, row.accumulated_nav)),
                    "INVALID_NAV")
        table[d] = row
    proof = {k: pages.receipts[0][k] for k in ("api", "received_at", "sha256", "receipt_sha256", "request_sha256")}
    return table, proof


def _verify(grant, binding):
    peer._check(peer._owner() == binding["owner_hash"]
                and peer._current_grant(peer.get_engine(), grant, API), "GRANT_OR_OWNER_CHANGED")


def _load(at, *, snapshot=None, scope=None):
    grant, binding, days = _context(at)
    if scope is not None:
        peer._check(scope.fund_code == CODE and scope.owner_hash == binding["owner_hash"]
                    and datetime.fromisoformat(scope.cutoff) == at, "WRONG_SCOPE")
    first, attempt, seal = _paths(binding)
    peer._check(all(p.is_file() for p in (first, attempt, seal)), "NOT_COLLECTED")
    head, sent, body = read(first), read(attempt), read(seal)
    start, requested, checked = (datetime.fromisoformat(s) for s in
                                 (head["started_at"], sent["requested_at"], body["checked_at"]))
    peer._check(head["binding"] == binding and sent["anchor"] == digest(head) and body["attempt"] == digest(sent)
                and grant.verified <= start <= requested <= checked <= at <= now(), "SCOPE_OR_TIME")
    pages = Pages(peer.ROOT, start, {TS: grant}, peer._no_network, lambda: None)
    table, proof = _fetch(pages)
    peer._check(proof == body["proof"] and requested <= datetime.fromisoformat(proof["received_at"]) <= checked,
                "PROOF_OR_TIME")
    if snapshot is None:
        with _session() as session:
            snapshot = _snapshot(session, CODE, date.fromisoformat(peer.START), date.fromisoformat(peer.END))
    peer._check(snapshot.symbol == SYMBOL and snapshot.grants.get(TS) == grant, "SHARE_OR_GRANT_CHANGED")
    selected, conflicts = _eligible(table, days, snapshot, at)
    _verify(grant, binding)
    evidence = dict(receipt=digest(body), raw=proof["sha256"], request=proof["request_sha256"],
                    received_at=proof["received_at"], checked_at=body["checked_at"], grant=grant.fingerprint,
                    calendar=binding["calendar"], dossier=binding["dossier"])
    return days, table, selected, conflicts, evidence


def _eligible(table, days, snapshot, at):
    # 授权前的旧记录只作冲突提示。可用日期必须逐个来自新收原件。
    available = {d for d in days if d in table and table[d].ann_date
                 and table[d].nav_date <= table[d].ann_date < at.astimezone(ZONE).date()}
    conflicts = set()
    for row, source in snapshot.navs:
        d = str(row.nav_date)
        if d not in available or max(row.updated_at, row.created_at) > at:
            continue
        fresh = table[d]
        if (fresh.unit_nav != row.unit_nav or (row.accumulated_nav is not None
                                               and fresh.accumulated_nav != row.accumulated_nav)
                or (source == TS and row.adjusted_nav is not None and fresh.adjusted_nav != row.adjusted_nav)):
            conflicts.add(d)
    return sorted(available - conflicts), sorted(conflicts)


def _fixed(value):
    return format(value.quantize(Decimal("0.00000001"), rounding=ROUND_HALF_UP), "f")


def _returns(table, endpoints, symbol, at):
    values = {}
    for d in endpoints:
        item = table.get(d)
        peer._check(item and item.ts_code == symbol and str(item.nav_date) == d and item.ann_date
                    and item.nav_date <= item.ann_date < at.astimezone(ZONE).date()
                    and item.adjusted_nav and item.adjusted_nav.is_finite() and item.adjusted_nav > 0,
                    "UNVERIFIED_ENDPOINT")
        values[d] = item.adjusted_nav
    start, year, end = endpoints
    with localcontext() as ctx:
        ctx.prec = 42
        return dict(levels={d: str(v) for d, v in values.items()},
                    one_year_pct=_fixed((values[end] / values[year] - 1) * 100),
                    three_year_pct=_fixed((values[end] / values[start] - 1) * 100))


def _metrics(table, days, at):
    # 复权值直接取自本次授权页，不从空分红表或累计净值差额推算。回撤只用本基金连续实点。
    months = list({d[:7]: d for d in days}.values())
    peer._check(len(months) == 37 and days == sorted(set(days)), "CALENDAR")
    endpoints = [months[0], months[-13], months[-1]]
    own = _returns(table, endpoints, SYMBOL, at)
    with localcontext() as ctx:
        ctx.prec = 42
        peak = days[0]
        loss = deviation = Decimal(0)
        top = trough = None
        for a, b in zip(days, days[1:], strict=False):
            row, previous = table[b], table[a]
            value = row.adjusted_nav
            peer._check(value and value.is_finite() and value > 0, "INVALID_ADJUSTED_NAV")
            if value > table[peak].adjusted_nav:
                peak = b
            decline = 1 - value / table[peak].adjusted_nav
            if decline > loss:
                loss, top, trough = decline, peak, b
            deviation = max(deviation, abs(value / previous.adjusted_nav - row.unit_nav / previous.unit_nav))
        own.update(max_drawdown_pct=_fixed(loss * 100), peak=top, trough=trough,
                   max_daily_difference_bps=_fixed(deviation * 10000))
    return dict(status="OBSERVED", purpose="INDEPENDENT_METRICS_ONLY", basis="fund_nav.adj_nav",
                endpoints=endpoints, cumulative=True, subject=own, cohort_score=False,
                dividend_confirmed=False, published=False)


def _summary(days, table, selected, conflicts, evidence, *, at=None, scope=None, snapshot=None):
    result = dict(fund_code=CODE, source=TS, symbol=SYMBOL, purpose="RATING", as_of=peer.END, evidence=evidence,
                status="CHECKED" if days == selected else "CONFLICT" if conflicts else "INCOMPLETE_NAV",
                expected=len(days), observed=len(selected), missing=len(days) - len(selected), conflicts=conflicts,
                raw_rows=len(table), off_calendar=sorted(set(table) - set(days)), dates_hash=digest(selected),
                network_requests=0, production_writes=0, published=False, event_coverage=False)
    if at is not None and days == selected:
        from app.services.fund_rating_peer_frequency import _originals

        try:
            metrics = result["metrics"] = _metrics(table, days, at)
        except (SourceIssue, *ERRORS):
            result["metrics"] = dict(status="ADJUSTED_NAV_REVIEW")
            return result
        try:
            peer_days, other, proof = _originals(at, scope, snapshot)
            peer._check(peer_days == days, "CALENDAR")
            metrics["peer"] = dict(code=peer.PEER, receipt=proof["proof"],
                                   **_returns(other, metrics["endpoints"], peer.SYMBOL, at))
        except (SourceIssue, *ERRORS):
            metrics["peer"] = dict(code=peer.PEER, status="ENDPOINT_REVIEW")
    return result


def review(at):
    """只读重放既有回执。禁止重新签署、回填旧轮或未授权时复用库内净值。"""
    try:
        return _summary(*_load(at), at=at)
    except (SourceIssue, *ERRORS) as exc:
        return dict(fund_code=CODE, status=str(exc) if isinstance(exc, SourceIssue) else "INPUT_REVIEW",
                    observed=None, network_requests=0, production_writes=0, published=False)


def apply_existing(snapshot, scope, cutoff, dates, available):
    """只解除新原件已逐日覆盖的旧授权待办。本轮分红、冲突和其它用途各自保留。"""
    if cutoff < SINCE or scope.fund_code != CODE:
        return
    checks = available.setdefault("_rating_checks", {})
    try:
        peer._check(snapshot.grants.get(TS) and API in snapshot.grants[TS].apis, "NO_PERMISSION")
        loaded = _load(cutoff, snapshot=snapshot, scope=scope)
        days, _, selected, conflicts, _ = loaded
        peer._check(days == dates, "CALENDAR_CHANGED")
        review = _summary(*loaded, at=cutoff, scope=scope, snapshot=snapshot)
        held = available.get("_observations", {})
        previous = held.get("nav")
        accepted = set(selected)
        if previous:
            if previous["reason"] == "HISTORICAL_GRANT_PENDING":
                pending = sorted(set(previous["dates"]) - accepted)
                if pending:
                    held["nav"] = dict(previous, dates=pending)
                else:
                    del held["nav"]
            else:
                accepted.difference_update(previous["dates"])
        available["nav"] = sorted((set(available.get("nav", ())) | accepted) - set(conflicts))
        checks["nav"] = review
    except (SourceIssue, *ERRORS) as exc:
        checks["nav"] = dict(status=str(exc) if isinstance(exc, SourceIssue) else "INPUT_REVIEW", accepted=False)


def acquire():
    """限单一账号、份额、评级月份和一次实际请求。中断后只允许从已保存的同版原件续签。"""
    at = check_storage()
    grant, binding, days = _context(at)
    first, attempt, seal = _paths(binding)
    deadline, requests = monotonic() + 45, 0

    def guard():
        peer._check(monotonic() < deadline and str(peer.last_completed_month(now().date())) == peer.END,
                    "LIMIT_OR_MONTH")

    with file_write_lock(peer.ROOT / "002112-authorized-nav.lock", timeout_error="NAV_BUSY"):
        guard()
        peer._check(first.is_file() or not (attempt.is_file() or seal.is_file()), "MISSING_ANCHOR")
        if not first.is_file():
            save(first, dict(binding=binding, started_at=now().isoformat()), share_materials=False)
        head = read(first)
        start = datetime.fromisoformat(head["started_at"])
        peer._check(head["binding"] == binding and grant.verified <= start <= now(), "SCOPE_OR_GRANT")
        if not seal.is_file():
            def send(g, api, params):
                def before():
                    nonlocal requests
                    peer._check(not attempt.exists() and not requests and g == grant and api == API
                                and params == dict(QUERY, limit="1000", offset="0"), "REQUEST_LIMIT")
                    _verify(grant, binding)
                    guard()
                    save(attempt, dict(anchor=digest(head), requested_at=now().isoformat()), share_materials=False)
                    requests += 1

                peer._check(not attempt.exists(), "REQUEST_ALREADY_ATTEMPTED")
                client = TushareFundSyncService()
                try:
                    return client.read_market_page(api, params, rate=min(45, g.rate), before_request=before)
                finally:
                    client.close()

            table, proof = _fetch(Pages(peer.ROOT, start, {TS: grant}, send, guard))
            sent = read(attempt)
            peer._check(sent["anchor"] == digest(head) and start <= datetime.fromisoformat(sent["requested_at"])
                        <= datetime.fromisoformat(proof["received_at"]) <= now(), "RECEIPT_TIME")
            _verify(grant, binding)
            check_storage()
            guard()
            save(seal, dict(attempt=digest(sent), checked_at=now().isoformat(), proof=proof), share_materials=False)
        result = _summary(*_load(now()))
    check_storage()
    return dict(result, network_requests=requests)
