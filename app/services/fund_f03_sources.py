"""F03 按字段优先使用已核版本，只对有授权的真实缺口调用现有取件入口。"""

import json
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, time
from decimal import Decimal
from hashlib import sha256
from threading import RLock
from urllib.parse import urlsplit

import httpx

from app.integrations.tushare import TushareIntegrationError, TusharePaidDisabled
from app.integrations.tushare_access import TushareAccessDenied
from app.repositories import fund_evidence_index as repo
from app.services.direction_1d_protocol import ZONE, digest
from app.services.fund_daily_evidence import reject_directory_evidence
from app.services.fund_evidence_index import day, register, stamp
from app.services.fund_evidence_quotes import (
    CSI_CODEC,
    CSI_KEY,
    FIELDS,
    parse_csi_response,
    parse_index_response,
    provider_symbol,
)
from app.services.fund_source_qualification import page_check

DENIED = {"DENIED", "NO_PERMISSION", "EXPIRED", "PAID_API_DISABLED", "FREE_DAILY_LIMIT"}
CONFLICT = {"CONFLICT", "REVISION_PENDING", "AMBIGUOUS", "VERSION_CHANGED"}
TEMPORARY = {"NETWORK_ERROR", "RATE_LIMITED", "TRUNCATED"}
INVALID = {"PROGRAM_ERROR", "UNIMPLEMENTED", "UNVERIFIED", "WRONG_BASIS", "WRONG_SHARE", "LATE",
           "PROVIDER_REJECTED", "UNKNOWN", "PRECISION_REVIEW", "ROUNDING_REVIEW"}


class Unavailable(ValueError):
    """只保留可审计的原因码，不写入含请求正文的异常。"""

    def __init__(self, reason):
        super().__init__(reason if reason in DENIED | CONFLICT | TEMPORARY | INVALID | {
            "EMPTY", "NOT_PUBLISHED", "SUSPENDED", "UNKNOWN"
        } else "UNKNOWN")


@dataclass(frozen=True)
class Route:
    name: str
    origin: str
    permit: Callable
    lookup: Callable
    fetch: Callable | None = None


def _check(condition, reason="UNVERIFIED"):
    if not condition:
        raise Unavailable(reason)


def _reason(error):
    if isinstance(error, TusharePaidDisabled):
        return "PAID_API_DISABLED"
    if isinstance(error, TushareAccessDenied):
        return str(error) if str(error) in DENIED | TEMPORARY else "PROGRAM_ERROR"
    if isinstance(error, Unavailable):
        return str(error)
    if isinstance(error, NotImplementedError):
        return "UNIMPLEMENTED"
    if isinstance(error, httpx.HTTPStatusError):
        status = error.response.status_code
        if status in {401, 403}:
            return "DENIED"
        if status == 429:
            return "RATE_LIMITED"
        return "NETWORK_ERROR" if status == 408 or 500 <= status < 600 else "PROVIDER_REJECTED"
    if isinstance(error, TushareIntegrationError):
        return "NETWORK_ERROR" if error.retryable else "PROVIDER_REJECTED"
    if isinstance(error, (httpx.HTTPError, TimeoutError)):
        return "NETWORK_ERROR"
    return {
        "F02_PERMISSION": "DENIED", "F02_PERMISSION_TIME": "EXPIRED", "F02_ACCESS_DOMAIN": "DENIED",
        "EXPOSURE_API_NOT_AUTHORIZED": "DENIED", "EXPOSURE_SCHEMA_OR_TRUNCATION": "TRUNCATED",
        # 该异常只说明供应商返回非零代码。缺少明确的权限证据，不能登记为客观受限。
        "EXPOSURE_PROVIDER_REJECTED": "PROVIDER_REJECTED", "F02_NOT_PUBLIC_BY_CUTOFF": "LATE",
        "PROVIDER_TRUNCATED": "TRUNCATED", "EXPOSURE_RESPONSE_TOO_LARGE": "TRUNCATED",
        "EXPOSURE_REQUEST_BUDGET_REACHED": "RATE_LIMITED", "EXPOSURE_RAW_HASH_MISMATCH": "VERSION_CHANGED",
        "EXPOSURE_EVIDENCE_EXPIRED": "EXPIRED", "F02_INDEX_RESPONSE": "PROVIDER_REJECTED",
        "COMMANDER_DIRECTORY_IS_NOT_VERIFIED_EVIDENCE": "UNVERIFIED",
        "F02_LATE_AVAILABILITY": "LATE", "F02_SUPERSEDED": "REVISION_PENDING",
        "F02_RAW_DIGEST": "VERSION_CHANGED", "F02_QUOTE_MISSING_OR_AMBIGUOUS": "AMBIGUOUS",
        "F02_INDEX_SCHEMA": "TRUNCATED", "F02_INDEX_IDENTITY": "WRONG_BASIS",
    }.get(str(error), "PROGRAM_ERROR")


def _failure(checks):
    # 不以最后一个来源的状态覆盖主要缺口。只有所有可用路径都明确拒绝才归为权限问题。
    failures = [r["reason"] for r in checks if r["reason"] not in {"MISSING", "VERIFIED"}]
    for group in (CONFLICT, {"PROGRAM_ERROR", "UNIMPLEMENTED"}, INVALID, TEMPORARY, {"EMPTY"}):
        if reason := next((r for r in failures if r in group), None):
            return reason
    return failures[-1] if failures else "UNKNOWN"


def _origin(route):
    # 归属由登记来源提供。相同站点换路径、大小写或末尾斜线不增加独立证据数。
    value = route.origin.strip().casefold().rstrip("/")
    return urlsplit(value).hostname if "://" in value else value


def _pending(reason, checks):
    status = ("ACCESS_REQUIRED" if reason in DENIED else "TEMPORARY_FAILURE" if reason in TEMPORARY else
              "MISMATCH" if reason in CONFLICT else "NOT_PUBLISHED" if reason == "NOT_PUBLISHED" else "REVIEW_REQUIRED")
    return dict(status=status, attempted_source="已登记的同版资料与授权来源",
                summary="未能核实本轮所需版本，已保留逐来源记录。", next_source="按失败原因核权限、原件或修正口径。",
                observations=dict(reason=reason, source_checks=checks, isolated=reason in CONFLICT))


class FieldSources:
    """按账户、基金、字段和原批次绑定。每次使用都从证据服务重新验收，下载不承担放行职责。"""

    def __init__(self, *, scope, routes, verify, clock, budget, shared_lock=None):
        self.scope = scope
        self.routes = {key: tuple(value) for key, value in routes.items()}
        self.verify, self.clock, self.budget = verify, clock, budget
        self.lock = shared_lock or RLock()
        self.fetched = set()
        self.fetch_failures = {}
        for items in self.routes.values():
            _check(0 < len(items) <= 2 and len({r.name for r in items}) == len(items)
                   and all(r.name and isinstance(r.origin, str) and _origin(r) for r in items), "WRONG_BASIS")

    def supports(self, code, field):
        return self.scope.fund_code == code and field in self.routes

    def consume(self, task, *, scope):
        _check(self.scope.keys() == scope.keys() and task["fund_code"] == scope.fund_code
               and stamp(task["information_cutoff"]) == scope.keys()["cutoff"], "WRONG_SHARE")
        routes = self.routes.get(task["field"], ())
        if not routes:
            return _pending("UNIMPLEMENTED", [])
        identity = digest([scope.keys(), task["field"], task.get("required_date"), task.get("refresh_plan")])
        # 同一批次内并发等待者必须在锁内再读一次索引。进程间沿用原批次锁和数据库唯一约束。
        with self.lock:
            checks, good, missing = [], [], []
            for operation in ("lookup", "fetch"):
                for route in routes if operation == "lookup" else missing:
                    self.budget()
                    checking_budget = False
                    just_fetched = None
                    try:
                        mirror = route != routes[0] and _origin(route) == _origin(routes[0])
                        if mirror and (operation == "fetch" or (not good and routes[0] not in missing)):
                            # 主源已拒绝或核验失败，不能再借同一上游的转发查变或取件。
                            raise Unavailable("UNVERIFIED")
                        allowed = route.permit(scope, task, operation)
                        _check(allowed is True, "NO_PERMISSION" if allowed is False else "UNVERIFIED")
                        row = route.lookup(scope, task)
                        if row is None and operation == "lookup":
                            missing.append(route)
                            checks.append(dict(source=route.name, action=operation, reason="MISSING"))
                            continue
                        if row is None:
                            _check(callable(route.fetch), "UNIMPLEMENTED")
                            key = (identity, route.name)
                            _check(key not in self.fetched, self.fetch_failures.get(key, "EMPTY"))
                            self.fetched.add(key)
                            just_fetched = key
                            route.fetch(scope, task)
                            checking_budget = True
                            self.budget()
                            checking_budget = False
                            row = route.lookup(scope, task)
                            _check(row is not None, "EMPTY")
                        reject_directory_evidence(row)
                        _check(isinstance(row, dict) and isinstance(row.get("observations", {}), dict))
                        ref = row["evidence_index_ref"]
                        normalized = self.verify(scope, task, route, row)
                        _check(normalized is not None and normalized is not False and normalized not in ([], {}, "", ())
                               and ref["receipt_id"] and ref["fact_version_id"] and row["status"] in
                               {"REUSED_VERIFIED", "NEW_VERIFIED"})
                        value_hash = digest(normalized)
                        checks.append(dict(source=route.name, action=operation, reason="VERIFIED",
                                           fact_version=ref["fact_version_id"]))
                        good.append((route, row, value_hash))
                    except (LookupError, TypeError, ValueError, ArithmeticError, FileNotFoundError,
                            NotImplementedError, AttributeError, TushareIntegrationError, TushareAccessDenied,
                            httpx.HTTPError, TimeoutError) as error:
                        if checking_budget:
                            raise
                        reason = _reason(error)
                        if just_fetched is not None:
                            self.fetch_failures[just_fetched] = reason
                        checks.append(dict(source=route.name, action=operation, reason=reason))
                        if reason in CONFLICT:
                            return _pending(reason, checks)
                        if reason in {"NOT_PUBLISHED", "SUSPENDED"}:
                            return _pending("CONFLICT" if good else _failure(checks), checks)
                        continue
                    if operation == "fetch":
                        break
                if good:
                    if len({item[2] for item in good}) != 1:
                        return _pending("CONFLICT", checks)
                    # 旧镜像命中仍需查主源。它不能单独作为备用，也不能阻止主源正常取件。
                    route, row, _ = next((item for item in good if item[0] == routes[0]), good[0])
                    if route != routes[0] and _origin(route) == _origin(routes[0]):
                        if operation == "lookup" and routes[0] in missing:
                            continue
                        return _pending("UNVERIFIED", checks)
                    origins = {_origin(item[0]) for item in good}
                    versions = {item[1].get("evidence_sha256") or _origin(item[0]) for item in good}
                    return {**row, "observations": {**row.get("observations", {}), "source_checks": checks,
                            "route": route.name, "independent_sources": min(len(origins), len(versions)),
                            "verified_at": stamp(self.clock())}}
            return _pending(_failure(checks), checks)


def verify_indexed(store):
    """禁止用口头查变、目录样本或另一基金的回执冒充受控取数。"""
    def verify(scope, task, route, row):
        _check(scope.fund_code == task["fund_code"] and all(row.get(k) == task.get(k) for k in
               ("fund_code", "field", "required_date")), "WRONG_BASIS")
        ref = row["evidence_index_ref"]
        _check(store.verify(scope, ref["receipt_id"]) == ref)
        fact = repo.read_node(store.conn, ref["fact_version_id"], "FACT")["data"]
        origin = repo.read_node(store.conn, ref["source_version_id"], "SOURCE")["data"]
        _check(origin["provider"] == route.name and origin["raw_sha256"] == row["evidence_sha256"]
               and not repo.changed_inputs(store.conn, ref["fact_version_id"]), "VERSION_CHANGED")
        _check(fact["field"] == task["field"] and (not task.get("required_date")
               or fact["period"] == task["required_date"]), "WRONG_BASIS")
        if scope.fund_code == "002112" and fact["kind"] == "QUOTE":
            from app.services import fund_002112_quotes as debon

            symbol = fact["field"].removeprefix("CLOSE:")
            _check(stamp(scope.cutoff) >= stamp(debon.FIRST_CUTOFF) and symbol in debon.SYMBOLS
                   and fact["market"] == "CN" and fact["basis"] == "PRICE"
                   and origin["domain"] == debon.DOMAIN and fact["entity"] == "company:" + symbol
                   and fact["value"]["ts_code"] == symbol, "WRONG_BASIS")
        if fact["market"] == "CN" and (fact["kind"] == "INDEX" or
                (scope.fund_code in {"008888", "002112"} and fact["kind"] == "QUOTE")):
            values = fact["value"]
            quote = row["observations"]["quote"]
            sources = row["public_sources"]
            _check(len(sources) == 1, "WRONG_BASIS")
            source = sources[0]
            expected_url = origin["url"]
            if scope.fund_code == "008888":
                from app.services import fund_008888_free_close as free

                if origin["domain"] == free.DOMAIN:
                    expected_url = free.request(values["ts_code"], fact["period"])["url"]
                    _check(expected_url.split("?")[0] == origin["url"]
                           and source["receipt"] == origin["locator"], "WRONG_BASIS")
            _check(source["raw_sha256"] == source["source_hash"] == origin["raw_sha256"]
                   and source["url"] == expected_url and source["body_hash"] == digest(source["body"])
                   and source["id"] == quote["source_ref"] and quote["date"] == fact["period"], "VERSION_CHANGED")
            body = json.loads(source["body"], parse_float=Decimal)
            _check(set(body) == set(values) and body["ts_code"] == values["ts_code"]
                   and body["trade_date"] == values["trade_date"], "WRONG_BASIS")
            for key, column in (("close", "close"), ("previous_close", "pre_close"),
                                ("change_pct", "pct_chg"), ("turnover_thousand_cny", "amount")):
                _check(type(quote[key]) in {float, int} and type(body[column]) in {Decimal, int}
                       and Decimal(str(quote[key])) == Decimal(values[column]) == body[column], "WRONG_BASIS")
        return [fact[k] for k in ("entity", "market", "basis", "kind", "period", "value_hash")]
    return verify


def index_route(consumer, *, permit, provider, remember, prefetched=False):
    """用既有 Provider 取单日指数，原件就在原共享库。remember 登记可重放的请求及其真实收取凭据。"""
    from app.services.fund_evidence_index import candidates
    from app.services.fund_exposure_quotes import ROOT
    from app.services.material_file_access import original_bytes

    def identity(scope, task):
        field = task["field"]
        _check(consumer.supports(scope.fund_code, field), "WRONG_SHARE")
        _check(day(task["required_date"]) < datetime.fromisoformat(scope.cutoff).astimezone(ZONE).date().isoformat(),
               "LATE")
        return dict(provider=consumer.provider, resource=consumer.resource, domain=consumer.domain,
                    entity="index:" + field.split(":")[1], market="CN", field=field, basis="PRICE",
                    period=day(task["required_date"]), kind="INDEX")

    def lookup(scope, task):
        if not candidates(consumer.conn, **identity(scope, task)):
            return None
        return consumer.consume(task, scope=scope)

    def fetch(scope, task):
        args = identity(scope, task)
        d = args["period"]
        symbol = args["entity"].split(":")[1]
        params = dict(ts_code=provider_symbol(symbol), trade_date=d.replace("-", ""))
        parser, rule, decode = ((*CSI_CODEC, parse_csi_response) if symbol == CSI_KEY else
                                (consumer.parser, consumer.rule, parse_index_response))
        fields = list(FIELDS)
        payload, receipt = provider.query("index_daily", params, fields)
        _check(all(receipt[k] == v for k, v in dict(api="index_daily", params=params, fields=fields).items()))
        if prefetched:
            _check(stamp(receipt["received_at"]) < scope.keys()["cutoff"], "LATE")
        _check(type(payload.get("code")) is int and payload["code"] == 0, "PROVIDER_REJECTED")
        _check(payload["data"].get("has_more") is False, "TRUNCATED")
        _check(isinstance(payload["data"].get("items"), list), "UNVERIFIED")
        _check(payload["data"]["items"], "EMPTY")
        path = (ROOT / receipt["file"]).resolve()
        _check(path.is_relative_to(ROOT.resolve()))
        raw = original_bytes(path)
        _check(sha256(raw).hexdigest() == receipt["sha256"], "VERSION_CHANGED")
        close = datetime.combine(datetime.fromisoformat(d).date(), time(15), ZONE)
        _check(stamp(close) <= scope.keys()["cutoff"], "LATE")
        locator = remember(receipt)
        return register(consumer.conn, **args, raw=raw, checksum=receipt["sha256"], size=len(raw),
                        locator=locator, parser=parser, rule=rule, parse=decode,
                        happened_at=close, url="https://api.tushare.pro")
    return Route(consumer.provider, "TUSHARE", permit, lookup, fetch)


def read_announcements(client, code, entries, *, pages, last, total, known, validate, guard):
    """调用 MarketReportClient 的共用原件入口。目录仅用于找版本，正文须另验条款。"""
    entries = list(entries)
    ids = [row["id"] for row in entries]
    _check(len(ids) == len(set(ids)) and page_check(pages, last, total, len(ids)) in {"COMPLETE", "EMPTY"},
           "TRUNCATED")
    result = []
    for entry in entries:
        guard()
        key = digest([code, entry["id"], entry["title"], entry["published"], entry.get("revision")])
        hit = known(key)
        raw, receipt = hit if hit is not None else client.announcement(code, entry, validate=validate)
        _check(sha256(raw).hexdigest() == receipt["sha256"], "VERSION_CHANGED")
        _check(validate(raw) is not False, "UNVERIFIED")
        result.append(dict(key=key, ref=receipt["sha256"], id=entry["id"], reused=hit is not None))
    return result


def parse_market(kind, raw, *, cutoff, securities=(), session=None):
    """复用已有行情解析器。这里只形成待核候选，不把资料调查目录变成证据。"""
    from app.integrations import fund_pilot_authorized as authorized
    from app.integrations import fund_pilot_markets as markets

    _check(cutoff.tzinfo is not None, "LATE")
    cutoff = cutoff.astimezone(ZONE)
    if kind == "980017":
        payload = json.loads(raw)
        data = payload["data"]
        _check(all(page.get("has_more", False) is False for page in (payload, data)), "TRUNCATED")
        _check(len(data["item"]) == len(set(data["item"])), "WRONG_BASIS")
        rows = markets.index_quotes(raw, cutoff)
        _check(rows, "EMPTY")
        _check(len({r["trade_date"] for r in rows}) == len(rows), "AMBIGUOUS")
    elif kind in authorized.FIELDS:
        _check(day(session) < cutoff.date().isoformat(), "LATE")
        payload = json.loads(raw)
        _check(type(payload.get("code")) is int and payload["code"] == 0, "PROVIDER_REJECTED")
        _check(payload["data"].get("has_more") is False, "TRUNCATED")
        data = payload["data"]
        _check(len(data["fields"]) == len(set(data["fields"])), "WRONG_BASIS")
        _check(isinstance(data.get("items"), list), "UNVERIFIED")
        _check(len(data["items"]) < 6000, "TRUNCATED")
        _check(securities and data["items"], "EMPTY")
        items = [dict(zip(data["fields"], row, strict=True)) for row in data["items"]]
        rows = authorized.select_rows(kind, items, securities, day(session))
        _check({r["security"] for r in rows} == set(securities), "EMPTY")
    else:
        raise Unavailable("UNIMPLEMENTED")
    return rows
