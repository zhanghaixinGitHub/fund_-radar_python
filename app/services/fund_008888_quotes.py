"""008888 的目标 ETF 和同版披露的前十只股票。仅收取单证券单日原件。"""

import json
import re
from datetime import date, datetime, time, timedelta
from functools import partial
from hashlib import sha256
from time import monotonic

import httpx

from app.core.config import get_settings
from app.integrations import tushare_access
from app.repositories import fund_evidence_index as repo
from app.services import fund_008888_document_watch as documents
from app.services import fund_evidence_index as index
from app.services import fund_exposure_quotes as quotes
from app.services.direction_1d_protocol import ZONE, calendar, canonical, digest
from app.services.fund_008888_exposure import _disclosed
from app.services.fund_daily_evidence import validate_supplement_sources
from app.services.fund_evidence_index import stamp
from app.services.fund_evidence_quotes import _unique
from app.services.fund_exposure_common import now, read
from app.services.fund_f03_sources import Route, _reason
from app.services.fund_prediction_market_recovery import FIELDS, quote_row
from app.services.fund_ready_account import _holdings, _session
from app.services.fund_ready_index_precision import owner_id
from app.services.fund_ready_index_window import Deferred, attempt, query_lock, window
from app.services.fund_ready_sources_receipts import (
    DEFAULT_DIRECTORY,
    LICENSE,
    TS,
    URL,
    Proofs,
    check,
    path_for,
    receipt,
    registry,
    required_session,
)
from app.services.material_content import location_exists
from app.services.material_file_access import original_bytes
from app.services.prediction_trial_v2 import storage_check

CODE, TARGET = "008888", "159995.SZ"
# 原始披露的核准名单。换季或更正后只由两份均已核验的当期报告决定名单。
SYMBOLS = (TARGET, "688256.SH", "002371.SZ", "688012.SH", "603986.SH", "688008.SH", "688981.SH", "688041.SH",
           "688498.SH", "688072.SH", "300604.SZ")
FIRST_CUTOFF = datetime(2026, 12, 18, 0, 30, tzinfo=ZONE)
DOMAIN = "LOCAL_008888_QUOTE_V1"
SECTION = "chip-first"
CODEC = ("008888_QUOTE_CN_V1", "EXCHANGE_CLOSE_V1")
LIMIT = 64 * 1024
INVALID = (ValueError, TypeError, LookupError, ArithmeticError, AttributeError, FileNotFoundError)


def disclosed_book(at):
    return documents.active_book(at) or _disclosed(at)[0]


def _book_roster(disclosed, at, *, original=False):
    symbols = [TARGET, *(r["code"] for r in disclosed["top10"])]
    check(disclosed["target"] == "159995" and disclosed["basis"] == "DISCLOSED_ONLY"
          and len(symbols) == len(set(symbols)) == 11 and set(disclosed["reports"]) == {CODE, "159995"}
          and all(re.fullmatch(r"(?:6[0-9]{5}\.SH|[03][0-9]{5}\.SZ)", s) for s in symbols[1:])
          and (not original or set(symbols) == set(SYMBOLS)), "WRONG_SHARE")
    check(all(stamp(r["received_at"]) <= stamp(at) for r in disclosed["reports"].values()), "LATE")
    return dict(as_of=disclosed["as_of"], reports=disclosed["reports"], symbols=symbols)


def _roster(at):
    active = documents.active_book(at)
    return _book_roster(active if active is not None else _disclosed(at)[0], at, original=active is None)


def symbols_at(at):
    """无批次上下文时，按行情首收窗口查当时核准的范围。仍由首收绑定核对原始披露版本。"""
    active = documents.active_book(at)
    return tuple(_book_roster(active, at)["symbols"]) if active is not None else SYMBOLS


def _owner(code=CODE):
    owner = owner_id()
    check(code in _holdings(owner, code), "DENIED")
    return digest(owner)


def _query(symbol, day, symbols=None):
    if symbols is None:
        symbols = symbols_at(datetime.combine(date.fromisoformat(day), time(17), ZONE))
    check(symbol in symbols and date.fromisoformat(day).isoformat() == day, "WRONG_BASIS")
    return dict(api="fund_daily" if symbol == TARGET else "daily",
                params=dict(ts_code=symbol, trade_date=day.replace("-", "")), fields=list(FIELDS))


def _grant(conn, api, at):
    row = registry(conn)
    names = row["authorized_api_names"]
    rate, retention = row["rate_limit_per_minute"], row["retention_days"]
    check(row["source_code"] == TS and row["enabled"] is True and row["license_scope"] == LICENSE
          and isinstance(names, list) and api in {"daily", "fund_daily"} and api in names
          and type(rate) is int and rate > 0 and type(retention) is int and retention > 0
          and row["authorization_verified_at"], "NO_PERMISSION")
    start = stamp(row["authorization_verified_at"])
    check(start <= stamp(at), "DENIED")
    return dict(version=digest([TS, row["source_id"], LICENSE, start, names, rate, retention]),
                valid_from=start, retention=retention, rate=rate)


def _current(api):
    with _session() as session:
        return _grant(session.connection(), api, now())


def _row(raw, query):
    check(0 < len(raw) <= LIMIT, "TRUNCATED")
    doc = json.loads(raw, object_pairs_hook=_unique)
    check(type(doc["code"]) is int and doc["code"] == 0 and doc["data"]["has_more"] is False, "TRUNCATED")
    params = query["params"]
    values = quote_row(doc, params["ts_code"], str(date.fromisoformat(params["trade_date"])), query["api"])
    check(values["amount"] is not None, "UNVERIFIED")
    return values


def _validate(item, query, grant, current):
    check(all(item[k] == v for k, v in query.items()) and item["file"] == f"raw/{item['sha256']}.json"
          and receipt(digest(item)) == item, "VERSION_CHANGED")
    seen = datetime.fromisoformat(item["received_at"])
    expires = min(stamp(seen + timedelta(days=grant["retention"])), stamp(item["expires_at"]))
    check(grant["valid_from"] <= stamp(seen) <= stamp(current) < expires, "EXPIRED")
    path = path_for(item["sha256"])
    check(0 < path.stat().st_size <= LIMIT, "TRUNCATED")
    raw = original_bytes(path, expected_hash=item["sha256"])
    check(sha256(raw).hexdigest() == item["sha256"], "VERSION_CHANGED")
    _row(raw, query)
    return raw, expires


def _binding(query, grant, owner, roster, book=None):
    book = book or ChipQuotes
    return dict(domain=book.domain, fund_code=book.code, purpose="PREDICTION", query=query, grant=grant["version"],
                owner_hash=owner, disclosure=digest(roster))


def _first(proofs, binding, grant, current, cutoff, book=None):
    book = book or ChipQuotes
    path = proofs.path(book.section, digest(binding))
    check(location_exists(path), "EMPTY")
    proof = read(path)
    check(proof["binding"] == binding, "DENIED")
    item = receipt(proof["receipt"])
    raw, expires = _validate(item, binding["query"], grant, current)
    period = date.fromisoformat(binding["query"]["params"]["trade_date"])
    check(grant["valid_from"] <= stamp(proof["started_at"]) <= stamp(item["received_at"])
          <= stamp(proof["checked_at"]) < stamp(cutoff) and stamp(proof["checked_at"]) <= stamp(current), "LATE")
    check(datetime.combine(period, time(17), ZONE) <= datetime.fromisoformat(proof["started_at"])
          and required_session(cutoff) == period.isoformat(), "LATE")
    return item, raw, expires


def _latest(query):
    return quotes.ROOT / "quote-receipts" / (digest(query) + ".json")


def _before_send(query, grant, owner, code, budget):
    budget()
    check(_owner(code) == owner and _current(query["api"]) == grant, "DENIED")
    budget()


def _request(provider, query, grant, owner, deadline, clock, budget, *, code=CODE, since=None):
    budget()
    cfg = get_settings()
    check(cfg.tushare_api_url == URL and cfg.tushare_token.get_secret_value().strip(), "NO_PERMISSION")
    api = query["api"]
    check(_owner(code) == owner and _current(api) == grant, "DENIED")
    check(provider.source["rate_limit_per_minute"] == grant["rate"]
          and provider.source["retention_days"] == grant["retention"], "DENIED")
    budget()
    started, count = clock(), provider.count
    check(started < deadline, "LATE")
    payload, item = provider.query(**query, recheck_since=since)
    # 供应方的空表有原文但不生成行情版本。先区分空表和结构错误，再查版本。
    check(type(payload.get("code")) is int and payload["code"] == 0, "PROVIDER_REJECTED")
    data = payload.get("data")
    check(isinstance(data, dict) and data.get("fields") == query["fields"] and data.get("has_more") is False
          and isinstance(data.get("items"), list), "TRUNCATED")
    check(data["items"], "EMPTY")
    if since is not None:
        budget()
    check(provider.count == count + 1 and stamp(started) <= stamp(item["received_at"]), "LATE")
    check(_current(api) == grant and _owner(code) == owner, "DENIED")
    _validate(item, query, grant, clock())
    return started, item


def _capture(proofs, provider, owner, roster, query, grant, cutoff, budget, book=None):
    book = book or ChipQuotes
    binding = _binding(query, grant, owner, roster, book)
    with query_lock(proofs, query):
        if location_exists(proofs.path(book.section, digest(binding))):
            return
        # 已有共用回执但缺本次授权时，不把新签名附在旧响应上，也不自动重复请求。
        check(not location_exists(_latest(query)), "REVISION_PENDING")
        # 已失败的请求由 attempt 在锁内重核等待时间和次数。不能仅凭存在尝试记录就永久拒绝。

        def fetch():
            started, item = _request(provider, query, grant, owner, cutoff, now, budget, code=book.code)
            checked = now()
            check(checked < cutoff, "LATE")
            proofs.put(book.section, dict(binding=binding, receipt=digest(item), started_at=started.isoformat(),
                                     checked_at=checked.isoformat()), key=digest(binding))
            return item

        attempt(proofs, query, grant, cutoff, now, fetch, provider=provider,
                before_attempt=partial(_before_send, query, grant, owner, book.code, budget))
        # 已发出的请求先核实原件和截点、保存首收绑定，再停止超预算的本次取件。
        budget()


def _read_row(proofs, query, grant, owner, roster, current, cutoff, book=None):
    book = book or ChipQuotes
    binding = _binding(query, grant, owner, roster, book)
    if not location_exists(proofs.path(book.section, digest(binding))):
        if location_exists(_latest(query)):
            return dict(status="UNBOUND_RECEIPT")
        state = proofs.path("attempts", digest([query, grant["version"]]))
        if location_exists(state):
            previous = read(state)
            check(previous["key"] == digest([query, grant["version"]]), "VERSION_CHANGED")
            reason = previous["reason"]
            if reason == "OBSERVED":
                return dict(status="VERSION_CHANGED")
            return dict(status=reason, attempts=previous["attempts"], retry_at=previous.get("retry_at"))
        return dict(status="MISSING")
    item, raw, _ = _first(proofs, binding, grant, current, cutoff, book)
    if location_exists(_latest(query)):
        latest = read(_latest(query))
        if latest != item:
            _unchanged(raw, _validate(latest, query, grant, current)[0])
    return dict(status="OBSERVED", original=item["sha256"], bytes=len(raw), received_at=item["received_at"],
                grant=grant["version"], receipt=digest(item))


def _collect(period, live, budget=None, *, book=None):
    book = book or ChipQuotes
    at = now()
    day = period or required_session(at)
    target = date.fromisoformat(day)
    cutoff = datetime.combine(target + timedelta(days=1), time(0, 30), ZONE)
    check(target in calendar()[0] and day <= required_session(at) and required_session(cutoff) == day, "LATE")
    if live:
        check(window(at) == (day, cutoff), "LATE")
        budget()
        storage_check((at - timedelta(minutes=15)).isoformat())
    roster = book.roster_at(min(cutoff, at))
    proofs, rows, provider = Proofs(DEFAULT_DIRECTORY), {}, None
    owner, stopped = None, None
    try:
        owner = _owner(book.code)
    except INVALID as exc:
        stopped = _reason(exc)
    with _session() as session:
        for symbol in roster["symbols"]:
            if live:
                budget()
            query = _query(symbol, day, roster["symbols"])
            disabled = live and not tushare_access.is_free(query["api"])
            try:
                check(owner is not None, "DENIED")
                grant = _grant(session.connection(), query["api"], at)
                row = _read_row(proofs, query, grant, owner, roster, now(), cutoff, book)
                if disabled:
                    # 不动旧的首收、授权和失败记录。停用的 ETF 接口不能拦住股票。
                    if row["status"] == "MISSING" or "attempts" in row:
                        row = dict(status="PAID_API_DISABLED")
                    rows[symbol] = dict(api=query["api"], **row)
                    continue
                retry_due = (live and row["status"] in {"NETWORK_ERROR", "RATE_LIMITED", "EMPTY",
                                                        "NOT_PUBLISHED", "TRUNCATED"}
                             and row.get("retry_at") and stamp(row["retry_at"]) <= stamp(now()))
                if live and not retry_due and row["status"] not in {"OBSERVED", "MISSING", "EMPTY", "NOT_PUBLISHED"}:
                    stopped = stopped or row["status"]
                if live and (row["status"] == "MISSING" or retry_due) and not stopped:
                    if provider is None:
                        cfg = get_settings()
                        check(cfg.tushare_api_url == URL and cfg.tushare_token.get_secret_value().strip()
                              and location_exists(quotes.ROOT / "plan.json"), "NO_PERMISSION")
                        provider = quotes.Provider()
                        provider.limit = min(len(roster["symbols"]), provider.limit)
                    _capture(proofs, provider, owner, roster, query, grant, cutoff, budget, book)
                    row = _read_row(proofs, query, grant, owner, roster, now(), cutoff, book)
                rows[symbol] = dict(api=query["api"], **row)
            except Deferred as exc:
                reason = _reason(exc)
                rows[symbol] = dict(api=query["api"], status=reason, attempts=exc.attempts, retry_at=exc.retry_at)
                # 单证券空表不影响其余证券。来源限流、异常、冲突仍按原规则停取。
                if reason not in {"EMPTY", "NOT_PUBLISHED"}:
                    stopped = stopped or reason
            except (*INVALID, httpx.HTTPError, RuntimeError, TimeoutError) as exc:
                reason = _reason(exc)
                rows[symbol] = dict(api=query["api"], status=reason)
                if not disabled:
                    stopped = stopped or reason
    missing = [symbol for symbol, row in rows.items() if row["status"] != "OBSERVED"]
    result = dict(fund_code=book.code, period=day, cutoff=cutoff.isoformat(), rows=rows, missing=missing,
                  observed=len(rows) - len(missing), ready_for_recheck=not missing, stopped=stopped,
                  network_requests=provider.count if provider else 0, production_writes=0, prediction_approved=False)
    if book.code == CODE:
        result["target"] = dict(field="TARGET:159995", as_of=roster["as_of"],
                                version=roster["reports"]["159995"]["version"],
                                status="DISCLOSURE_AND_RIGHTS_REVIEW", price_replaces_report=False)
    return result


def run(period=None):
    return _collect(period, False)


def acquire(period=None, *, budget=None):
    """显式预收，只取当个窗口，价格不替代持仓、权重、净值或折溢价。"""
    return _acquire(ChipQuotes, period, budget)


def _acquire(book, period, budget):
    deadline = monotonic() + 45
    day, cutoff = window(now(), period)
    check(cutoff >= book.first_cutoff, "LATE")

    def guard():
        if budget:
            budget()
        if monotonic() >= deadline or now() >= cutoff:
            raise TimeoutError

    result = _collect(day, True, guard, book=book)
    guard()
    return result


def _unchanged(before, after):
    data = [json.loads(raw, object_pairs_hook=_unique) for raw in (before, after)]
    for obj in data:
        if "request_id" in obj:
            check(isinstance(obj.pop("request_id"), str))
    check(digest(data[0]) == digest(data[1]), "CONFLICT")


def _entity(symbol):
    return "fund:159995" if symbol == TARGET else "company:" + symbol


def parse(raw, *, symbols=None):
    """目标 ETF 保留交易所价格口径，股票只记录该证券的日线，均不推算持仓。"""
    check(0 < len(raw) <= LIMIT, "TRUNCATED")
    values = json.loads(raw, object_pairs_hook=_unique)["data"]["items"][0]
    symbol, day = values[0], date.fromisoformat(values[1]).isoformat()
    row = _row(raw, _query(symbol, day, symbols))
    key = digest([_entity(symbol), "CN", "CLOSE:" + symbol, "PRICE", day])
    return {key: {k: str(v) for k, v in row.items()}}


class ChipQuotes:
    """在已有的逐条事务中登记首收，实际查变匹配后才签发本轮使用凭据。"""

    # 不同基金共用同一查询锁、原件库及限流。首收绑定、查变、关系和正文解析按各自版本隔离。
    code, symbols, first_cutoff = CODE, SYMBOLS, FIRST_CUTOFF
    domain, codec, section = DOMAIN, CODEC, SECTION
    checks, rechecks = "chip-checks", "chip-rechecks"
    roster_at, parser = staticmethod(_roster), staticmethod(parse)

    def __init__(self, service):
        self.service = service
        self.proofs, self.conn, self.clock = service.proofs, service.conn, service.clock
        self.rosters = {}
        self.blocked = set()

    def routes(self, scope):
        if scope.fund_code != self.code or stamp(scope.cutoff) < stamp(self.first_cutoff):
            return {}
        try:
            symbols = self.roster(scope)["symbols"] if self.code == CODE else self.symbols
        except INVALID:
            return {}
        return {"CLOSE:" + sym: [Route(TS, "EXCHANGE_CN", self.permit, self.consume)] for sym in symbols}

    def task_symbols(self, scope, profile):
        """旧批次沿用原清单，新轮先核本份额目标、原始披露和本轮冻结的持仓版本。"""
        if scope.fund_code != self.code or stamp(scope.cutoff) < stamp(self.first_cutoff):
            return ()
        try:
            check(profile.get("target_funds") == ["159995"]
                  and profile.get("market_references", {}).get(TARGET) == URL, "WRONG_SHARE")
            current = self.roster(scope)
            if profile.get("market_portfolio") is not None:
                portfolio = profile["market_portfolio"]
                check(stamp(profile["market_cutoff"]) == stamp(scope.cutoff)
                      and [row["security"] for row in portfolio["watch"]] == current["symbols"][1:]
                      and all(portfolio["reports"][k]["id"] == r["version"]
                              and portfolio["reports"][k]["endDate"] == current["as_of"]
                              for k, r in current["reports"].items()), "VERSION_CHANGED")
            return tuple(current["symbols"])
        except INVALID:
            self.blocked.add(scope.keys()["cutoff"])
            return ()

    def roster(self, scope):
        return self._roster_for(scope.keys()["cutoff"])

    def _roster_for(self, key):
        check(stamp(self.first_cutoff) <= key and key not in self.blocked, "DENIED")
        if key not in self.rosters:
            self.rosters[key] = self.roster_at(datetime.fromisoformat(key).astimezone(ZONE))
        return self.rosters[key]

    def permit(self, scope, task, operation):
        cutoff = datetime.fromisoformat(scope.cutoff).astimezone(ZONE)
        at = self.clock().astimezone(ZONE)
        check(scope.fund_code == self.code and digest(owner_id()) == scope.owner_hash, "DENIED")
        check(cutoff <= at and at.date() == cutoff.date() and cutoff.time() == time(0, 30), "LATE")
        check(task["required_date"] == required_session(cutoff), "WRONG_BASIS")
        query = _query(task["field"].split(":")[1], task["required_date"], self.roster(scope)["symbols"])
        _grant(self.conn, query["api"], cutoff)
        return True

    def _context(self, scope, field, period):
        symbol = field.removeprefix("CLOSE:")
        roster = self.roster(scope)
        query = _query(symbol, period, roster["symbols"])
        grant = _grant(self.conn, query["api"], scope.cutoff)
        binding = _binding(query, grant, scope.owner_hash, roster, self)
        item, raw, expires = _first(self.proofs, binding, grant, self.clock(), scope.cutoff, self)
        if location_exists(_latest(query)):
            latest = read(_latest(query))
            if latest != item:
                _unchanged(raw, _validate(latest, query, grant, self.clock())[0])
        return query, grant, item, raw, expires

    def raw(self, source):
        item = receipt(source["locator"])
        check(item["sha256"] == source["raw_sha256"], "VERSION_CHANGED")
        return original_bytes(path_for(item["sha256"]), expected_hash=item["sha256"])

    def authorize(self, scope, source, fact, purpose):
        check(scope.fund_code == self.code and purpose == "PREDICTION" and scope.owner_hash == digest(owner_id())
              and source["domain"] == self.domain and source["domain_key"] == index.domain_key(self.domain)
              and source["url"] == URL and source["provider"] == TS and fact["kind"] == "QUOTE"
              and fact["market"] == "CN" and fact["basis"] == "PRICE", "DENIED")
        query, grant, item, _, expires = self._context(scope, fact["field"], fact["period"])
        symbol = query["params"]["ts_code"]
        check(source["resource"] == query["api"] and source["locator"] == digest(item)
              and item["sha256"] == source["raw_sha256"] and fact["entity"] == _entity(symbol)
              and fact["field"] == "CLOSE:" + symbol, "DENIED")
        return dict(allowed=True, domain_key=source["domain_key"], provider=TS, resource=query["api"],
                    purpose=purpose, owner_hash=scope.owner_hash, fund_code=self.code, field=fact["field"],
                    entity=fact["entity"], basis="PRICE", market="CN", period=fact["period"],
                    valid_from=grant["valid_from"], expires_at=expires, version=grant["version"])

    def read_check(self, key):
        path = self.proofs.path(self.checks, key)
        if not location_exists(path):
            return None
        value = read(path)
        check(digest(value) == key, "VERSION_CHANGED")
        binding = value["binding"]
        first, fresh = receipt(value["original_receipt"]), receipt(value["observation"])
        day = date.fromisoformat(first["params"]["trade_date"]).isoformat()
        symbols = self._roster_for(binding["cutoff"])["symbols"] if self.code == CODE else self.symbols
        query = _query(first["params"]["ts_code"], day, symbols)
        grant = _grant(self.conn, query["api"], binding["cutoff"])
        check(grant["version"] == value["grant"] and first["sha256"] == value["raw_sha256"]
              and fresh["sha256"] == value["observed_sha256"] and binding["fund_code"] == self.code
              and stamp(first["received_at"]) == value["received_at"] < binding["cutoff"]
              <= stamp(fresh["received_at"]) == value["observed_at"] <= value["checked_at"], "VERSION_CHANGED")
        _unchanged(*(_validate(r, query, grant, self.clock())[0] for r in (first, fresh)))
        return canonical(value).encode()

    def _recheck(self, scope, version, source):
        # 续办仍按原批次读回独立查变。其他批次或缺少首收凭据时不能重用。
        keys = scope.keys()
        item = receipt(source["locator"])
        symbol = item["params"]["ts_code"]
        period = date.fromisoformat(item["params"]["trade_date"]).isoformat()
        query, grant, first, raw, _ = self._context(scope, "CLOSE:" + symbol, period)
        check(first == item, "VERSION_CHANGED")
        cutoff = datetime.fromisoformat(keys["cutoff"]).astimezone(ZONE)
        identity = dict(binding=keys, version=version, grant=grant["version"], original_receipt=source["locator"])
        pointer = self.proofs.path(self.rechecks, digest(identity))
        with query_lock(self.proofs, query):
            if location_exists(pointer):
                key = read(pointer)["check"]
            else:
                check(tushare_access.is_free(query["api"]), "PAID_API_DISABLED")
                check(location_exists(_latest(query)), "VERSION_CHANGED")
                latest = read(_latest(query))
                _unchanged(raw, _validate(latest, query, grant, self.clock())[0])
                if self.service.provider is None:
                    check(location_exists(quotes.ROOT / "plan.json"), "UNVERIFIED")
                    self.service.provider = quotes.Provider()
                deadline = datetime.combine(cutoff.date() + timedelta(days=1), time.min, ZONE)

                def refresh():
                    return _request(self.service.provider, query, grant, scope.owner_hash, deadline, self.clock,
                                    self.service.budget, code=self.code, since=self.clock())[1]

                fresh = attempt(self.proofs, identity, grant, deadline, self.clock, refresh,
                                provider=self.service.provider, before_attempt=partial(
                                    _before_send, query, grant, scope.owner_hash, self.code, self.service.budget))
                _unchanged(raw, _validate(fresh, query, grant, self.clock())[0])
                published = stamp(item["received_at"])
                proof = dict(**identity, status="UNCHANGED", purpose="PREDICTION", checked_at=stamp(self.clock()),
                             source_version_id=source["source_id"], raw_sha256=item["sha256"], received_at=published,
                             published_at=published, available_at=published, published_version=item["sha256"],
                             visibility_basis="RECEIVED_BY", observation=digest(fresh), observed_sha256=fresh["sha256"],
                             observed_at=stamp(fresh["received_at"]),
                             publication_proof=sha256(self.service._publication(source, None)).hexdigest())
                key = self.proofs.put(self.checks, proof)
                self.proofs.put(self.rechecks, {"check": key}, key=digest(identity))
            signed = self.read_check(key)
            check(signed is not None, "VERSION_CHANGED")
            value = json.loads(signed)
            check(all(value[k] == v for k, v in identity.items()), "VERSION_CHANGED")
            return {**value, "check_sha256": key, "check_locator": key}, signed

    def consume(self, scope, task):
        return self.consume_into(scope, task, self.conn, self._recheck)

    def consume_into(self, scope, task, conn, recheck):
        """共用持仓关系、首收、注册、授权、复核和签收。隔离时只换存储和查变收件位置。"""
        field, day = task["field"], task["required_date"]
        symbol = field.split(":")[1]
        query, _, item, raw, _ = self._context(scope, field, day)
        roster = self.roster(scope)
        link = _entity(symbol)
        disclosed = max(stamp(r["received_at"]) for r in roster["reports"].values())
        index.add_relation(conn, domain=self.domain, subject="fund:" + self.code, related=link,
                           kind="TARGET" if symbol == TARGET else "HOLDING", valid_from=roster["as_of"],
                           disclosed=disclosed, version=digest(roster))
        params = dict(provider=TS, domain=self.domain, resource=query["api"], entity=link, market="CN",
                      field=field, basis="PRICE", period=day, kind="QUOTE")
        parser = partial(self.parser, symbols=roster["symbols"]) if self.code == CODE else self.parser
        version = index.register(conn, **params, raw=raw, checksum=item["sha256"], size=len(raw),
                                 locator=digest(item), parser=self.codec[0], rule=self.codec[1],
                                 parse=parser, url=URL,
                                 happened_at=datetime.combine(date.fromisoformat(day), time(15), ZONE))
        live = [v for v in index.candidates(conn, **params) if not repo.changed_inputs(conn, v)]
        check(live == [version], "AMBIGUOUS")
        fact = repo.read_node(conn, version, "FACT")["data"]

        source = repo.read_node(conn, fact["source_version_id"], "SOURCE")["data"]
        self.authorize(scope, source, fact, "PREDICTION")
        checked = recheck(scope, version, dict(source, source_id=fact["source_version_id"]))

        result = index.certify(conn, scope, version, domain=self.domain, purpose="PREDICTION",
                               read_raw=self.raw, parsers={self.codec: parser}, authorize=self.authorize,
                               recheck=lambda *_: checked,
                               read_publication=self.service._publication, clock=self.clock())
        ref, proof = index.inspect_use(conn, scope, result)
        return _result(scope, ref, proof, item, query, raw)


def _result(scope, ref, proof, item, query, raw):
    values = _row(raw, query)
    symbol, day = values["ts_code"], date.fromisoformat(values["trade_date"]).isoformat()
    checksum, body = item["sha256"], canonical(values)
    path = path_for(checksum)
    public = dict(id="reference-quote:" + symbol + ":" + checksum, url=URL, kind="MARKET_DATA", raw_path=str(path),
                  raw_sha256=checksum, source_hash=checksum, body=body, body_hash=digest(body),
                  body_scope="VERIFIED_SOURCE_TRANSFORM", published_date=day, published_at=proof["published_at"],
                  received_at=proof["received_at"], available_at=proof["available_at"],
                  publication_proof=proof["publication_proof"])
    quote = dict(source_ref=public["id"], date=day, close=values["close"], previous_close=values["pre_close"],
                 change_pct=values["pct_chg"], turnover_thousand_cny=values["amount"])
    result = dict(status="REUSED_VERIFIED", fund_code=scope.fund_code, field="CLOSE:" + symbol, required_date=day,
                  summary=f"{symbol} {day} 场内收盘已对照本轮原件与查变回执，不能推算实际仓位或基金净值。",
                  attempted_source=URL, evidence_ref=str(path), evidence_sha256=checksum, evidence_index_ref=ref,
                  public_sources=[public], observations=dict(quote=quote, source={k: v for k, v in public.items()
                                                                                   if k != "body"}))
    validate_supplement_sources(result, scope.fund_code, datetime.fromisoformat(scope.cutoff), path, raw)
    return result
