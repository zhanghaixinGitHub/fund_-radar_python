"""002112 试跑前的行情与合同分段复核。只读本机原件，不发起采集或预测。"""

import json
from datetime import date, datetime, time, timedelta
from hashlib import sha256

from app.commands.fund_ready_sources import SYMBOLS
from app.services.direction_1d_protocol import ZONE, calendar, digest
from app.services.fund_evidence_index import stamp
from app.services.fund_evidence_quotes import CSI_KEY, provider_symbol
from app.services.fund_exposure_common import PROJECT, now, read
from app.services.fund_f03_sources import Unavailable, _reason
from app.services.fund_rating_period import last_completed_month
from app.services.fund_ready_account import _holdings, _session
from app.services.fund_ready_index_precision import owner_id
from app.services.fund_ready_index_window import ERRORS
from app.services.fund_ready_sources import ReadySources
from app.services.fund_ready_sources_receipts import (
    check,
    permission,
    reference,
    request,
    required_session,
)
from app.services.fund_stage4_rating_access import _existing

CODE = "002112"
LEVELS = ("2026-11-27", "2026-11-30")
DOCUMENT = PROJECT / ".local-runs/daily-recovery/reports/2026-12-17/stage3-review.json"
PIN = "ce58615fb5232dda73408c2b8ed606ebff15c94ee45f69d9aafd322fe001baab"
NOTICE = "https://paper.cnstock.com/html/2026-10/31/content_2284965.htm"
BOND_RULES = "https://indices.chinabond.com.cn/cbweb-mn/indices/single_index_query?locale=zh_CN"


def _no_request():
    raise AssertionError("READ_ONLY_NO_REQUEST")


def _terms():
    raw = DOCUMENT.read_bytes()
    check(sha256(raw).hexdigest() == PIN, "VERSION_CHANGED")
    data = json.loads(raw)
    check(data.pop("content_hash") == digest(data), "VERSION_CHANGED")
    terms = data["terms"]
    old = terms["contracts"][CODE]
    bond = old["bond"]
    days = [str(d) for d in calendar()[0] if "2023-11-30" <= str(d) <= LEVELS[0]]
    check(old["original"]["term_found"] and old["effective"] == LEVELS[1]
          and old["weights_pct"] == {CSI_KEY: 85, "CBA00203": 15} and old["levels_required"] == list(LEVELS)
          and old["term_deposit_after_tax"]["dates_hash"] == digest(days) and len(days) == 725
          and bond["field"] == "CLOSE:CBA00203" and bond["metric"] == "QJZS_00"
          and bond["official_mapping_verified"] is False and len(set(bond["identities"])) == 2
          and bond["written_permission_verified"] is False and not terms["pbc"]["production_usable"], "WRONG_BASIS")
    return old, days, terms["proofs"]["cash_rate"]


def _read(source, owner_hash, at, symbol, period, *, close_cutoff=None):
    """收盘和历史原始点位共用解析器。不同用途仍须分别验权和查变。"""
    row = dict(status="MISSING", observed=False, eligible=False, period=period,
               provider_symbol=provider_symbol(symbol))
    try:
        if close_cutoff is not None:
            relation = reference(CODE, symbol)
            check(period >= relation["valid_from"] and stamp(at) >= relation["disclosed"], "WRONG_BASIS")
        grant = permission(source.conn, at)
        found = source.cached(symbol, period, cutoff=at)
        if found is None:
            return row
        item = found[1]
        locator = digest(item)
        q = request(symbol, period)
        # 不给缺失首收绑定的单份历史文件补签，确保绑定的是当前登记与对应原件。
        pointer = read(source.proofs.path("first", digest(q)))
        check(pointer == dict(grant=grant["version"], locator=locator), "UNBOUND_RECEIPT")
        check(all(item[k] == v for k, v in q.items()), "WRONG_BASIS")
        seen = datetime.fromisoformat(item["received_at"])
        check(seen <= at and grant["valid_from"] <= stamp(seen), "LATE")
        if close_cutoff is not None:
            start = datetime.combine(date.fromisoformat(period), time(17), ZONE)
            check(start <= seen < close_cutoff, "LATE")
        row.update(status="OBSERVED", observed=True, receipt=locator, original=item["sha256"],
                   received_at=item["received_at"], grant=grant["version"])
        if symbol == CSI_KEY:
            purpose = "PREDICTION" if close_cutoff is not None else "RATING"
            review = source.precision(item, at, owner_hash=owner_hash, purpose=purpose)
            row["precision"] = review
            if review["status"] != "MATCH":
                row.update(status="PRECISION_REVIEW", reason=review["status"])
                return row
        row["eligible"] = True
    except ERRORS as exc:
        row.update(status="REVIEW_REQUIRED", reason=_reason(exc))
    return row


def _benchmark(session, source, owner_hash, at):
    from app.services.fund_evidence_index import Scope

    month = str(last_completed_month(at.date()))
    if month != LEVELS[-1]:
        return dict(status="MONTH_CHANGED", as_of=month, ready=False)
    old, days, rate = _terms()
    scope = Scope(owner_hash, CODE, "preflight-002112-sources", at.isoformat())
    # 原表的一年期挂牌利率未经计息、税后和节假日规则核实，不能推成 725 日序列。
    try:
        registration = _existing(session, scope, "term_deposit_after_tax", days, at, {})
    except ERRORS as exc:
        registration = dict(status=_reason(exc))
    levels = {d: _read(source, owner_hash, at, CSI_KEY, d) for d in LEVELS}
    return dict(status="REVIEW_REQUIRED", ready=False, as_of=month, notice=NOTICE, terms_sha256=PIN,
                contract=old["original"]["sha256"], weights_pct=old["weights_pct"], effective=old["effective"],
                term_deposit_after_tax=dict(**old["term_deposit_after_tax"], registration=registration,
                                            rate_reference=rate, eligible_days=0, first_day_linkage_verified=False),
                equity_index=dict(rows=levels, price_points=sum(v["observed"] for v in levels.values()),
                                  eligible=sum(v["eligible"] for v in levels.values())),
                bond_index=dict(status="IDENTITY_AND_PERMISSION_PENDING", code="CBA00203", metric="QJZS_00",
                                mapping_verified=False, written_permission_verified=False, eligible=0,
                                identifiers=old["bond"]["identities"], terms=BOND_RULES))


def review(at, period):
    """按实际观察时间和下一计划时刻复核。历史月评缺口与本次收盘缺口分别列明。"""
    check(isinstance(at, datetime) and at.tzinfo is not None and at <= now(), "LATE")
    at = at.astimezone(ZONE)
    due = datetime.combine(at.date() + timedelta(days=at.time() >= time(0, 30)), time(0, 30), ZONE)
    check(period == required_session(due), "WRONG_BASIS")
    owner = owner_id()
    positive = CODE in _holdings(owner, CODE)
    symbols = SYMBOLS[CODE]
    result = dict(fund_code=CODE, period=period, cutoff=due.isoformat(), checked_at=at.isoformat(),
                  positive=positive, expected=len(symbols), observed=0, eligible=0, rows={}, benchmark={},
                  blocking=[], review=[], network_requests=0, production_writes=0, dispatch_requested=False)
    if not positive:
        return dict(result, status="NO_POSITIVE_POSITION", blocking=["NO_POSITIVE_POSITION"])
    # 周末重复使用上一交易日的收盘原件时，首收窗口仍为当时的次日 00:30。
    cutoff = datetime.combine(date.fromisoformat(period) + timedelta(days=1), time(0, 30), ZONE)
    result["receipt_cutoff"] = cutoff.isoformat()
    closed = period <= required_session(at)
    with _session() as session:
        source = ReadySources(session.connection(), budget=_no_request)
        if closed:
            rows = {s: _read(source, digest(owner), at, s, period, close_cutoff=cutoff) for s in symbols}
            result.update(rows=rows, observed=sum(row["observed"] for row in rows.values()),
                          eligible=sum(row["eligible"] for row in rows.values()))
            seen = [r for r in rows.values() if r["observed"]]
            if len({r["receipt"] for r in seen}) != len(seen) or len({r["grant"] for r in seen}) > 1:
                raise Unavailable("VERSION_CHANGED")
            if result["observed"] != len(symbols):
                result["blocking"].append("INDEX_RECEIPTS")
            if rows[CSI_KEY]["observed"] and not rows[CSI_KEY]["eligible"]:
                result["blocking"].append("CSI_PRECISION_OR_RIGHTS")
            if result["eligible"] < result["observed"] and "CSI_PRECISION_OR_RIGHTS" not in result["blocking"]:
                result["blocking"].append("INDEX_REVIEW")
        else:
            result["blocking"].append("WAIT_FOR_CLOSE")
        result["benchmark"] = _benchmark(session, source, digest(owner), at)
        check(source.provider is None, "UNEXPECTED_REQUEST")
    if result["benchmark"]["status"] == "MONTH_CHANGED":
        result["blocking"].append("NEW_MONTH_REVIEW")
    else:
        result["review"].extend(["TERM_DEPOSIT_TAX_AND_ACCRUAL", "BOND_IDENTITY_AND_GRANT", "CUTOVER_LINKAGE"])
        if result["benchmark"]["equity_index"]["eligible"] != len(LEVELS):
            result["review"].append("HISTORICAL_CSI_PRECISION")
    check(owner_id() == owner and CODE in _holdings(owner, CODE), "DENIED")
    result["status"] = "DEFER" if result["blocking"] else "READY_FOR_BATCH_RECHECK"
    return result
