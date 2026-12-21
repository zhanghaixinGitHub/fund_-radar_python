"""在独立目录和内存库核验 002112 前十派工、首收、查变、签发和研究读回。"""

from copy import deepcopy
from datetime import datetime, timedelta

import pytest
from app.services import fund_002112_quotes as debon
from app.services import fund_008888_quotes as exchange
from app.services import fund_exposure_common as common
from app.services import fund_ready_runtime as runtime
from app.services.direction_1d_protocol import digest
from app.services.fund_evidence_index import Scope
from app.services.fund_f03_domestic import analyze
from app.services.fund_ready_research import research_plan

from test_fund_002112_quotes import case as exchange_case  # noqa: F401

CODE = "002112"
DAY = "2026-12-18"
START = datetime.fromisoformat(DAY + "T17:30:00+08:00")
CUTOFF = datetime.fromisoformat("2026-12-19T00:30:00+08:00")
SCOPE = Scope(digest("owner"), CODE, "trial-route", CUTOFF.isoformat())
PROFILE = {CODE: dict(fund_code=CODE, market_references={s: exchange.URL for s in (*debon.SYMBOLS, "000988.SZ")})}


@pytest.fixture
def case(exchange_case):  # noqa: F811
    case = exchange_case
    case.scope = SCOPE
    case.adapters = case.service
    case.consumer = case.adapters.source_factory(SCOPE)
    case.client = runtime.TransactionalSources(case.conn, case.consumer, SCOPE, lambda: None)
    return case


def test_ten_disclosed_symbols_only_from_effective_date(case):
    tasks = runtime.ReadyPreparation.additional_tasks(case, PROFILE)
    fields = {t["field"] for t in tasks}
    assert len(fields) == len(tasks) == 14
    assert all(t["required_date"] == DAY and t["information_cutoff"] == SCOPE.cutoff for t in tasks)
    assert all("CLOSE:" + symbol in fields for symbol in debon.SYMBOLS)
    assert not case.client.supports(CODE, "CLOSE:000988.SZ") and "CLOSE:000988.SZ" not in fields
    assert not case.client.supports(CODE, "CLOSE:159995.SZ")
    assert not case.client.supports("008888", "CLOSE:" + debon.SYMBOLS[0])
    case.scope = Scope(SCOPE.owner_hash, CODE, "old", (CUTOFF - timedelta(days=1)).isoformat())
    assert len(runtime.ReadyPreparation.additional_tasks(case, PROFILE)) == 4
    assert not case.adapters.source_factory(case.scope).supports(CODE, "CLOSE:" + debon.SYMBOLS[0])
    assert not case.calls


def test_quote_readback_never_implies_current_weight(case, tmp_path):
    first = debon.acquire()
    assert first["observed"] == 10 and not first["prediction_approved"]
    case.at = CUTOFF + timedelta(minutes=1)
    tasks = [row for row in runtime.ReadyPreparation.additional_tasks(case, PROFILE)
             if row["field"].removeprefix("CLOSE:") in debon.SYMBOLS]
    receipts = [case.client.consume(task, scope=SCOPE) for task in tasks]
    assert all(r["status"] == "REUSED_VERIFIED" for r in receipts), receipts[0]
    assert len(case.calls) == 20
    directory = tmp_path / "batch"
    window = dict(base_nav_date=DAY, target_nav_date="2026-12-21")
    common.save(directory / "supplement-catalog.json", dict(window=window, job_id=SCOPE.batch_id, tasks=tasks))
    common.save(directory / "supplement-funds/002112.json",
                dict(window=window, job_id=SCOPE.batch_id, day="2026-12-19", fund_code=CODE, items=receipts))
    with case.conn.begin():
        plan = research_plan(directory, SCOPE, window, case.adapters.store)
        payload, records = plan.build()
        assert len(records) == 10 and len(payload["facts"]["exchange_quotes"]) == 10
        result = analyze(payload["facts"], cutoff=CUTOFF)
        assert "HOLDINGS" in result["gaps"] and not result["metrics"]["securities"]
        assert set(result["metrics"]["observed_quotes"]) == set(debon.SYMBOLS)
        assert all(row["change_pct"] == "1" for row in result["metrics"]["observed_quotes"].values())
        data = plan.enrich(dict(fund_code=CODE, information_cutoff=SCOPE.cutoff))
        assert len(data["evidence_facts"]) == 10 and plan.enrich(data) == data
        assert all(case.adapters.store.verify(SCOPE, r["receipt_id"]) == r
                   for r in [item["evidence_index_ref"] for item in receipts])
    assert len(case.calls) == 20
    bad = deepcopy(receipts[0])
    bad["observations"]["quote"]["change_pct"] = 2
    route = case.consumer.routes[tasks[0]["field"]][0]
    with case.conn.begin(), pytest.raises(ValueError, match="WRONG_BASIS"):
        case.consumer.verify(SCOPE, tasks[0], route, bad)


@pytest.mark.parametrize("patch", [dict(ts_code="000988.SZ"), dict(trade_date="20261217"), dict(amount=-1),
                                   dict(pct_chg="5"), dict(ref="")])
def test_exchange_quote_identity_and_trading_values(patch):
    symbol = debon.SYMBOLS[0]
    quote = dict(ts_code=symbol, trade_date="20261218", close="101", pre_close="100", pct_chg="1", amount="1000",
                 ref=digest("sample"), published_at=START.isoformat())
    data = dict(fund_code=CODE, calendar=dict(sessions=["2026-12-17", DAY], last_completed=DAY),
                exchange_quotes={symbol: quote})
    with pytest.raises(ValueError, match="EXCHANGE_CUTOFF"):
        analyze(data, cutoff=CUTOFF - timedelta(days=1))
    quote.update(patch)
    with pytest.raises(ValueError):
        analyze(data, cutoff=CUTOFF)
