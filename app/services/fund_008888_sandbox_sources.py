"""008888 独立演练的 14 份行情索引。首收源、授权库、正式清单只读，查变、冻结均在演练仓。"""

from contextlib import contextmanager
from dataclasses import replace
from datetime import datetime
from pathlib import Path

import httpx
from sqlalchemy import URL, create_engine

from app.integrations import tushare_access
from app.models.fund_evidence_v1 import TABLES
from app.repositories import fund_evidence_index as repo
from app.services import fund_008888_daily_scope as daily
from app.services import fund_008888_free_evidence as public_close
from app.services import fund_008888_freeze_market as market
from app.services import fund_008888_quotes as chip
from app.services import fund_008888_sandbox_sources_remote as remote
from app.services import fund_evidence_index as idx
from app.services import fund_ready_sources_receipts as indices
from app.services.daily_shared_inputs import check_object_path
from app.services.direction_1d_protocol import digest
from app.services.fund_008888_sandbox_identity import bound, require
from app.services.fund_daily_profiles import VERIFIED_SOURCE_RESULTS
from app.services.fund_evidence_index import stamp
from app.services.fund_evidence_workflow import EvidenceStore
from app.services.fund_exposure_common import now, read, save
from app.services.fund_f03_preparation import scope_of
from app.services.fund_f03_sources import verify_indexed
from app.services.fund_information_contracts import time_context
from app.services.fund_ready_research import _research_plan_from_pairs, current_rows
from app.services.fund_ready_runtime import BINDING, REV, TransactionalSources
from app.services.fund_ready_sources import DomesticSources, ReadySources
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
    expected = {"CLOSE:" + s for s in (*daily.INDICES, *chip.symbols_at(cutoff))}
    require(chosen.keys() == expected and len(chosen) == sum(t["field"] in expected for t, _ in pairs)
            and all(task["required_date"] == period and task["information_cutoff"] == scope.cutoff
                    for task, _ in chosen.values()), "PRICE_PLAN")
    root = Path(directory) / "live-quotes"
    check_object_path(Path(directory), root, root / "index.db", root / "report.json")
    return scope, period, pairs, chosen, root


@contextmanager
def _store(root, *, create=False, per_task=False):
    """生产连接由只读事务提供。索引、事实、查变、清单和四期对象全部留在显式隔离目录。"""
    database = root / "index.db"
    require(database.is_file() != create, "PRICE_DATABASE")
    engine = create_engine(URL.create("sqlite", database=str(database)))
    try:
        with (engine.connect() if per_task else engine.begin()) as conn, chip._session() as session:
            conn.exec_driver_sql("PRAGMA foreign_keys=ON")
            if create:
                for table in TABLES:
                    table.create(conn)
            if per_task:
                conn.commit()
            source = ReadySources(session.connection(), budget=lambda: require(False, "SHARED_FETCH"))

            def reader(key):
                return public_close.read_check(root, key) or remote.read_check(root, key, source=source)

            store = EvidenceStore(conn, source._raw, source.store.parsers, reader,
                                  source._publication, source._authorize, now, root=root / "freeze")
            yield store, source
    finally:
        engine.dispose()


def _report(scope, period, rows):
    missing = [r["field"] for r in rows if not r.get("evidence_index_ref")]
    archived = [r["field"] for r in rows if r.get("replay")]
    return dict(version=VERSION, formal=False, published=False, binding=digest(scope.keys()), cutoff=scope.cutoff,
                period=period, total=len(rows), checked=len(rows) - len(missing), missing=missing, rows=rows,
                verified=not missing and len(rows) == len(FIELDS), **({"replayed": archived} if archived else {}))


@contextmanager
def isolated_consumer(directory, state, guard):
    """使用正式逐项事务和同一份主清单。正式库只读，查变回包和索引只写本轮隔离目录。"""
    from app.services.fund_008888_auto_index import QUOTE_POLICY

    scope, _, _, chosen, root = _context(directory, state)
    require(state.get("quote_policy") == QUOTE_POLICY and scope.cutoff[:10] == now().date().isoformat()
            and state.get("formal") is False and state.get("sandbox_only") is True, "PRICE_SCOPE")
    guard()
    check_storage()
    root.mkdir(exist_ok=False)
    with (_store(root, create=True, per_task=True) as (store, source),
          httpx.Client(timeout=httpx.Timeout(20, connect=5), trust_env=False) as client):
        def check_current(binding, version, original):
            first = indices.receipt(original["locator"])
            indices.check(tushare_access.is_free(first["api"]), "PAID_API_DISABLED")
            grant = chip._grant(source.conn, first["api"], binding.cutoff)
            observation = remote.fetch(client, root, binding, first, grant, guard)
            return remote.sign(root, binding, version, original["source_id"], first, observation, grant,
                               store.read_publication(original, None), source=source)

        def lookup(binding, task):
            indices.check(task["field"] in chosen and task == chosen[task["field"]][0], "WRONG_BASIS")
            return source.chip.consume_into(binding, task, store.conn, check_current)

        routes = {field: [replace(route, lookup=lookup) for route in group]
                  for field, group in source.chip.routes(scope).items() if field in chosen}
        routes.update(public_close.routes(store, root, guard))
        consumer = DomesticSources(scope=scope, routes=routes, verify=verify_indexed(store),
                                   clock=now, budget=guard, shared_lock=source.lock)
        yield TransactionalSources(store.conn, consumer, scope, guard)


def verify_references(directory, state, rows):
    from app.services.fund_008888_auto_index import verify_store

    scope, _, _, chosen, root = _context(directory, state)
    with _store(root) as (store, _):
        store.conn.exec_driver_sql("PRAGMA query_only=ON")
        for row in rows:
            require(chosen[row["field"]][1] == row, "PRICE_MAIN_LEDGER")
        verify_store(store, scope, rows)


def _from_main(store, scope, period, chosen, root):
    """报告只是清单的投影，不从独立报告回填证据或改变签收时间。"""
    rows = []
    for symbol in (*daily.INDICES, *chip.symbols_at(datetime.fromisoformat(scope.cutoff))):
        field = "CLOSE:" + symbol
        _, main = chosen[field]
        ref = main.get("evidence_index_ref")
        row = dict(field=field, required_date=period)
        if ref:
            _, proof = idx.inspect_use(store.conn, scope, ref["receipt_id"])
            signed = read(remote._path(root, proof["check_locator"], ".check"))
            require("replay" not in signed and main["status"] in VERIFIED_SOURCE_RESULTS, "PRICE_ARCHIVE_DISABLED")
            row.update(status=main["status"], evidence_index_ref=ref, evidence_sha256=main["evidence_sha256"],
                       received_at=proof["received_at"], observed_at=signed["observed_at"],
                       observed_sha256=signed["observed_sha256"], check=proof["check_locator"],
                       attempted_at=main["attempted_at"], comparison=signed.get("comparison"))
        else:
            info = main.get("observations") or {}
            require(main["status"] not in VERIFIED_SOURCE_RESULTS, "PRICE_MAIN_LEDGER")
            row.update(status="REVIEW_REQUIRED", reason=info.get("formal_check") or info.get("reason")
                       or "UNVERIFIED_FIRST_RECEIPT")
        rows.append(row)
    return _report(scope, period, rows)


def collect(directory, state, *, guard):
    """主清单已完成查变，后续只有读回，不再签收。"""
    from app.services.fund_008888_auto_index import QUOTE_POLICY

    guard()
    scope, period, _, chosen, root = _context(directory, state)
    if (root / "report.json").is_file():
        return verify(directory, state)
    require(state.get("quote_policy") == QUOTE_POLICY and scope.cutoff[:10] == now().date().isoformat(), "PRICE_DAY")
    with _store(root) as (store, _):
        store.conn.exec_driver_sql("PRAGMA query_only=ON")
        report = _from_main(store, scope, period, chosen, root)
    guard()
    check_storage()
    save(root / "report.json", report, share_materials=False)
    return verify(directory, state)


def _checked(store, scope, period, chosen, root):
    from app.services.fund_008888_auto_index import QUOTE_POLICY

    report = read(root / "report.json")
    current = bound(root.parent).get("quote_policy") == QUOTE_POLICY
    if current:
        require(not report.get("replayed") and report == _from_main(store, scope, period, chosen, root),
                "PRICE_MAIN_LEDGER")
    rows = report["rows"]
    expected = [*daily.INDICES, *chip.symbols_at(datetime.fromisoformat(scope.cutoff))]
    require(report == _report(scope, period, rows) and [r["field"] for r in rows] == ["CLOSE:" + s for s in expected],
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
                and signed.get("replay") == row.get("replay")
                and signed["original_receipt"] == prior["observations"]["local_check"]["first_receipt"],
                "PRICE_OBSERVED")
        refs[field] = prior, proof
    return report, refs


def verify(directory, state):
    scope, period, _, chosen, root = _context(directory, state)
    with _store(root) as (store, _):
        store.conn.exec_driver_sql("PRAGMA query_only=ON")
        return _checked(store, scope, period, chosen, root)[0]


@contextmanager
def research(directory, state):
    """读取当批主清单。旧版回执允许核档，不允许再次用于研究。"""
    from app.services.fund_008888_auto_index import QUOTE_POLICY

    require(state.get("quote_policy") == QUOTE_POLICY, "PRICE_ARCHIVE_DISABLED")
    scope, period, pairs, chosen, root = _context(directory, state)
    cutoff = datetime.fromisoformat(scope.cutoff)
    with _store(root) as (store, _):
        report, refs = _checked(store, scope, period, chosen, root)
        require(report["verified"] and refs.keys() == chosen.keys(), "PRICE_NOT_VERIFIED")
        plan = _research_plan_from_pairs(directory, scope, state["window"], store, pairs)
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
