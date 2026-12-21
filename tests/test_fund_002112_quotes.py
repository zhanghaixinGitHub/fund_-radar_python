"""在临时库和模拟供应商中核对 002112 前十首收、续办及跨基金隔离。"""

import json
from contextlib import nullcontext
from datetime import timedelta
from types import SimpleNamespace

import httpx
import pytest
from app.models.fund_evidence_v1 import TABLES
from app.services import fund_002112_quotes as debon
from app.services import fund_002112_trial_account as account
from app.services import fund_008888_quotes as exchange
from app.services import fund_daily_evidence as evidence
from app.services import fund_exposure_common as common
from app.services import fund_ready_sources as ready
from app.services.direction_1d_protocol import digest
from app.services.fund_evidence_index import Scope
from sqlalchemy import create_engine

DAY = "2026-12-18"
AT = debon.FIRST_CUTOFF - timedelta(hours=6)
SCOPE = Scope(digest("owner"), debon.CODE, "debon-a", debon.FIRST_CUTOFF.isoformat())


@pytest.fixture
def case(tmp_path, monkeypatch):
    root = tmp_path / ".local-runs" / "shared"
    storage = tmp_path / ".local-runs" / "proofs"
    row = dict(source_code=exchange.TS, source_id="fixture", authorized_api_names=["daily"],
               authorization_verified_at=AT - timedelta(days=1), retention_days=7, enabled=True,
               rate_limit_per_minute=120, license_scope=exchange.LICENSE)
    report = dict(id=digest("quarter"), endDate="2026-09-30", received_at=(AT - timedelta(days=7)).isoformat())
    portfolio = dict(basis="DISCLOSED_ONLY", reports={debon.CODE: report},
                     watch=[dict(security=s) for s in debon.SYMBOLS])
    state = SimpleNamespace(at=AT, owner="owner", positive=True, calls=[], row=row, store=storage,
                            portfolio=portfolio, report=report, fail=None, slots=[], price=101)
    monkeypatch.setattr(evidence, "PYTHON_ROOT", tmp_path)
    monkeypatch.setattr(common, "ROOT", root)
    monkeypatch.setattr(exchange, "DEFAULT_DIRECTORY", storage)
    monkeypatch.setattr(exchange, "registry", lambda _: row)
    monkeypatch.setattr(exchange, "_session", lambda: nullcontext(SimpleNamespace(connection=lambda: None)))
    monkeypatch.setattr(exchange, "storage_check", lambda _: None)
    monkeypatch.setattr(exchange, "owner_id", lambda: state.owner)
    monkeypatch.setattr(exchange, "_holdings", lambda owner, code: {debon.CODE: True} if state.positive else {})
    monkeypatch.setattr(exchange, "now", lambda: state.at)
    monkeypatch.setattr(exchange, "wait_for_tushare_slot", state.slots.append)
    monkeypatch.setattr(account, "disclosed", lambda _: portfolio)
    monkeypatch.setattr(exchange, "get_settings", lambda: SimpleNamespace(
        tushare_api_url=exchange.URL, tushare_token=SimpleNamespace(get_secret_value=lambda: "test")))
    quotes = exchange.quotes
    monkeypatch.setattr(quotes, "ROOT", root)
    monkeypatch.setattr(quotes, "permission", lambda: row)
    monkeypatch.setattr(quotes, "get_settings", exchange.get_settings)
    monkeypatch.setattr(quotes, "initialize", lambda: {"maximum_provider_requests_per_command": 15})
    monkeypatch.setattr(quotes, "now", exchange.now)
    monkeypatch.setattr(quotes, "time", SimpleNamespace(monotonic=lambda: 1, sleep=lambda _: None))
    common.save(root / "plan.json", {"maximum_provider_requests_per_command": 15})

    def response(request):
        body = json.loads(request.content)
        symbol = body["params"]["ts_code"]
        assert symbol in debon.SYMBOLS and body["api_name"] == "daily"
        assert body["params"] == dict(ts_code=symbol, trade_date="20261218")
        state.calls.append(symbol)
        data = [] if state.fail == symbol else [[symbol, "20261218", state.price, 100, state.price - 100, 1000]]
        return httpx.Response(200, json=dict(code=0, request_id=str(len(state.calls)),
                                            data=dict(fields=exchange.FIELDS, items=data, has_more=False)))

    client = httpx.Client
    monkeypatch.setattr(httpx, "Client", lambda **kw: client(transport=httpx.MockTransport(response), **kw))
    engine = create_engine("sqlite://")
    with engine.connect() as conn:
        with conn.begin():
            for table in TABLES:
                table.create(conn)
        state.conn = conn
        state.service = ready.ReadySources(conn, directory=storage, budget=lambda: None, clock=exchange.now)
        state.adapter = debon.DebonQuotes(state.service)
        yield state
    engine.dispose()


def test_exact_roster_receipts_and_no_duplicate_fetch(case):
    assert debon.run()["missing"] == list(debon.SYMBOLS) and not case.store.exists()
    result = debon.acquire(DAY)
    assert result["network_requests"] == result["observed"] == 10 and result["ready_for_recheck"]
    assert not result["prediction_approved"] and result["production_writes"] == 0 and "target" not in result
    assert case.calls == list(debon.SYMBOLS) and case.slots == [45] * 10
    assert debon.run()["rows"] == result["rows"] and debon.acquire()["network_requests"] == 0
    assert len(list((case.store / "debon-first").glob("*.json"))) == 10
    assert not (case.store / "chip-first").exists()
    first = next(iter(result["rows"].values()))
    raw = exchange.path_for(first["original"]).read_bytes()
    assert debon.parse(raw)
    with pytest.raises(ValueError):
        exchange.parse(raw)


@pytest.mark.parametrize("failure", ["fund", "api", "owner", "report", "late", "roster"])
def test_no_requests_on_invalid_scope(case, failure):
    if failure == "fund":
        case.positive = False
    if failure == "api":
        case.row["authorized_api_names"] = ["fund_daily"]
    if failure in {"owner", "report"}:
        assert debon.acquire()["ready_for_recheck"]
        case.calls.clear()
        if failure == "owner":
            case.owner = "other"
        else:
            case.report["id"] = digest("different")
    if failure in {"late", "roster"}:
        if failure == "late":
            case.at = debon.FIRST_CUTOFF
        else:
            case.portfolio["watch"][0]["security"] = exchange.TARGET
        with pytest.raises(ValueError):
            debon.acquire()
    else:
        assert not debon.acquire()["observed"]
    assert not case.calls


def test_unbound_receipt_cannot_be_resigned_or_replaced(case):
    first = debon.SYMBOLS[0]
    exchange.quotes.Provider().query(**exchange._query(first, DAY, debon.SYMBOLS))
    result = debon.acquire()
    assert result["rows"][first]["status"] == "UNBOUND_RECEIPT"
    assert not result["network_requests"] and case.calls == [first]
    assert not (case.store / "debon-first").exists()


def test_only_retry_empty_stock_when_due(case):
    case.fail = debon.SYMBOLS[2]
    assert debon.acquire()["missing"] == [case.fail]
    case.fail = None
    assert debon.acquire()["network_requests"] == 0
    case.at += timedelta(hours=1)
    assert debon.acquire()["ready_for_recheck"]
    assert case.calls == [*debon.SYMBOLS, debon.SYMBOLS[2]]


def test_frozen_scope_and_wrong_fund(case):
    adapter = case.adapter
    assert adapter.task_symbols(SCOPE, {}) == debon.SYMBOLS
    assert not adapter.routes(Scope(SCOPE.owner_hash, "008888", "other", SCOPE.cutoff))
    assert not adapter.routes(Scope(SCOPE.owner_hash, debon.CODE, "old", exchange.FIRST_CUTOFF.isoformat()))
    profile = dict(market_portfolio=case.portfolio, market_cutoff=SCOPE.cutoff)
    assert adapter.task_symbols(SCOPE, profile) == debon.SYMBOLS
    case.portfolio["watch"].reverse()
    assert adapter.task_symbols(SCOPE, profile) == ()
    assert not adapter.task_symbols(SCOPE, {})


@pytest.mark.parametrize("changed", [False, True])
def test_one_real_independent_check_per_scope_and_original(case, changed):
    first = debon.SYMBOLS[0]
    task = dict(fund_code=debon.CODE, field="CLOSE:" + first, required_date=DAY, information_cutoff=SCOPE.cutoff)
    assert debon.acquire()["observed"] == 10
    case.at = debon.FIRST_CUTOFF + timedelta(minutes=2)
    adapter = case.adapter
    with case.conn.begin():
        assert adapter.permit(SCOPE, task, "FETCH")
        if changed:
            case.price += 1
            with pytest.raises(ValueError, match="CONFLICT"):
                adapter.consume(SCOPE, task)
            assert not (case.store / "debon-checks").exists()
            return
        result = adapter.consume(SCOPE, task)
        assert result["status"] == "REUSED_VERIFIED" and result["fund_code"] == debon.CODE
        proof = result["evidence_index_ref"]
        assert adapter.consume(SCOPE, task)["evidence_index_ref"] == proof
        key = next((case.store / "debon-checks").glob("*.json")).stem
        assert adapter.read_check(key) and case.service.chip.read_check(key) is None
        assert len(case.calls) == 11 and case.calls[-1] == first
