"""F02 试写与按固定版本读回。仅在调用方显式提供事务、读取器和批次时使用。"""

import json
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from decimal import Decimal
from hashlib import sha256

from sqlalchemy.engine import Connection

from app.repositories import fund_evidence_index as repo
from app.repositories.fund_evidence_index import require
from app.services.direction_1d_protocol import canonical, digest
from app.services.fund_evidence_index import (
    PRIVATE,
    Scope,
    _check_access,
    _load_fact,
    affected,
    hashed,
    inspect_use,
    stamp,
    verify_publication,
)
from app.services.fund_evidence_manifest import freeze_manifest, read_manifest, resolve_packet
from app.services.fund_evidence_quotes import CSI_KEY, provider_symbol
from app.services.prediction_release_evidence import ReleaseEvidence


def _match_packets(conn, refs, packets, scope):
    """回执与基础包逐项对照。试点指数检查程序实际消费的 market，其他事实要求显式版本和值。"""
    indices, other = {}, {}
    for ref in refs:
        fact = repo.read_node(conn, ref["fact_version_id"], "FACT")["data"]
        source = repo.read_node(conn, ref["source_version_id"], "SOURCE")["data"]
        if fact["kind"] == "INDEX" and fact["market"] == "CN" and fact["basis"] == "PRICE":
            symbol = fact["entity"].removeprefix("index:")
            value = fact["value"]
            require(symbol not in indices and fact["field"] == "CLOSE:" + symbol
                    and (value["ts_code"] == symbol or (symbol == CSI_KEY and scope.fund_code == "002112"
                         and source["provider"] == "TUSHARE_PRO_FUND" and source["resource"] == "index_daily"
                         and value["ts_code"] == provider_symbol(symbol)))
                    and fact["period"].replace("-", "") == value["trade_date"], "INDEX_BINDING")
            indices[symbol] = (fact["period"], source["raw_sha256"], value)
        else:
            other[ref["fact_version_id"]] = dict(ref=ref, value=fact["value"], raw_sha256=source["raw_sha256"])
    for period, packet in packets.items():
        data = packet["input"] if period == "T1" else packet["input"]["data"]
        require(stamp(data.get("information_cutoff") or data.get("as_of")) == scope.keys()["cutoff"],
                "FREEZE_CUTOFF")
        require(data.get("evidence_facts", {}) == other, "PACKET_FACTS")
        market = data.get("market", {})
        tracked = {"000300.SH", "000905.SH", "980017.SZ", CSI_KEY, provider_symbol(CSI_KEY)}
        require(isinstance(market, dict) and not ((market.keys() & tracked) - indices.keys()),
                "UNBOUND_INDEX")
        for symbol, (date, checksum, value) in indices.items():
            row = market.get(symbol)
            require(isinstance(row, dict) and row.get("date") == date
                    and row.get("source_ref") == f"reference-quote:{symbol}:{checksum}", "PACKET_ORIGIN")
            for key, source_key in (("close", "close"), ("previous_close", "pre_close"),
                                    ("change_pct", "pct_chg"), ("turnover_thousand_cny", "amount")):
                require(type(row.get(key)) in (float, int) and Decimal(str(row[key])) == Decimal(value[source_key]),
                        "PACKET_QUOTE")


@dataclass(frozen=True)
class EvidenceStore:
    conn: Connection
    read_raw: Callable
    parsers: Mapping
    read_check: Callable
    read_publication: Callable
    authorize: Callable
    clock: Callable
    root: object = None

    def verify(self, scope, receipt_id, *, publishing=None):
        """先核本次读取权限，再打开固定的历史回执和原件。重放不重跑查变。"""
        ref, proof = inspect_use(self.conn, scope, receipt_id)
        version = ref["fact_version_id"]
        fact = repo.read_node(self.conn, version, "FACT")["data"]
        source = repo.read_node(self.conn, ref["source_version_id"], "SOURCE")["data"]
        purpose = proof["purpose"]
        grant = self.authorize(scope, source, fact, purpose)
        now = stamp(self.clock())
        grant_id = _check_access(scope, source, fact, grant, purpose, now, replay=publishing is None)
        require(now >= proof["checked_at"], "READ_BEFORE_CHECK")
        if publishing is not None:
            require(grant_id == proof["grant"] and proof["checked_at"] <= stamp(publishing) <= now
                    and stamp(publishing) < proof["expires_at"], "PUBLISH_GRANT")
            # 账户材料只供本账户的建议及账本核查，不能混入公共行情预测。
            require(fact["kind"] not in PRIVATE, "PRIVATE_PREDICTION")
            require(purpose == "PREDICTION", "PURPOSE")
        raw = self.read_check(proof["check_locator"])
        require(isinstance(raw, bytes) and sha256(raw).hexdigest() == proof["check_sha256"], "CHECK_READBACK")
        check = json.loads(raw)
        require(raw == canonical(check).encode() and check["binding"] == scope.keys()
                and check["version"] == version and check["grant"] == proof["grant"]
                and check["source_version_id"] == ref["source_version_id"]
                and check["raw_sha256"] == proof["raw_sha256"] and check["purpose"] == purpose
                and check["status"] == "UNCHANGED", "CHECK_READBACK")
        if fact["kind"] not in PRIVATE:
            verify_publication(source, check, self.read_publication)
        _load_fact(self.conn, version, scope, read_raw=self.read_raw, parsers=self.parsers, domain=proof["domain"])
        return ref

    def _dependencies(self, scope, refs, results):
        parents = {r["fact_version_id"] for r in refs}
        receipts = {r["receipt_id"] for r in refs}
        for receipt_id in receipts:
            parents.update(inspect_use(self.conn, scope, receipt_id)[1]["route_versions"])
        todo = set(results)
        visited = set()
        while todo:
            key = todo.pop()
            if key in visited:
                continue
            visited.add(key)
            require(len(visited) <= repo.LIMIT, "RESULT_GRAPH_LIMIT")
            record = repo.read_node(self.conn, hashed(key), "RESULT")
            result = record["data"]
            require(result["scope"] == scope.keys() and set(result["receipts"]) <= receipts, "RESULT_BINDING")
            todo.update(set(record["parents"]) - parents)
        return sorted(parents | set(results))

    def publish(self, scope, *, receipts, packets, published_at, model_version, rule_version, calculation_version,
                pending, results=(), full_directory=None):
        """文件完整读回后才登记入口。事务失败时不会有已发布的索引。"""
        require(self.conn.in_transaction(), "TRANSACTION_REQUIRED")
        require(receipts and len(set(receipts)) == len(receipts), "RECEIPTS")
        refs = [self.verify(scope, key, publishing=published_at) for key in sorted(receipts)]
        require(len({r["fact_version_id"] for r in refs}) == len(refs), "DUPLICATE_FACT")
        parents = self._dependencies(scope, refs, results)
        keys = scope.keys()
        release = ReleaseEvidence(self.conn)
        resolved = {key: resolve_packet(packet, release_evidence=release) for key, packet in packets.items()}
        _match_packets(self.conn, refs, resolved, scope)
        versions = dict(model_version=model_version, rule_version=rule_version, calculation_version=calculation_version)
        manifest = freeze_manifest(**keys, published_at=published_at, references=refs, packets=packets,
                                   **versions, pending=list(pending), root=self.root, release_evidence=release,
                                   full_directory=full_directory)
        data = read_manifest(manifest, **keys, root=self.root)
        require(data["packets"] == resolved and data["references"] == refs and data["pending"] == list(pending)
                and all(data[k] == v for k, v in versions.items()), "MANIFEST_READBACK")
        repo.lock(self.conn)
        require(not any(repo.changed_inputs(self.conn, key) for key in parents), "SUPERSEDED")
        for receipt in receipts:
            ref, proof = inspect_use(self.conn, scope, receipt)
            if proof["route"]:
                fact = repo.read_node(self.conn, ref["fact_version_id"], "FACT")["data"]
                require(affected(self.conn, domain=proof["domain"], related=fact["entity"], effective=fact["period"],
                                 cutoff=scope.cutoff, owner_hash=scope.owner_hash).get(scope.fund_code)
                        == proof["route"], "RELATION_CHANGED")
        metadata = dict(scope=keys, manifest_id=manifest, references=refs, results=sorted(set(results)),
                        published_at=published_at, **versions, periods_hash=digest(data["periods"]),
                        pending_hash=digest(data["pending"]))
        return repo.put_node(self.conn, "MANIFEST", keys, metadata, parents)

    def replay(self, scope, identity):
        record = repo.read_node(self.conn, hashed(identity), "MANIFEST")
        meta = record["data"]
        require(meta["scope"] == scope.keys(), "MANIFEST_SCOPE")
        refs = [self.verify(scope, ref["receipt_id"]) for ref in meta["references"]]
        require(refs == meta["references"] and record["parents"] == self._dependencies(scope, refs, meta["results"]),
                "MANIFEST_DEPENDENCIES")
        data = read_manifest(meta["manifest_id"], **scope.keys(), root=self.root)
        _match_packets(self.conn, refs, data["packets"], scope)
        require(all(meta[k] == data[k] for k in ("references", "model_version", "rule_version",
                                                  "calculation_version", "published_at"))
                and meta["periods_hash"] == digest(data["periods"]) and meta["pending_hash"] == digest(data["pending"]),
                "MANIFEST_READBACK")
        return dict(data, changed_inputs=repo.changed_inputs(self.conn, identity), results=meta["results"])


@dataclass(frozen=True)
class FreezePlan:
    store: EvidenceStore
    scope: Scope
    receipts: tuple
    model_version: str
    rule_version: str
    calculation_version: str
    pending: tuple
    results: tuple = ()

    def freeze(self, *, owner_hash, fund_code, batch_id, packets, captured_at, expected_cutoff, pending=(),
               full_directory=None):
        require((owner_hash, fund_code) == (self.scope.owner_hash, self.scope.fund_code), "FREEZE_SCOPE")
        require(batch_id == self.scope.batch_id, "FREEZE_BATCH")
        require(stamp(expected_cutoff) == self.scope.keys()["cutoff"], "SCHEDULED_CUTOFF")
        require(self.store.conn.in_transaction(), "TRANSACTION_REQUIRED")
        data = packets["T1"]["input"]
        require(stamp(data.get("information_cutoff") or data.get("as_of")) == self.scope.keys()["cutoff"],
                "FREEZE_CUTOFF")
        require(stamp(captured_at) >= self.scope.keys()["cutoff"], "FREEZE_CAPTURE")
        published = self.store.clock()
        at = published if isinstance(published, str) else published.isoformat()
        require(stamp(at) >= stamp(captured_at), "FREEZE_TIME")
        with self.store.conn.begin_nested():
            identity = self.store.publish(self.scope, receipts=self.receipts, packets=packets, published_at=at,
                                          model_version=self.model_version, rule_version=self.rule_version,
                                          calculation_version=self.calculation_version,
                                          pending=list(dict.fromkeys([*self.pending, *pending])),
                                          results=self.results, full_directory=full_directory)
            restored = self.store.replay(self.scope, identity)
            require(not restored["changed_inputs"] and restored["packets"] == packets, "FREEZE_READBACK")
            return identity
