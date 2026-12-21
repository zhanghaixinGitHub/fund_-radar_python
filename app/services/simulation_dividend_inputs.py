"""模拟账户区间复核的两个输入。只核查原件与账本是否相符，不签发分红结论。"""

import json
import re
from datetime import date, datetime

from app.services.direction_1d_protocol import ZONE, digest
from app.services.fund_exposure_common import PROJECT, now
from app.services.fund_f03_nav_source import TS, Pages, SourceIssue, Transport, fetch_dividends, fetch_nav
from app.services.simulation_recovery import _slot

RECEIPTS = PROJECT / ".local-runs" / "simulation-recovery" / "market-receipts"


def _unique(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise SourceIssue("DUPLICATE_JSON_FIELD")
        result[key] = value
    return result


class _CompletePages(Pages):
    """空表必须明确标记末页。部分有记录的实样 count 也为 0，不能用该字段推断为空。"""

    def get(self, source, api, params):
        raw = super().get(source, api, params)
        try:
            body = json.loads(raw, object_pairs_hook=_unique)
        except ValueError as error:
            raise SourceIssue("FORMAT_CHANGED") from error
        # 原通道继续区分无权限、限流、格式变更等错误。
        if isinstance(body, dict) and body.get("code") == 0:
            data = body.get("data")
            if not isinstance(data, dict) or type(data.get("has_more")) is not bool:
                raise SourceIssue("PAGINATION_UNVERIFIED")
            if ("total_count" in data and (type(data["total_count"]) is not int
                    or data.get("total", data["total_count"]) != data["total_count"])):
                raise SourceIssue("TOTAL_CHANGED")
            if api == "fund_div" and data["has_more"]:
                raise SourceIssue("DIVIDEND_NOT_EMPTY_OR_TRUNCATED")
            if api == "fund_nav" and params["offset"] != "0" and not data.get("items"):
                raise SourceIssue("TRUNCATED")
        return raw


def _nav_values(row):
    # 以实际字段逐值比对。历史口径下净资产等非分配字段的变化不能替代分配证据。
    return (row.fund_code, row.nav_date, row.ann_date, row.unit_nav, row.accumulated_nav,
            row.adjusted_nav, row.accumulated_dividend)


def _check_nav(row, as_of):
    if row.ann_date is None or not row.nav_date <= row.ann_date <= as_of:
        raise SourceIssue("NAV_PUBLICATION_UNVERIFIED")
    values = (row.unit_nav, row.accumulated_nav, row.adjusted_nav)
    if any(v is None or not v.is_finite() or v <= 0 for v in values) or len(set(values)) != 1:
        raise SourceIssue("NAV_ADJUSTMENT_UNRESOLVED")
    value = row.accumulated_dividend
    if value is not None and (not value.is_finite() or value != 0):
        raise SourceIssue("ACCUMULATED_DIVIDEND_UNRESOLVED")


def _check_grant(transport, grant):
    if isinstance(transport, Transport) and (transport.verify_grant is None or any(
            transport.verify_grant(grant, api) is not True for api in ("fund_nav", "fund_div"))):
        raise SourceIssue("GRANT_CHANGED")


def verify_inputs(code: str, start: date, end: date, at: datetime, *, grant, transport, budget, stored) -> dict:
    """仅接受上层已核实登记的 .OF 份额。交易日历、订单日期和独立反查由上层另验。"""
    budget()
    if not isinstance(code, str) or not re.fullmatch("[0-9]{6}", code):
        raise SourceIssue("INVALID_FUND_CODE")
    current = now()
    if (not isinstance(at, datetime) or at.utcoffset() is None or at > current
            or at.astimezone(ZONE).date() != current.astimezone(ZONE).date()
            or type(start) is not date or type(end) is not date or not start <= end <= at.astimezone(ZONE).date()):
        raise SourceIssue("INVALID_VERIFICATION_WINDOW")
    if (not grant or grant.source != TS or not {"fund_nav", "fund_div"} <= grant.apis
            or grant.verified.utcoffset() is None or grant.verified > at or not grant.fingerprint):
        raise SourceIssue("NO_PERMISSION")
    stored = tuple(stored)
    if not stored:
        raise SourceIssue("NAV_BASELINE_MISSING")
    last = None
    for row in stored:
        if (row.fund_code != code or not start <= row.nav_date <= end
                or (last is not None and row.nav_date <= last)):
            raise SourceIssue("NAV_BASELINE_SCOPE_INVALID")
        last = row.nav_date
    symbol = code + ".OF"
    # 同一时段共享同份额、同窗口、同授权和字段版本的请求。收件时间始终读原回执。
    slot = datetime.fromisoformat(_slot(at))
    _check_grant(transport, grant)

    def download(current_grant, api, params):
        # 缓存中只有净值前半组时，不能用重试时的新页接到旧页上。下一时段重新完整核查。
        if api == "fund_nav" and params["offset"] != "0" and pages.receipts[-1]["reused"]:
            raise SourceIssue("INCOMPLETE_NAV_PAGE_GROUP")
        return transport(current_grant, api, params)

    pages = _CompletePages(RECEIPTS, slot, {TS: grant}, download, budget)
    events, count = fetch_dividends(pages, symbol)
    if events or count:
        raise SourceIssue("DIVIDEND_EVENTS_PRESENT")
    rows = fetch_nav(pages, TS, symbol, start, end)
    budget()
    _check_grant(transport, grant)
    if len(stored) != len(rows):
        raise SourceIssue("NAV_DATE_MISMATCH")
    received = [datetime.fromisoformat(p["received_at"]) for p in pages.receipts]
    if min(received) < slot or max(received).astimezone(ZONE).date() != slot.date():
        raise SourceIssue("INPUT_RECEIPT_OUTSIDE_DAY")
    as_of = min(r.astimezone(ZONE).date() for r in received)
    for row, original in zip(rows, stored, strict=True):
        _check_nav(row, as_of)
        if _nav_values(row) != _nav_values(original):
            raise SourceIssue("NAV_BASELINE_MISMATCH")
    absent = sum(row.accumulated_dividend is None for row in rows)
    return dict(
        fund_code=code, symbol=symbol, start=str(start), end=str(end), slot=slot.isoformat(),
        grant_fingerprint=grant.fingerprint, pages=[p["request_sha256"] for p in pages.receipts],
        received_at=max(received).astimezone(ZONE).isoformat(),
        dividend_received_at=pages.receipts[0]["received_at"],
        network_requests=sum(not p["reused"] for p in pages.receipts),
        nav_rows=len(rows), dates=[str(row.nav_date) for row in rows], nav_hash=digest([_nav_values(r) for r in rows]),
        accumulated_dividend_nulls=absent, accumulated_dividend_explicit_zeros=len(rows) - absent,
        dividend_rows=0, has_more=False, purpose="SIMULATION_INPUT_ONLY",
    )
