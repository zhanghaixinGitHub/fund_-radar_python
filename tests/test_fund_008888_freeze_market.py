"""同一正式组装入口，原件、清单、授权和四期冻结都在隔离目录及内存库。"""

import json
from copy import deepcopy
from datetime import datetime
from hashlib import sha256
from pathlib import Path

import pytest
from app.services import fund_008888_auto_quotes as local
from app.services import fund_008888_freeze_market as freeze
from app.services import fund_008888_quotes as chip
from app.services import fund_evidence_index as index
from app.services import fund_ready_runtime as runtime
from app.services.direction_1d_protocol import canonical, digest
from app.services.fund_daily_evidence import validate_reading_evidence
from app.services.fund_daily_scope import select_single_holding, single_run_name
from app.services.fund_evidence_manifest import MemoryStore
from app.services.fund_evidence_quotes import parse_index_response
from app.services.fund_evidence_workflow import EvidenceStore
from app.services.fund_exposure_common import save
from app.services.fund_f03_preparation import scope_of
from app.services.fund_information_contracts import time_context
from app.services.fund_ready_research import research_plan
from app.services.fund_stage5_context import _market_review
from app.services.prediction_window_v2 import window

from test_fund_evidence_quotes import DOMAIN
from test_fund_evidence_quotes import sample as sample
from test_fund_evidence_workflow import packets

CODE, ETF, OLD, DAY = "008888", chip.TARGET, "2026-12-18", "2026-12-21"
CUTOFF = datetime.fromisoformat("2026-12-22T00:30:00+08:00")
AT = datetime.fromisoformat("2026-12-22T00:35:00+08:00")
SEEN = DAY + "T17:00:00+08:00"
PARSERS = {("INDEX_DAILY_V1", "PRICE_V1"): parse_index_response, chip.CODEC: chip.parse}


def _raw(s, symbol, day, price):
    values = [symbol, day.replace("-", ""), price, 100, price - 100, 500]
    raw = canonical(dict(code=0, data=dict(fields=chip.FIELDS, items=[values], has_more=False))).encode()
    checksum = sha256(raw).hexdigest()
    s.versions[checksum] = raw
    path = chip.path_for(checksum)
    path.parent.mkdir(exist_ok=True, parents=True)
    path.write_bytes(raw)
    item = dict(api="fund_daily" if symbol == ETF else "index_daily", sha256=checksum,
                received_at=day + "T17:00:00+08:00")
    return raw, item, dict(zip(chip.FIELDS, values, strict=True))


def _signed(s, symbol):
    raw, item, values = _raw(s, symbol, DAY, 102)
    codec = chip.CODEC if symbol == ETF else ("INDEX_DAILY_V1", "PRICE_V1")
    entity = "fund:159995" if symbol == ETF else "index:" + symbol
    if symbol != "000300.SH":  # 该样本已登记沪深 300 的披露关系。
        index.add_relation(s.conn, domain=DOMAIN, subject="fund:" + CODE, related=entity,
                           kind="TARGET" if symbol == ETF else "INDEX", disclosed="2026-10-27T10:00:00+08:00",
                           valid_from="2026-10-01", version=digest(["relation", symbol]))
    version = index.register(s.conn, provider=chip.TS, resource=item["api"], domain=DOMAIN, raw=raw,
                             checksum=item["sha256"], size=len(raw), locator=digest(item), parser=codec[0],
                             rule=codec[1], parse=PARSERS[codec], entity=entity, field="CLOSE:" + symbol,
                             market="CN", basis="PRICE", kind="QUOTE" if symbol == ETF else "INDEX",
                             period=DAY, happened_at=DAY + "T15:00:00+08:00", url=chip.URL)

    def recheck(*args):
        check, proof = s.consumer.recheck(*args)
        s.checks[check["check_locator"]] = proof
        return check, proof

    key = index.certify(s.conn, s.scope, version, domain=DOMAIN, purpose="PREDICTION",
                        read_raw=s.consumer.read_raw, parsers=PARSERS, authorize=s.consumer.authorize,
                        recheck=recheck, read_publication=s.consumer.read_publication, clock=AT)
    ref, _ = index.inspect_use(s.conn, s.scope, key)
    source = local._source(item, "MARKET_DATA", values)
    source["id"] = f"reference-quote:{symbol}:{item['sha256']}"
    task = dict(fund_code=CODE, field="CLOSE:" + symbol, required_date=DAY, information_cutoff=CUTOFF.isoformat())
    row = dict(task, status="REUSED_VERIFIED", evidence_index_ref=ref, evidence_sha256=item["sha256"],
               public_sources=[source], attempted_at=AT.isoformat())
    return task, row


def _prior(s, when=OLD):
    docs, market, facts = {}, {}, {}
    for symbol in ("000300.SH", "000905.SH", ETF):
        _, item, values = _raw(s, symbol, when, 101)
        doc = local._source(item, "MARKET_DATA", values)
        ref = f"reference-quote:{symbol}:{item['sha256']}"
        doc.update(id=ref, codes=[CODE], title=symbol, published_date=when, published_at=item["received_at"])
        docs[ref] = doc
        market[symbol] = dict(source_ref=ref, date=when, close=101, previous_close=100,
                              change_pct=1, turnover_thousand_cny=500)
        facts["current_reference_quote:" + symbol] = freeze._fact([ref], docs)
    facts["current_market"] = freeze._fact(list(docs), docs)
    result = dict(fund_code=CODE, information_cutoff=CUTOFF.isoformat(), as_of=AT.isoformat(),
                  window=s.state["window"], market=market, documents=list(docs.values()), facts=facts,
                  source_manifest=dict(same_run_update=dict(
                      cutoff="2026-12-19T00:30:00+08:00", price_date=when,
                      verified={symbol: r["source_ref"] for symbol, r in market.items()})),
                  companies=[], nav=[], latest_nav_date=None, forecast_calendar_verified=True,
                  comprehensive_coverage=dict(MARKET=dict(status="MISSING", source_refs=list(docs))),
                  materials_hash=digest(market))
    result["time_context"] = time_context(result)
    return result


@pytest.fixture
def batch(sample, monkeypatch, tmp_path):
    s = sample
    monkeypatch.setattr(freeze, "PROJECT", tmp_path)
    monkeypatch.setattr(chip.quotes, "ROOT", tmp_path / ".local-runs" / "shared")
    s.root = tmp_path / ".local-runs" / single_run_name(CUTOFF, CODE)
    s.state = dict(scope=[CODE], scope_hash=digest([CODE]), owner_user_id="owner", window=window(CUTOFF),
                   scope_selection=select_single_holding(CODE, [CODE]), checked_at=AT.isoformat(),
                   supplement_run_id="formal-shape")
    s.scope = scope_of(s.state)
    s.state["research_runtime"] = dict(version=runtime.BINDING, schema=runtime.REV,
                                       binding=digest([s.scope.keys(), s.state["window"]]))
    s.check.update(published_at=SEEN, available_at=SEEN, received_at=SEEN, checked_at=AT.isoformat())
    s.checks = {}
    s.store = EvidenceStore(s.conn, s.consumer.read_raw, PARSERS, s.checks.get, s.consumer.read_publication,
                            s.consumer.authorize, lambda: AT, MemoryStore())
    pairs = [_signed(s, symbol) for symbol in (*freeze.INDICES, ETF)]
    s.tasks, s.rows = map(list, zip(*pairs, strict=True))
    s.data = _prior(s)
    return s


def _plan(s):
    shared = dict(job_id=s.scope.batch_id, window=s.state["window"])
    save(s.root / "run.json", s.state, share_materials=False)
    save(s.root / "supplement-catalog.json", dict(shared, tasks=s.tasks), share_materials=False)
    save(s.root / "supplement-funds/008888.json", dict(shared, day="2026-12-22", fund_code=CODE, items=s.rows),
         share_materials=False)
    return research_plan(s.root, s.scope, s.state["window"], s.store)


def test_new_checked_session_freezes_and_replays_all_four_without_rewriting_history(batch):
    s, before = batch, deepcopy(batch.data)
    plan = _plan(s)
    data = plan.enrich(s.data)
    assert before == s.data and data["materials_hash"] == before["materials_hash"]
    assert set(data["market"]) == {*freeze.INDICES, ETF}
    assert all(r["date"] == DAY and r["close"] == 102 for r in data["market"].values())
    assert data["time_context"] == time_context(data)
    assert data["time_context"]["baseline_date"] == "2026-12-22"
    assert all(r == dict(date=DAY, status="STALE") for r in data["time_context"]["markets"].values())
    assert not data["time_context"]["baseline_complete"] and not _market_review(data)
    assert data["comprehensive_coverage"]["MARKET"]["status"] == "MISSING"
    assert all("20261218" not in r["text"] for r in data["facts"].values())
    history = set(data["source_manifest"]["same_run_update"]["verified"].values())
    assert history.isdisjoint(data["facts"]["current_market"]["source_refs"])
    assert history.isdisjoint(data["comprehensive_coverage"]["MARKET"]["source_refs"])
    assert len(data["documents"]) == 7 and [d for d in data["documents"] if d["id"] in history] == before["documents"]
    assert plan.enrich(data) == data
    validate_reading_evidence(data, [dict(kind="FACT", ref="current_market")], CUTOFF)
    prepared = packets(data)
    manifest = plan.freeze(owner_hash=s.scope.owner_hash, fund_code=CODE, batch_id=s.scope.batch_id,
                           captured_at=AT.isoformat(), expected_cutoff=s.scope.cutoff, packets=prepared)
    frozen = dict(funds=[dict(fund_code=CODE, evidence_manifest=manifest)])
    assert plan.replay(frozen)[2] == data
    prepared["T5_V1"]["input"]["data"]["market"][ETF]["close"] = 999
    with pytest.raises(ValueError, match="PERIOD_INPUT_CHANGED"):
        plan.check_periods(prepared)


@pytest.mark.parametrize("bad", ["same_day", "old_price", "old_date", "old_bytes", "old_fact", "missing_index",
                                 "missing_etf", "unknown_symbol", "wrong_ref", "changed_body", "late", "wrong_day",
                                 "denied", "expired", "catalog", "directory", "simulation", "account", "clock",
                                 "history"])
def test_cannot_replace_without_matching_formal_evidence(batch, bad):
    s = batch
    data = s.data
    if bad == "same_day":
        data = _prior(s, DAY)
    elif bad == "old_price":
        data["market"][ETF]["previous_close"] = 99
    elif bad == "old_date":
        data["market"][ETF]["date"] = "2026-12-17"
        data["time_context"] = time_context(data)
    elif bad == "old_bytes":
        Path(data["documents"][0]["raw_path"]).write_bytes(b"{}")
    elif bad == "old_fact":
        data["facts"]["current_market"]["quotes"] = []
    elif bad in {"missing_index", "missing_etf"}:
        s.rows.pop(0 if bad == "missing_index" else -1)
    elif bad == "unknown_symbol":
        data["market"]["other"] = dict(data["market"][ETF])
        data["time_context"] = time_context(data)
    elif bad == "wrong_ref":
        s.rows[0]["evidence_sha256"] = digest("other")
    elif bad == "changed_body":
        doc = s.rows[0]["public_sources"][0]
        doc["body"] = canonical(dict(json.loads(doc["body"]), close=999))
        doc["body_hash"] = digest(doc["body"])
    elif bad == "late":
        s.rows[0]["public_sources"][0]["available_at"] = AT.isoformat()
    elif bad == "wrong_day":
        s.rows[0]["required_date"] = s.tasks[0]["required_date"] = OLD
    elif bad == "denied":
        s.grant.update(allowed=False)
    elif bad == "expired":
        s.grant.update(expires_at=AT.isoformat())
    elif bad == "catalog":
        s.rows[0]["public_sources"][0]["evidence_eligible"] = False
    elif bad == "directory":
        s.root = s.root.parent / "simulation"
    elif bad == "simulation":
        s.state["scheduled_market_refresh"] = dict(formal=False)
    elif bad == "account":
        s.state["owner_user_id"] = "other"
    elif bad == "clock":
        data["time_context"]["markets"][ETF]["date"] = DAY
    elif bad == "history":
        data["source_manifest"]["same_run_update"]["price_date"] = DAY
    before = deepcopy(data)
    with pytest.raises(ValueError):
        _plan(s).enrich(data)
    assert data == before
