"""逐页保留净值、分红响应。请求只记公开参数，重演只读同截点同授权的原件。"""

import json
import re
import time
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from hashlib import sha256

import httpx

from app.integrations import tushare_access
from app.integrations.dbfund_supplement import NAV_URL, client, fetch
from app.integrations.tushare import (
    TushareIntegrationError,
    _parse_response,
    _to_fund_dividend,
    _to_fund_nav,
)
from app.repositories.fund_sync import TUSHARE_SOURCE_CODE as TS
from app.services import fund_008888_eid as eid
from app.services.direction_1d_protocol import digest
from app.services.fund_exposure_common import ROOT, blob, now, read, save
from app.services.material_content import location_exists, source_bytes
from app.services.official_fund_nav import DBFUND_SOURCE_CODE as OFFICIAL
from app.services.official_fund_nav import OfficialNavResponseError, official_nav_pages
from app.services.tushare_fund_sync import (
    MARKET_PAGE_FIELDS,
    MarketNavIncrementalWindow,
    TushareFundSyncService,
    _normalize_market_dividend_records,
    _normalize_market_nav_incremental_records,
)

FIELDS = MARKET_PAGE_FIELDS
PAID_DISABLED = "PAID_API_DISABLED"


class SourceIssue(Exception):
    """仅表示有明确依据的来源问题。程序错误、证据损坏和预算到期须继续抛出。"""


@dataclass(frozen=True)
class Grant:
    source: str
    apis: frozenset[str]
    verified: datetime
    rate: int
    retention: int
    fingerprint: str


class Transport:
    def __init__(self, guard, *, verify_grant=None):
        self.guard = guard
        self.verify_grant = verify_grant
        self.service = None
        self.last_official = None

    def close(self):
        if self.service:
            self.service.close()

    def __call__(self, grant, api, params):
        try:
            def check_grant():
                self.guard()
                if self.verify_grant is not None and self.verify_grant(grant, api) is not True:
                    raise SourceIssue("GRANT_CHANGED")

            if grant.source == eid.SOURCE:
                if self.verify_grant is None:
                    raise SourceIssue("NO_PERMISSION")
                return eid.download(grant, api, params, check_grant)
            if grant.source == OFFICIAL:
                def before_request(_request):
                    if self.last_official is not None:
                        time.sleep(max(0, 60 / grant.rate - (time.monotonic() - self.last_official)))
                    check_grant()
                    self.last_official = time.monotonic()

                with client() as http:
                    # 官网下载器内部可能重试。等待后验证实际请求的权限，不占用数据库连接。
                    http.event_hooks["request"].append(before_request)
                    raw, receipt = fetch(http, NAV_URL, params=params, reuse=False)
                    check_grant()
                if sha256(raw).hexdigest() != receipt["sha256"]:
                    raise RuntimeError("OFFICIAL_NAV_RECEIPT_CHANGED")
                return raw, 200, datetime.fromisoformat(receipt["received_at"])
            if grant.source != TS or not tushare_access.is_free(api):
                raise SourceIssue(PAID_DISABLED)
            if self.service is None:
                self.service = TushareFundSyncService()
            result = self.service.read_market_page(api, params, rate=min(grant.rate, 200), before_request=check_grant)
            check_grant()
            return result
        except httpx.HTTPStatusError as error:
            raise SourceIssue(_http_status(error.response.status_code)) from error
        except (httpx.TransportError, TushareIntegrationError) as error:
            raise SourceIssue("TRANSPORT_FAILED") from error


def _http_status(status):
    return "DENIED" if status in (401, 403) else "RATE_LIMITED" if status == 429 else "HTTP_FAILED"


class Pages:
    """每个请求独立留存，原件由已有内容寻址仓库共用，不把请求头、账号或密钥写入回执。"""

    def __init__(self, root, cutoff, grants, transport, guard):
        self.root, self.cutoff, self.grants = root, cutoff, grants
        self.transport, self.guard = transport, guard
        self.receipts = []

    def _save_raw(self, raw):
        return blob(raw, "json")[0]

    def _read_raw(self, sha):
        return source_bytes(ROOT / "raw" / (sha + ".json"))

    def get(self, source, api, params):
        self.guard()
        grant = self.grants.get(source)
        if (not grant or grant.source != source or api not in grant.apis or grant.rate <= 0
                or grant.retention <= 0 or grant.verified.tzinfo is None or grant.verified > now()):
            raise SourceIssue("NO_PERMISSION")
        if source == eid.SOURCE and (grant.verified > self.cutoff or api not in eid.APIS):
            raise SourceIssue("NO_PERMISSION")
        query = {"source": source, "api": api, "params": params, "cutoff": self.cutoff.isoformat(),
                 "fields": FIELDS[api] if source == TS else eid.APIS[api] if source == eid.SOURCE else NAV_URL,
                 "authorization": grant.fingerprint}
        key = digest(query)
        path = self.root / (key + ".json")
        reused = location_exists(path)
        if not reused:
            # 仅拦新请求。相同授权、截点、参数的凭据仍按原流程核原件、哈希和保留期。
            if source == TS and not tushare_access.is_free(api):
                raise SourceIssue(PAID_DISABLED)
            raw, status, at = self.transport(grant, api, params)
            if at.tzinfo is None or not grant.verified <= at <= now():
                raise RuntimeError("NAV_RECEIPT_TIME_INVALID")
            sha = self._save_raw(raw)
            save(path, {"request": query, "sha256": sha, "http": status, "received_at": at.isoformat()})
        proof = read(path)
        if proof["request"] != query or not re.fullmatch("[a-f0-9]{64}", proof["sha256"]):
            raise RuntimeError("NAV_RECEIPT_MISMATCH")
        received = datetime.fromisoformat(proof["received_at"])
        if received.tzinfo is None or not grant.verified <= received <= now():
            raise RuntimeError("NAV_RECEIPT_TIME_INVALID")
        if received + timedelta(days=grant.retention) <= now():
            raise SourceIssue("RETENTION_EXPIRED")
        raw = self._read_raw(proof["sha256"])
        if sha256(raw).hexdigest() != proof["sha256"]:
            raise RuntimeError("NAV_RAW_CHANGED")
        self.receipts.append({"request_sha256": key, "receipt_sha256": digest(proof), "source": source,
                              "api": api, "params": params, "sha256": proof["sha256"], "http": proof["http"],
                              "received_at": proof["received_at"], "reused": reused,
                              "observed_by_cutoff": received <= self.cutoff})
        self.guard()
        if proof["http"] != 200:
            raise SourceIssue(_http_status(proof["http"]))
        return raw


def _ts_rows(pages, api, params, *, limit=100):
    """逐页验字段、总数与重复页。无尾页标志的整页继续请求，越界不取部分结果。"""
    seen, rows, total = set(), [], None
    for _ in range(20):
        args = {**params, "limit": str(limit), "offset": str(len(rows))}
        raw = pages.get(TS, api, args)
        try:
            body = json.loads(raw)
            if not isinstance(body, dict) or type(body.get("code")) is not int:
                raise SourceIssue("FORMAT_CHANGED")
            if body["code"] != 0:
                message = str(body.get("msg") or "")
                if re.search("权限|积分|未开通|无权|token|令牌", message, re.I):
                    raise SourceIssue("DENIED")
                if re.search("限流|频率|每分钟|访问次数", message):
                    raise SourceIssue("RATE_LIMITED")
                raise SourceIssue("PROVIDER_REJECTED")
            batch = _parse_response(api, body)
            data = body["data"]
            fields = data["fields"]
            if len(fields) != len(set(fields)) or not set(FIELDS[api].split(",")) <= set(fields):
                raise SourceIssue("FIELD_MISSING")
            more = data.get("has_more")
            if more is not None and type(more) is not bool:
                raise SourceIssue("PAGINATION_UNVERIFIED")
            count = data.get("total", data.get("total_count"))
            if count is not None and (type(count) is not int or count < 0 or count > 2000):
                raise SourceIssue("TRUNCATED")
            if rows and count != total:
                raise SourceIssue("TOTAL_CHANGED")
            total = count
            if len(batch) > limit or (more and not batch) or (batch and digest(batch) in seen):
                raise SourceIssue("TRUNCATED")
            seen.add(digest(batch))
            rows.extend(batch)
            if (more is False or not batch or (more is None and len(batch) < limit)):
                if total is not None and len(rows) != total:
                    raise SourceIssue("TRUNCATED")
                return tuple(rows)
        except (ValueError, TushareIntegrationError) as error:
            raise SourceIssue("FORMAT_CHANGED") from error
    raise SourceIssue("TRUNCATED")


def fetch_nav(pages, source, symbol, start, end):
    code = symbol.split(".")[0]
    if source == eid.SOURCE:
        return eid.fetch_nav(pages, symbol, start, end)
    if source == OFFICIAL:
        try:
            return official_nav_pages(code, start, end, lambda args: pages.get(OFFICIAL, "fund_nav", args))
        except OfficialNavResponseError as error:
            reason = "TRUNCATED" if str(error) == "OFFICIAL_NAV_INCOMPLETE" else "FORMAT_CHANGED"
            if str(error) == "EXPOSURE_OFFICIAL_NAV_SCOPE_INVALID":
                reason = "WRONG_SHARE_OR_DAY"
            raise SourceIssue(reason) from error
    params = {"ts_code": symbol, "start_date": start.strftime("%Y%m%d"), "end_date": end.strftime("%Y%m%d")}
    rows = _ts_rows(pages, "fund_nav", params)
    try:
        values = tuple(_to_fund_nav(row) for row in rows)
        if any(v.ts_code != symbol or not start <= v.nav_date <= end for v in values):
            raise SourceIssue("WRONG_SHARE_OR_DAY")
        if any(not v.unit_nav.is_finite() or v.unit_nav <= 0 or v.accumulated_nav is None
               or not v.accumulated_nav.is_finite() or v.accumulated_nav <= 0 for v in values):
            raise SourceIssue("INVALID_NAV")
        records, invalid = _normalize_market_nav_incremental_records(
            values, windows=(MarketNavIncrementalWindow(symbol, code, start, end),)
        )
        if invalid or len(records) != len(values):
            raise SourceIssue("DUPLICATE_NAV")
        return records
    except TushareIntegrationError as error:
        raise SourceIssue("NAV_CONFLICT" if "conflicting" in str(error) else "FORMAT_CHANGED") from error


def fetch_dividends(pages, symbol):
    rows = _ts_rows(pages, "fund_div", {"ts_code": symbol})
    by_day, unique = {}, {}
    try:
        for row in rows:
            event = _to_fund_dividend(row)
            if event.ts_code != symbol:
                raise SourceIssue("WRONG_SHARE")
            if not event.process_status or not event.ann_date:
                raise SourceIssue("DIVIDEND_INCOMPLETE")
            if event.process_status == "实施":
                if (not event.ex_date or not event.record_date or not event.pay_date
                        or event.record_date > event.ex_date or event.ex_date > event.pay_date
                        or not event.cash_dividend or not event.cash_dividend.is_finite() or event.cash_dividend <= 0):
                    raise SourceIssue("DIVIDEND_INCOMPLETE")
            if event.ex_date:
                previous = by_day.get(event.ex_date)
                if previous and previous != event:
                    # 供应商有时同时返回实施记录的简版和全版。仅在其余字段逐项一致、
                    # 全版净值除息日等于双方的除息日时保留原全版。禁止把两行拼成新记录。
                    if (event.process_status != "实施"
                            or {previous.nav_ex_date, event.nav_ex_date} != {None, event.ex_date}
                            or replace(previous, nav_ex_date=event.nav_ex_date) != event):
                        raise SourceIssue("DIVIDEND_CONFLICT")
                    if event.nav_ex_date is None:
                        continue
                    del unique[previous]
                by_day[event.ex_date] = event
            unique[event] = event
        records, invalid = _normalize_market_dividend_records(tuple(unique), ts_codes=(symbol,))
        if invalid or len(records) != len(unique) or len(records) > 1000:
            raise SourceIssue("DIVIDEND_CONFLICT")
        return records, len(rows)
    except TushareIntegrationError as error:
        raise SourceIssue("DIVIDEND_CONFLICT" if "conflicting" in str(error) else "FORMAT_CHANGED") from error
