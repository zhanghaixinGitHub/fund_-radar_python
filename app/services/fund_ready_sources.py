"""F05 显式接入。行情原件、收取时刻、当前查变分别读回，历史资料不倒签。"""

import json
from contextlib import nullcontext
from dataclasses import replace
from datetime import date, datetime, time, timedelta
from functools import partial
from threading import RLock

from sqlalchemy import select

from app.models.fund_evidence_v1 import usage
from app.repositories import fund_evidence_index as repo
from app.services import fund_002112_quotes as debon
from app.services import fund_008888_free_evidence as public_close
from app.services import fund_008888_quotes as chip
from app.services import fund_evidence_index as index
from app.services import fund_exposure_quotes as quotes
from app.services.direction_1d_protocol import ZONE, calendar, canonical, digest
from app.services.fund_evidence_index import stamp
from app.services.fund_evidence_quotes import (
    CSI_CODEC,
    CSI_KEY,
    PILOT_FIELDS,
    business_symbol,
    parse_csi_response,
    parse_index_response,
)
from app.services.fund_evidence_workflow import EvidenceStore
from app.services.fund_exposure_common import now, read
from app.services.fund_f03_sources import FieldSources, Route, Unavailable, index_route, verify_indexed
from app.services.fund_ready_index_precision import precision
from app.services.fund_ready_index_window import attempt, query_lock, source_request, window
from app.services.fund_ready_overseas import DOMAIN as OVERSEAS_DOMAIN
from app.services.fund_ready_overseas import PARSERS, OverseasAccess, OverseasReview
from app.services.fund_ready_sources_receipts import (
    API,
    DEFAULT_DIRECTORY,
    DOMAIN,
    TS,
    URL,
    DomesticQuote,
    Proofs,
    check,
    original,
    path_for,
    permission,
    receipt,
    receipt_id,
    reference,
    request,
    required_session,
    same_response,
    validate,
)
from app.services.material_content import location_exists


class DomesticSources(FieldSources):
    """未核定的中债代码必须留在原待办，不能让旧综合包按同名字段补上。"""

    def consume(self, task, *, scope):
        with self.lock:
            result = super().consume(task, scope=scope)
            if result.get("evidence_index_ref"):
                # 外层仍有可能回滚。下一次先查已提交索引，回滚后允许从已保存的同版原件重新登记。
                key = digest([scope.keys(), task["field"], task.get("required_date"), task.get("refresh_plan")])
                self.fetched.discard((key, TS))
        if task["field"] == "CLOSE:CBA00203":
            result.update(attempted_source="中债指数", summary="未核准基准用途授权和中债综合全价总值的内部编号。",
                          next_source="核书面授权及中债官方编号对照，再查目标日同版收盘和公开时刻。")
            result["observations"]["identity_status"] = "OFFICIAL_MAPPING_REQUIRED"
        return result


class ReadySources:
    """每次批次绑定使用独立实例。事务由调用者管理，不自行提交或打开其他业务写事务。"""

    def __init__(self, conn, *, directory=DEFAULT_DIRECTORY, budget, clock=now, provider=None,
                 overseas_grant_reader=None):
        self.conn, self.clock, self.budget = conn, clock, budget
        self.provider, self.proofs, self.lock = provider, Proofs(directory), RLock()
        self.chip = chip.ChipQuotes(self)
        self.debon = debon.DebonQuotes(self)
        self.consumer = DomesticQuote(conn, DOMAIN, self._raw, self._path, self._authorize,
                                      self._recheck, self._publication, clock)
        self.overseas = OverseasAccess(conn, directory=self.proofs.directory, clock=clock, budget=budget,
                                       grant_reader=overseas_grant_reader)
        self.store = EvidenceStore(
            conn, self._raw, {**PARSERS, chip.CODEC: chip.parse, debon.CODEC: debon.parse,
                              public_close.CODEC: public_close.parse,
                              (self.consumer.parser, self.consumer.rule): parse_index_response,
                              CSI_CODEC: parse_csi_response},
            self._read_check, self._publication, self._authorize, clock,
        )

    def _read_check(self, key):
        if value := public_close.read_check(public_close.free.HOME / "checks", key):
            return value
        if value := self.chip.read_check(key):
            return value
        if value := self.debon.read_check(key):
            return value
        if self.overseas.has_check(key):
            return self.overseas.read_check(key)
        raw = self.proofs.check_bytes(key)
        proof = json.loads(raw)
        grant = permission(self.conn, proof["binding"]["cutoff"])
        item = receipt(proof["original_receipt"])
        version, review = self._grant_details(item, grant, proof["binding"], proof["purpose"])
        check(version == proof["grant"] and review == proof.get("precision"), "DENIED")
        return raw

    def _grant_details(self, item, grant, binding, purpose):
        if business_symbol(item["params"]["ts_code"]) != CSI_KEY:
            return grant["version"], None
        review = self.precision(item, binding["cutoff"], owner_hash=binding["owner_hash"], purpose=purpose)
        check(review["status"] == "MATCH", review["status"])
        # 复核原件、用途或任一授权变化，旧回执一律失效。
        return digest([grant["version"], review]), review

    def _fetch(self, query, grant, *, recheck_since=None):
        self.budget()
        check(permission(self.conn, self.clock())["version"] == grant["version"], "DENIED")
        if self.provider is None:
            self.provider = quotes.Provider()
        if isinstance(self.provider, quotes.Provider):
            check(self.provider.source["rate_limit_per_minute"] == grant["rate"]
                  and self.provider.source["retention_days"] == grant["retention"]
                  and self.provider.source["source_code"] == TS, "DENIED")
        try:
            kwargs = {}
            if recheck_since and isinstance(self.provider, quotes.Provider):
                kwargs["recheck_since"] = recheck_since
            payload, result = self.provider.query(**query, **kwargs)
        except ValueError as exc:
            reason = {"EXPOSURE_EVIDENCE_EXPIRED": "EXPIRED", "EXPOSURE_REQUEST_BUDGET_REACHED": "RATE_LIMITED",
                      "EXPOSURE_RAW_HASH_MISMATCH": "VERSION_CHANGED", "EXPOSURE_SOURCE_UNAVAILABLE": "DENIED"}
            if str(exc) in reason:
                raise Unavailable(reason[str(exc)]) from None
            raise
        check(isinstance(payload, dict) and type(payload.get("code")) is int and payload["code"] == 0,
              "PROVIDER_REJECTED")
        check(payload["data"].get("has_more") is False and payload["data"].get("fields") == query["fields"]
              and isinstance(payload["data"].get("items"), list), "TRUNCATED")
        check(payload["data"]["items"], "EMPTY")
        check(permission(self.conn, self.clock())["version"] == grant["version"], "DENIED")
        validate(result, query, grant, self.clock())
        check(json.loads(original(result)) == payload, "VERSION_CHANGED")
        return result

    def observe(self, code, symbol, period):
        """取件窗口内按真实请求串行收一次。无批次、授权回执或预测写入。"""
        check(self.consumer.supports(code, "CLOSE:" + symbol), "WRONG_SHARE")
        window(self.clock(), period)
        query = request(symbol, period)
        with self.lock, query_lock(self.proofs, query):
            self.budget()
            current = self.clock().astimezone(ZONE)
            _, cutoff = window(current, period)
            relation = reference(code, symbol)
            check(period >= relation["valid_from"] and stamp(current) >= relation["disclosed"], "WRONG_BASIS")
            grant = permission(self.conn, current)
            item = self._collect(symbol, period, grant, cutoff, acquire=True)
            check(stamp(item["received_at"]) < stamp(cutoff), "LATE")
            return dict(symbol=symbol, period=period, received_at=item["received_at"], raw_sha256=item["sha256"],
                        locator=receipt_id(item))

    def _collect(self, symbol, period, grant, deadline, *, acquire):
        query = request(symbol, period)
        found = self.cached(symbol, period, cutoff=self.clock())
        if found:
            item = found[1]
        else:
            check(acquire, "EMPTY")
            item = attempt(self.proofs, query, grant, deadline, self.clock, lambda: self._fetch(query, grant))
        check(permission(self.conn, self.clock())["version"] == grant["version"], "DENIED")
        validate(item, query, grant, self.clock())
        if acquire and not location_exists(self.proofs.path("first", digest(query))):
            self.proofs.put("first", {"locator": receipt_id(item), "grant": grant["version"]}, key=digest(query))
        return item

    def rating_level(self, code, symbol, period, *, cutoff, acquire=False):
        """历史合同按指定交易日只收原件。迟到的只供未来研究，不签发或补造旧轮回执。"""
        check(code == "002112" and symbol == CSI_KEY, "WRONG_SHARE")
        query = request(symbol, period)
        sessions, _ = calendar()
        target = date.fromisoformat(period)
        check(target in sessions and period >= "2026-11-27", "WRONG_BASIS")
        through = datetime.fromisoformat(stamp(cutoff)).astimezone(ZONE)
        check(datetime.combine(target, time(15), ZONE) <= through, "LATE")
        with self.lock, query_lock(self.proofs, query) if acquire else nullcontext():
            self.budget()
            current = self.clock().astimezone(ZONE)
            check(target < current.date(), "LATE")
            grant = permission(self.conn, current)
            item = self._collect(symbol, period, grant, current + timedelta(days=1), acquire=acquire)
            check(stamp(item["received_at"]) <= stamp(through), "LATE")
            return item

    def precision(self, item, cutoff, *, owner_hash=None, purpose="RATING"):
        return precision(self.conn, item, cutoff, current=self.clock(), owner_hash=owner_hash, purpose=purpose)

    def cached(self, symbol, period, *, cutoff):
        """只查本地已登记的同版原件。无截点前凭据时，事后首次下载不能用于本轮预测。"""
        check(any(self.consumer.supports(code, "CLOSE:" + symbol) for code in ("002112", "008888")), "DENIED")
        grant = permission(self.conn, cutoff)
        query = request(symbol, period)
        key = digest(query)
        first = self.proofs.path("first", key)
        latest = quotes.ROOT / "quote-receipts" / (key + ".json")
        pinned = location_exists(first)
        if pinned:
            pointer = read(first)
            check(pointer.get("grant", grant["version"]) == grant["version"], "DENIED")
            item = receipt(pointer["locator"])
            if location_exists(latest):
                recent = read(latest)
                if receipt_id(recent) != pointer["locator"]:
                    validate(recent, query, grant, self.clock())
                    binding = dict(fund_code="008888", cutoff=stamp(cutoff)) if symbol == "980017.SZ" else None
                    same_response(item, recent, binding=binding)
        elif location_exists(latest):
            item = read(latest)
        else:
            return None
        validate(item, query, grant, self.clock())
        check(stamp(item["received_at"]) <= stamp(cutoff), "LATE")
        raw = original(item, allow_empty=not pinned)
        return (json.loads(raw), item) if raw is not None else None

    def query(self, api, params, fields):
        """未建索引时先找共用的真实旧件，不能让 Provider 查变覆盖可见性依据。"""
        query = dict(api=api, params=params, fields=fields)
        symbol = business_symbol(params["ts_code"])
        period = date.fromisoformat(params["trade_date"]).isoformat()
        check(query == request(symbol, period), "DENIED")
        result = self.cached(symbol, period, cutoff=self.clock())
        check(result is not None, "LATE")
        return result

    @staticmethod
    def _path(source):
        return path_for(source["raw_sha256"])

    def _raw(self, source):
        if source["domain"] == public_close.free.DOMAIN:
            return public_close.raw(source)
        if source["domain"] == chip.DOMAIN:
            return self.chip.raw(source)
        if source["domain"] == debon.DOMAIN:
            return self.debon.raw(source)
        if source["domain"] == OVERSEAS_DOMAIN:
            return self.overseas.read_raw(source)
        item = receipt(source["locator"])
        check(item["sha256"] == source["raw_sha256"], "VERSION_CHANGED")
        return original(item)

    def _publication(self, source, key):
        if source["domain"] == public_close.free.DOMAIN:
            return public_close.publication(source, key)
        if source["domain"] == OVERSEAS_DOMAIN:
            return self.overseas.read_publication(source, key)
        # 同版完整原件的真实收取时间只证明“不晚于此时可见”，不声称是发布方首发时间。
        item = receipt(source["locator"])
        check(item["sha256"] == source["raw_sha256"], "VERSION_CHANGED")
        value = dict(provider=TS, resource=source["resource"], raw_sha256=item["sha256"],
                     published_at=stamp(item["received_at"]))
        check(key is None or digest(value) == key)
        return canonical(value).encode()

    def _authorize(self, scope, source, fact, purpose):
        if source["domain"] == public_close.free.DOMAIN:
            return public_close.authorize(scope, source, fact, purpose)
        if source["domain"] == chip.DOMAIN:
            return self.chip.authorize(scope, source, fact, purpose)
        if source["domain"] == debon.DOMAIN:
            check(scope.fund_code == debon.CODE and stamp(scope.cutoff) >= stamp(debon.FIRST_CUTOFF), "DENIED")
            return self.debon.authorize(scope, source, fact, purpose)
        if scope.fund_code == "017437":
            return self.overseas.authorize(scope, source, fact, purpose)
        field = fact["field"]
        check(purpose == "PREDICTION" and self.consumer.supports(scope.fund_code, field)
              and source["provider"] == TS and source["resource"] == API and source["url"] == URL
              and source["domain"] == DOMAIN and source["domain_key"] == index.domain_key(DOMAIN)
              and fact["kind"] == "INDEX" and fact["market"] == "CN" and fact["basis"] == "PRICE"
              and fact["entity"] == "index:" + field.split(":")[1], "DENIED")
        current = self.clock()
        grant = permission(self.conn, scope.cutoff)
        item = receipt(source["locator"])
        check(item["sha256"] == source["raw_sha256"], "VERSION_CHANGED")
        query = request(field.split(":")[1], fact["period"])
        pointer = self.proofs.path("first", digest(query))
        if location_exists(pointer):
            first = read(pointer)
            check(first.get("grant", grant["version"]) == grant["version"], "DENIED")
            check(first["locator"] == source["locator"], "VERSION_CHANGED")
        end = validate(item, query, grant, current)
        check(stamp(item["received_at"]) < scope.keys()["cutoff"], "LATE")
        version, review = self._grant_details(item, grant, scope.keys(), purpose)
        if review:
            end = min(end, review["expires_at"])
        return dict(allowed=True, domain_key=source["domain_key"], provider=TS, resource=API, purpose=purpose,
                    owner_hash=scope.owner_hash, fund_code=scope.fund_code, field=field, entity=fact["entity"],
                    basis="PRICE", market="CN", period=fact["period"], valid_from=grant["valid_from"],
                    expires_at=end, version=version, allow_late_verified=False, precision=review)

    def _recheck(self, fresh, checked, scope, version, source):
        first = receipt(source["locator"])
        fact = repo.read_node(self.conn, version, "FACT")["data"]
        grant = self._authorize(scope, source, fact, "PREDICTION")
        observed = stamp(fresh["received_at"])
        check(scope.keys()["cutoff"] <= observed <= checked, "UNVERIFIED")
        comparison = same_response(first, fresh, binding=scope.keys())
        publication = json.loads(self._publication(source, None))
        seen = publication["published_at"]
        # 同一基金、批次和查变原件已签发过回执时，沿用第一次核查时刻，防止每次续办使四期输入失效。
        keys = scope.keys()
        prior = select(usage.c.id).where(usage.c.fact_id == version, *(usage.c[k] == v for k, v in keys.items()))
        for identifier in self.conn.execute(prior.limit(repo.LIMIT)).scalars():
            _, proof = repo.read_use(self.conn, identifier, keys)
            if proof["grant"] != grant["version"] or proof["checked_at"] < observed:
                continue
            old = json.loads(self.proofs.check_bytes(proof["check_locator"]))
            if old["observation"] == receipt_id(fresh):
                checked = proof["checked_at"]
                break
        value = dict(binding=scope.keys(), status="UNCHANGED", version=version, purpose="PREDICTION",
                     source_version_id=fact["source_version_id"], raw_sha256=first["sha256"], grant=grant["version"],
                     checked_at=checked, received_at=seen, available_at=seen, published_at=seen,
                     published_version=first["sha256"], publication_proof=digest(publication),
                     visibility_basis="RECEIVED_BY", original_receipt=source["locator"],
                     observation=receipt_id(fresh), observed_at=observed, observed_sha256=fresh["sha256"])
        if grant["precision"]:
            value["precision"] = grant["precision"]
        if comparison:
            value["comparison"] = comparison
        key = self.proofs.put("checks", value)
        return {**value, "check_sha256": key, "check_locator": key}, self.proofs.check_bytes(key)

    def _permit(self, scope, task, operation):
        current = self.clock().astimezone(ZONE)
        cutoff = datetime.fromisoformat(scope.cutoff).astimezone(ZONE)
        check(cutoff <= current and cutoff.date() == current.date(), "LATE")
        check(task.get("required_date") == required_session(cutoff), "WRONG_BASIS")
        permission(self.conn, cutoff)
        relation = reference(scope.fund_code, task["field"].split(":")[1])
        check(task["required_date"] >= relation["valid_from"] and stamp(cutoff) >= relation["disclosed"], "LATE")
        index.add_relation(self.conn, **relation)
        return True

    def _lookup(self, scope, task):
        field, period = task["field"], task["required_date"]
        symbol = field.split(":")[1]
        versions = index.candidates(self.conn, domain=DOMAIN, provider=TS, resource=API, entity="index:" + symbol,
                                    field=field, market="CN", basis="PRICE", period=period, kind="INDEX")
        if not versions:
            return None
        live = [v for v in versions if not repo.changed_inputs(self.conn, v)]
        check(len(live) == 1, "AMBIGUOUS" if live else "REVISION_PENDING")
        fact = repo.read_node(self.conn, live[0], "FACT")["data"]
        source = repo.read_node(self.conn, fact["source_version_id"], "SOURCE")["data"]
        self._authorize(scope, source, fact, "PREDICTION")
        self._raw(source)
        query = request(symbol, period)
        with query_lock(self.proofs, query):
            grant = permission(self.conn, scope.cutoff)
            since = datetime.fromisoformat(scope.keys()["cutoff"])
            latest = source_request(self.proofs, grant, self.clock,
                                    lambda: self._fetch(query, grant, recheck_since=since))
        # 签发前先完成实际查变。不能把请求开始时间或旧件的当前重读时间改作本轮收取时间。
        consumer = replace(self.consumer, recheck=partial(self._recheck, latest, stamp(self.clock())))
        return consumer.consume(task, scope=scope)

    def source_factory(self, scope):
        scope.keys()
        if scope.fund_code == "017437":
            return OverseasReview(scope, store=self.store, domain=OVERSEAS_DOMAIN, recheck=self.overseas.recheck,
                                  raw_path=self.overseas.raw_path, permission=self.overseas.permitted)
        route = index_route(self.consumer, permit=self._permit, provider=self, remember=receipt_id, prefetched=True)
        route = replace(route, lookup=self._lookup)
        routes = {field: [route] for field in PILOT_FIELDS}
        if scope.fund_code == "008888":
            routes["CLOSE:980017.SZ"] = [replace(route, origin="CNINDEX")]
            routes.update(self.chip.routes(scope))
            if stamp(scope.cutoff) >= stamp("2026-12-24T00:30:00+08:00"):
                routes.update(public_close.routes(self.store, public_close.free.HOME / "checks", self.budget))
        elif scope.fund_code == "002112":
            routes["CLOSE:000171.SH"] = [replace(route, origin="CSINDEX")]
            routes["CLOSE:CBA00203"] = [Route("CHINABOND", "CHINABOND", lambda *_: False, lambda *_: None)]
            routes.update(self.debon.routes(scope))
        return DomesticSources(scope=scope, routes=routes, verify=verify_indexed(self.store), clock=self.clock,
                               budget=self.budget, shared_lock=self.lock)

    def receipts(self, scope):
        """只取本账户、基金、批次、截点的实际使用记录。并存的不同版本不自动挑选。"""
        keys = scope.keys()
        query = select(usage.c.id).where(*(usage.c[k] == v for k, v in keys.items())).limit(repo.LIMIT + 1)
        ids = list(self.conn.execute(query).scalars())
        check(len(ids) <= repo.LIMIT)
        found = {}
        for key in ids:
            ref = self.store.verify(scope, key)
            version = ref["fact_version_id"]
            check(not repo.changed_inputs(self.conn, version), "REVISION_PENDING")
            fact = repo.read_node(self.conn, version, "FACT")["data"]
            field = (fact["field"], fact["period"]) if scope.fund_code == "017437" else fact["field"]
            _, proof = index.inspect_use(self.conn, scope, key)
            check(proof["purpose"] == "PREDICTION", "DENIED")
            prior = found.get(field)
            check(not prior or prior[0] == version, "AMBIGUOUS")
            found[field] = max(prior or (), (version, proof["checked_at"], key))
        return {field: row[-1] for field, row in sorted(found.items())}
