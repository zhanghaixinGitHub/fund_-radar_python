"""008888 独立演练的 14 份行情索引。首收源、授权库、正式清单只读，查变、冻结均在演练仓。"""

from contextlib import contextmanager
from dataclasses import replace
from datetime import date, datetime, time
from functools import partial
from pathlib import Path

import httpx
from sqlalchemy import URL, create_engine

from app.models.fund_evidence_v1 import TABLES
from app.repositories import fund_evidence_index as repo
from app.services import fund_008888_auto_quotes as prices
from app.services import fund_008888_daily_scope as daily
from app.services import fund_008888_freeze_market as market
from app.services import fund_008888_quotes as chip
from app.services import fund_008888_sandbox_sources_remote as remote
from app.services import fund_evidence_index as idx
from app.services import fund_ready_sources_receipts as indices
from app.services.daily_shared_inputs import check_object_path
from app.services.direction_1d_protocol import ZONE, digest
from app.services.fund_008888_sandbox_identity import bound, require
from app.services.fund_daily_profiles import VERIFIED_SOURCE_RESULTS, profiles
from app.services.fund_daily_supplements import task_key
from app.services.fund_evidence_index import stamp
from app.services.fund_evidence_quotes import parse_index_response
from app.services.fund_evidence_workflow import EvidenceStore
from app.services.fund_exposure_common import now, read, save
from app.services.fund_f03_preparation import scope_of
from app.services.fund_f03_sources import Unavailable
from app.services.fund_information_contracts import time_context
from app.services.fund_ready_research import _research_plan_from_pairs, current_rows
from app.services.fund_ready_runtime import BINDING, REV
from app.services.fund_ready_sources import ReadySources
from app.services.prediction_window_v2 import window
from app.services.simulation_recovery import check_storage

SYMBOLS = (*daily.INDICES, *chip.SYMBOLS)
FIELDS = {"CLOSE:" + symbol for symbol in SYMBOLS}
VERSION = "FRESH_QUOTES_V1"


def _context(directory, state):
    state = bound(directory, state)
    scope = scope_of(state)
    cutoff = datetime.fromisoformat(scope.cutoff)
    runtime = state["research_runtime"]
    require(state["window"] == window(cutoff) and scope.owner_hash == chip._owner()
            and runtime["version"] == BINDING and runtime["schema"] == REV
            and runtime["binding"] == digest([scope.keys(), state["window"]]), "PRICE_SCOPE")
    period = daily.trading_day(state["window"], cutoff)
    pairs = current_rows(directory, scope, state["window"])
    chosen = {t["field"]: (t, r) for t, r in pairs if t["field"].startswith("CLOSE:")}
    require(chosen.keys() == FIELDS and len(chosen) == sum(t["field"] in FIELDS for t, _ in pairs)
            and all(task["required_date"] == period and task["information_cutoff"] == scope.cutoff
                    for task, _ in chosen.values()), "PRICE_PLAN")
    root = Path(directory) / "live-quotes"
    check_object_path(Path(directory), root, root / "index.db", root / "report.json")
    return scope, period, pairs, chosen, root


@contextmanager
def _store(root, *, create=False):
    """生产连接由只读事务提供。索引、事实、查变、清单和四期对象全部留在显式隔离目录。"""
    database = root / "index.db"
    require(database.is_file() != create, "PRICE_DATABASE")
    engine = create_engine(URL.create("sqlite", database=str(database)))
    try:
        with engine.begin() as conn, chip._session() as session:
            conn.exec_driver_sql("PRAGMA foreign_keys=ON")
            if create:
                for table in TABLES:
                    table.create(conn)
            source = ReadySources(session.connection(), budget=lambda: require(False, "SHARED_FETCH"))
            store = EvidenceStore(conn, source._raw, source.store.parsers, partial(remote.read_check, root),
                                  source._publication, source._authorize, now, root=root / "freeze")
            yield store, source
    finally:
        engine.dispose()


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
    if symbol in daily.INDICES:
        domain, kind, entity = indices.DOMAIN, "INDEX", "index:" + symbol
        parser, rule, parse = source.consumer.parser, source.consumer.rule, parse_index_response
        query = indices.request(symbol, period)
        grant = indices.permission(source.conn, scope.cutoff)
        indices.validate(first, query, grant, now())
        raw = indices.original(first)
        idx.add_relation(store.conn, **_index_basis(symbol))
    else:
        domain, kind, entity = chip.DOMAIN, "QUOTE", chip._entity(symbol)
        parser, rule, parse = *chip.CODEC, chip.parse
        field = "CLOSE:" + symbol
        query, grant, item, raw, _ = source.chip._context(scope, field, period)
        require(first == item, "PRICE_ORIGINAL")
        roster = source.chip.roster(scope)
        idx.add_relation(store.conn, domain=domain, subject="fund:" + chip.CODE, related=entity,
                         kind="TARGET" if symbol == chip.TARGET else "HOLDING", valid_from=roster["as_of"],
                         disclosed=max(stamp(r["received_at"]) for r in roster["reports"].values()),
                         version=digest(roster))
    require(all(first[k] == v for k, v in query.items()), "PRICE_QUERY")
    params = dict(provider=indices.TS, domain=domain, resource=query["api"], entity=entity, market="CN",
                  field="CLOSE:" + symbol, basis="PRICE", period=period, kind=kind)
    version = idx.register(store.conn, **params, raw=raw, checksum=first["sha256"], size=len(raw),
                           locator=digest(first), parser=parser, rule=rule, parse=parse, url=chip.URL,
                           happened_at=datetime.combine(date.fromisoformat(period), time(15), ZONE))
    require(idx.candidates(store.conn, **params) == [version], "PRICE_AMBIGUOUS")
    return version, grant


def _sign(client, root, store, source, scope, period, symbol, local, guard):
    first = indices.receipt(local["observations"]["local_check"]["first_receipt"])
    require(first["sha256"] == local["evidence_sha256"], "PRICE_FIRST")
    version, grant = _register(store, source, scope, period, symbol, first)
    fact = repo.read_node(store.conn, version, "FACT")["data"]
    origin = repo.read_node(store.conn, fact["source_version_id"], "SOURCE")["data"]
    access = store.authorize(scope, origin, fact, "PREDICTION")
    require(access["version"] == local["observations"]["local_check"]["grant"] == grant["version"], "PRICE_GRANT")
    observation = remote.fetch(client, root, scope, first, grant, guard)
    signed = remote.sign(root, scope, version, fact["source_version_id"], first, observation, access,
                         store.read_publication(origin, None))
    key = idx.certify(store.conn, scope, version, domain=origin["domain"], purpose="PREDICTION",
                      read_raw=store.read_raw, parsers=store.parsers, authorize=store.authorize,
                      recheck=lambda *_: signed, read_publication=store.read_publication, clock=now())
    ref = store.verify(scope, key)
    return dict(status="REUSED_VERIFIED", evidence_index_ref=ref, evidence_sha256=first["sha256"],
                received_at=first["received_at"], observed_at=observation["received_at"],
                observed_sha256=observation["sha256"], check=signed[0]["check_locator"],
                attempted_at=now().isoformat(), comparison=signed[0].get("comparison"))


def _report(scope, period, rows):
    missing = [r["field"] for r in rows if not r.get("evidence_index_ref")]
    return dict(version=VERSION, formal=False, published=False, binding=digest(scope.keys()), cutoff=scope.cutoff,
                period=period, total=len(rows), checked=len(rows) - len(missing), missing=missing, rows=rows,
                verified=not missing and len(rows) == len(FIELDS))


def _eligible(local, row):
    return (local["status"] in VERIFIED_SOURCE_RESULTS and row["status"] in VERIFIED_SOURCE_RESULTS
            and local["evidence_sha256"] == row["evidence_sha256"]
            and local["observations"]["local_check"]["first_receipt"]
            == row["observations"]["local_check"]["first_receipt"])


def collect(directory, state, *, guard):
    """同批只访问一次。报告已存则仅重验；中断后保留原始现场，不重复发起取件。"""
    guard()
    scope, period, _, chosen, root = _context(directory, state)
    if (root / "report.json").is_file():
        return verify(directory, state)
    require(scope.cutoff[:10] == now().date().isoformat(), "PRICE_DAY")
    local = prices.collect(directory, state, [task for task, _ in chosen.values()], guard=guard)
    rows = []
    check_storage()
    root.mkdir(exist_ok=False)
    with _store(root, create=True) as (store, source), httpx.Client(timeout=httpx.Timeout(20, connect=5)) as client:
        for symbol in SYMBOLS:
            guard()
            field = "CLOSE:" + symbol
            task, row = chosen[field]
            current = local[task_key(task)]
            result = dict(field=field, required_date=period, status="REVIEW_REQUIRED")
            if not _eligible(current, row):
                result["reason"] = "UNVERIFIED_FIRST_RECEIPT"
            else:
                try:
                    with store.conn.begin_nested():
                        result.update(_sign(client, root, store, source, scope, period, symbol, current, guard))
                except Unavailable as exc:
                    result["reason"] = str(exc)
            rows.append(result)
    guard()
    check_storage()
    save(root / "report.json", _report(scope, period, rows), share_materials=False)
    return verify(directory, state)


def _checked(store, scope, period, chosen, root):
    report = read(root / "report.json")
    rows = report["rows"]
    require(report == _report(scope, period, rows) and [r["field"] for r in rows] == ["CLOSE:" + s for s in SYMBOLS],
            "PRICE_REPORT")
    refs = {}
    for row in rows:
        field = row["field"]
        require(row["required_date"] == period, "PRICE_DATE")
        if not row.get("evidence_index_ref"):
            require(row["status"] == "REVIEW_REQUIRED" and row.get("reason"), "PRICE_GAP")
            continue
        prior = chosen[field][1]
        ref = row["evidence_index_ref"]
        key = ref["receipt_id"]
        require(store.verify(scope, key, publishing=now()) == ref, "PRICE_RECEIPT")
        _, proof = idx.inspect_use(store.conn, scope, key)
        fact = repo.read_node(store.conn, ref["fact_version_id"], "FACT")["data"]
        require(fact["field"] == field and fact["period"] == period and row["status"] == "REUSED_VERIFIED"
                and prior["status"] in VERIFIED_SOURCE_RESULTS and proof["purpose"] == "PREDICTION"
                and proof["raw_sha256"] == row["evidence_sha256"] == prior["evidence_sha256"]
                and proof["received_at"] == stamp(row["received_at"]) < scope.keys()["cutoff"]
                <= row["observed_at"] <= proof["checked_at"] <= stamp(row["attempted_at"]) <= stamp(now())
                and proof["check_locator"] == row["check"]
                and not repo.changed_inputs(store.conn, ref["fact_version_id"]), "PRICE_EVIDENCE")
        signed = read(remote._path(root, row["check"], ".check"))
        require(signed["observed_at"] == row["observed_at"] and signed["observed_sha256"] == row["observed_sha256"]
                and signed.get("comparison") == row["comparison"]
                and signed["original_receipt"] == prior["observations"]["local_check"]["first_receipt"],
                "PRICE_OBSERVED")
        refs[field] = dict(prior, evidence_index_ref=ref, attempted_at=row["attempted_at"]), proof
    return report, refs


def verify(directory, state):
    scope, period, _, chosen, root = _context(directory, state)
    with _store(root) as (store, _):
        store.conn.exec_driver_sql("PRAGMA query_only=ON")
        return _checked(store, scope, period, chosen, root)[0]


@contextmanager
def research(directory, state):
    """提供正式研究计划的隔离存储。只在内存中追加本轮的真实查变引用，原签收逐字不变。"""
    scope, period, pairs, chosen, root = _context(directory, state)
    cutoff = datetime.fromisoformat(scope.cutoff)
    with _store(root) as (store, _):
        report, refs = _checked(store, scope, period, chosen, root)
        require(report["verified"] and refs.keys() == FIELDS, "PRICE_NOT_VERIFIED")
        combined = [(task, refs[task["field"]][0] if task["field"] in refs else row) for task, row in pairs]
        plan = _research_plan_from_pairs(directory, scope, state["window"], store, combined)
        quotes = {r["evidence_index_ref"]["receipt_id"]: (r, p) for r, p in refs.values()}
        require(plan and set(plan.plan.receipts) == quotes.keys() and len(quotes) == len(FIELDS), "PRICE_LAYOUT")

        def current(data, records):
            require(scope_of(bound(directory)) == scope and records.keys() == quotes.keys()
                    and data["window"] == state["window"] and data.get("forecast_calendar_verified") is True
                    and data["time_context"] == time_context(data), "PRICE_FREEZE")
            prices_now, docs = market._current(records, quotes, cutoff, period)
            require(prices_now.keys() == {*daily.INDICES, chip.TARGET}, "PRICE_COVERAGE")
            return market._replace(data, prices_now, docs, cutoff, period)

        yield replace(plan, prepare_market=current)
