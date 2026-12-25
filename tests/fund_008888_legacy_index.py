"""仅用 MockTransport 验证旧指数注册和签收，绝不进入正式任务或新演练。"""

from datetime import date, datetime, time

import httpx
from app.integrations import tushare_access
from app.repositories import fund_evidence_index as repo
from app.services import fund_008888_daily_scope as daily
from app.services import fund_008888_quotes as chip
from app.services import fund_008888_sandbox_sources_remote as remote
from app.services import fund_evidence_index as idx
from app.services import fund_ready_sources_receipts as indices
from app.services.direction_1d_protocol import ZONE, digest
from app.services.fund_008888_sandbox_identity import require
from app.services.fund_daily_profiles import profiles
from app.services.fund_evidence_index import stamp
from app.services.fund_evidence_quotes import parse_index_response
from app.services.fund_exposure_common import now
from app.services.fund_f03_sources import Unavailable


def _index_basis(symbol):
    """研究对照范围按项目 d120d40 已登记的基金配置核实，不读取以前日批的运行状态。"""
    profile = profiles()[chip.CODE]
    version = digest(profile)
    require(version == "8f42d4ef38b6b83c83bf8106200c67f3ad8ac23a63421a04fd13c9a4f68963a1"
            and symbol in daily.INDICES and indices.DomesticQuote.supports(chip.CODE, "CLOSE:" + symbol),
            "INDEX_PROFILE")
    if symbol == "980017.SZ":
        require("国证半导体芯片（980017）" in profile["supplement_focus"]["benchmark_source"], "INDEX_BASIS")
    else:
        require(profile["market_references"].get(symbol) == indices.URL, "INDEX_BASIS")
    disclosed = "2026-12-11T11:39:30+08:00"
    return dict(domain=indices.DOMAIN, subject="fund:" + chip.CODE, related="index:" + symbol, kind="INDEX",
                valid_from=disclosed[:10], disclosed=stamp(disclosed), version=digest([chip.CODE, symbol, version]))


def _register(store, source, scope, period, symbol, first):
    require(scope.fund_code == chip.CODE and symbol in daily.INDICES, "INDEX_PROFILE")
    domain, kind, entity = indices.DOMAIN, "INDEX", "index:" + symbol
    parser, rule, parse = source.consumer.parser, source.consumer.rule, parse_index_response
    query = indices.request(symbol, period)
    grant = indices.permission(source.conn, scope.cutoff)
    indices.validate(first, query, grant, now())
    raw = indices.original(first)
    idx.add_relation(store.conn, **_index_basis(symbol))
    require(all(first[k] == v for k, v in query.items()), "PRICE_QUERY")
    params = dict(provider=indices.TS, domain=domain, resource=query["api"], entity=entity, market="CN",
                  field="CLOSE:" + symbol, basis="PRICE", period=period, kind=kind)
    version = idx.register(store.conn, **params, raw=raw, checksum=first["sha256"], size=len(raw),
                           locator=digest(first), parser=parser, rule=rule, parse=parse, url=chip.URL,
                           happened_at=datetime.combine(date.fromisoformat(period), time(15), ZONE))
    require(idx.candidates(store.conn, **params) == [version], "PRICE_AMBIGUOUS")
    return version, grant


def _sign(transport, root, store, source, scope, period, symbol, local, guard):
    require(isinstance(transport, httpx.MockTransport), "TEST_TRANSPORT")
    first = indices.receipt(local["observations"]["local_check"]["first_receipt"])
    require(first["sha256"] == local["evidence_sha256"], "PRICE_FIRST")
    version, grant = _register(store, source, scope, period, symbol, first)
    fact = repo.read_node(store.conn, version, "FACT")["data"]
    origin = repo.read_node(store.conn, fact["source_version_id"], "SOURCE")["data"]
    access = store.authorize(scope, origin, fact, "PREDICTION")
    require(access["version"] == local["observations"]["local_check"]["grant"] == grant["version"], "PRICE_GRANT")
    if not tushare_access.is_free(first["api"]):
        raise Unavailable("PAID_API_DISABLED")
    with httpx.Client(transport=transport, trust_env=False) as client:
        observation = remote.fetch(client, root, scope, first, grant, guard)
    signed = remote.sign(root, scope, version, fact["source_version_id"], first, observation, access,
                         store.read_publication(origin, None), source=source)
    key = idx.certify(store.conn, scope, version, domain=origin["domain"], purpose="PREDICTION",
                      read_raw=store.read_raw, parsers=store.parsers, authorize=store.authorize,
                      recheck=lambda *_: signed, read_publication=store.read_publication, clock=now())
    ref = store.verify(scope, key)
    return dict(status="REUSED_VERIFIED", evidence_index_ref=ref, evidence_sha256=first["sha256"],
                received_at=first["received_at"], observed_at=observation["received_at"],
                observed_sha256=observation["sha256"], check=signed[0]["check_locator"],
                attempted_at=now().isoformat(), comparison=signed[0].get("comparison"))
