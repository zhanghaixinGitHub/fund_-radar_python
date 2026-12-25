"""境内指数真实接口形状的隔离验收。所有授权、时间和原件在临时工作区内构造。"""

from datetime import datetime, timedelta
from hashlib import sha256
from types import SimpleNamespace

import pytest
from app.models.fund_evidence_v1 import TABLES, usage
from app.services import fund_daily_evidence as evidence
from app.services import fund_exposure_common as common
from app.services import fund_exposure_quotes as quotes
from app.services import fund_ready_index_precision as precision
from app.services import fund_ready_sources as ready
from app.services import fund_ready_sources_receipts as receipts
from app.services.direction_1d_protocol import canonical, digest
from app.services.fund_evidence_index import Scope
from app.services.fund_evidence_workflow import _match_packets
from app.services.fund_exposure_common import save
from app.services.fund_f03_sources import Unavailable
from app.services.original_downloads import fetch_original
from sqlalchemy import create_engine, func, select

DAY = "2026-12-16"
SYMBOL = "000300.SH"
CUTOFF = "2026-12-17T00:30:00+08:00"
EARLY = datetime.fromisoformat(DAY + "T17:05:00+08:00")
LATER = datetime.fromisoformat("2026-12-17T00:35:00+08:00")


def scope(code="002112", batch="batch"):
    return Scope(digest("owner"), code, batch, CUTOFF)


def task(target, symbol=SYMBOL, day=DAY):
    return dict(fund_code=target.fund_code, field="CLOSE:" + symbol, information_cutoff=target.cutoff,
                required_date=day)


@pytest.fixture
def case(tmp_path, monkeypatch, historical_tushare):
    db = create_engine("sqlite://")
    root = tmp_path / ".local-runs" / "shared"
    (root / "raw").mkdir(parents=True)
    monkeypatch.setattr(evidence, "PYTHON_ROOT", tmp_path)
    monkeypatch.setattr(quotes, "ROOT", root)
    monkeypatch.setattr(common, "ROOT", root)
    row = dict(source_code=ready.TS, license_scope=receipts.LICENSE, enabled=True, source_id="fixture",
               authorized_api_names=["index_daily"], rate_limit_per_minute=120, retention_days=7,
               authorization_verified_at=datetime.fromisoformat("2026-12-14T12:00:00+08:00"))
    monkeypatch.setattr(receipts, "registry", lambda conn: row)

    def reference(code, symbol):
        return dict(domain=ready.DOMAIN, subject="fund:" + code, related="index:" + symbol, kind="INDEX",
                    valid_from="2026-12-14", disclosed="2026-12-14T12:00:00+08:00", version=digest([code, symbol]))

    monkeypatch.setattr(ready, "reference", reference)
    state = SimpleNamespace(time=EARLY, grant=row, calls=[], close=101, raw=root / "raw", clock_override=None,
                            invalid=False, failures=False, directory=tmp_path / ".local-runs" / "receipts")

    def query(api, params, fields):
        state.calls.append((api, params, fields))
        if state.failures:
            raise TimeoutError
        last = state.close
        data = dict(fields=fields, items=[[params["ts_code"], params["trade_date"], last, 100, last - 100, 400]],
                    has_more=state.invalid)
        if hasattr(state, "quote"):
            data["items"][0][2:] = state.quote
        payload = dict(request_id=str(len(state.calls)), code=0, data=data)
        raw = canonical(payload).encode()
        checksum = sha256(raw).hexdigest()
        target = root / "raw" / (checksum + ".json")
        target.write_bytes(raw)
        received = state.clock_override or state.time
        call = dict(api=api, params=params, fields=fields)
        item = dict(**call, sha256=checksum, file="raw/" + target.name, received_at=received.isoformat(),
                    expires_at=(received + timedelta(days=7)).isoformat())
        save(root / "quote-receipt-versions" / (digest(item) + ".json"), item)
        save(root / "quote-receipts" / (digest(call) + ".json"), item, replace=True)
        return payload, item

    state.provider = SimpleNamespace(query=query)
    monkeypatch.setattr(common, "now", lambda: state.time)
    monkeypatch.setattr(precision, "_registered", lambda conn: getattr(state, "csindex", None))
    monkeypatch.setattr(precision, "owner_id", lambda: "owner")
    with db.connect() as conn:
        state.conn = conn

        def open_sources():
            return ready.ReadySources(conn, directory=state.directory, budget=lambda: None, clock=lambda: state.time,
                                      provider=state.provider)

        state.open_sources = open_sources
        with conn.begin():
            for table in TABLES:
                table.create(conn)
            state.source = open_sources()
        yield state
    db.dispose()


def official(case, *, close="101.00", previous="100.00", pct="1.00", store=True, purpose="PREDICTION"):
    """按真实共用原件格式留存相邻交易日中证证据。登记与 Tushare 完全独立。"""
    access = dict(fund_code="002112", purpose=purpose, resource="index-perf", entity="index:000171.SH",
                  market="CN", field="CLOSE:000171.SH", basis="PRICE")
    grant = dict(use="AUTHORIZED_RESEARCH_REPLAY", owner_hash=digest("owner"), store_original=True, recheck=True,
                 period_from="2026-11-01", period_through="2026-12-31", permissions=[access],
                 valid_from="2026-12-14T12:00:00+08:00", expires_at="2026-12-31T00:00:00+08:00")
    case.csindex = dict(case.grant, source_code="CSINDEX", authorized_api_names=["index-perf"],
                        source_id="official", license_scope=canonical(grant))
    if store:
        name = dict(indexCode="000171", indexNameCnAll="中国战略新兴产业成份指数")
        data = [dict(name, tradeDate="20261215", close=previous),
                dict(name, tradeDate="20261216", close=close, change=str(float(close)-float(previous)), changePct=pct)]
        raw = canonical(dict(code="200", success=True, data=data)).encode()
        return fetch_original(precision.PAGES["000171.SH"], "json", precision.LIMIT, lambda: raw,
                              params=dict(indexCode="000171", startDate="20261215", endDate="20261216"))[1]


def consume(case, target, symbol=SYMBOL, day=DAY):
    with case.conn.begin():
        client = case.source.source_factory(target)
    with case.conn.begin():
        return client.consume(task(target, symbol, day), scope=target)


def stage(case, code="002112", symbol=SYMBOL):
    with case.conn.begin():
        item = case.source.observe(code, symbol, DAY)
    case.time = LATER
    return item


def reason(row):
    return row["observations"]["reason"]


def test_chip_higher_precision_is_replayed_without_replacing_first(case, monkeypatch):
    monkeypatch.setattr(receipts, "PRECISION_FROM", datetime.fromisoformat(CUTOFF))
    symbol = "980017.SZ"
    case.quote = [12953.14, 12932.8406, 0.157, 79024503.464]
    first = stage(case, "008888", symbol)
    case.quote = [12953.1409, 12932.8406, 0.157, 79024503.46406]
    target = scope("008888")
    found = consume(case, target, symbol)
    assert found["status"] == "REUSED_VERIFIED", found
    ref = found["evidence_index_ref"]
    assert found["evidence_sha256"] == first["raw_sha256"]
    with case.conn.begin():
        fresh = case.open_sources()
        assert fresh.store.verify(target, ref["receipt_id"]) == ref
        assert fresh.cached(symbol, DAY, cutoff=LATER)[1]["sha256"] == first["raw_sha256"]
        key = next((case.directory / "checks").glob("*.json")).stem
        row = common.read(fresh.proofs.path("checks", key))
        assert row["comparison"]["fields"]["close"] == {"original": "12953.14", "observed": "12953.1409"}
        row["comparison"]["fields"].pop("amount")
        with pytest.raises(Unavailable, match="VERSION_CHANGED"):
            fresh.proofs.check_bytes(fresh.proofs.put("checks", row))


def test_chip_three_place_close_reuses_only_the_first_observation(case):
    symbol, period = "980017.SZ", "2026-12-22"
    target = Scope(digest("owner"), "008888", "batch", "2026-12-23T00:30:00+08:00")
    case.time = seen = datetime.fromisoformat("2026-12-22T18:00:31.091198+08:00")
    case.quote = [12271.796, 12795.1709, -4.0904, 80470552.728]
    with case.conn.begin():
        first = case.source.observe("008888", symbol, period)
    case.time = datetime.fromisoformat("2026-12-23T00:31:06.495770+08:00")
    case.quote = [12271.7963, 12795.1709, -4.0904, 80470552.72821]
    result = consume(case, target, symbol, period)
    assert result["status"] == "REUSED_VERIFIED"
    assert result["evidence_sha256"] == first["raw_sha256"]
    quote, source = result["observations"]["quote"], result["public_sources"][0]
    assert (quote["close"], quote["turnover_thousand_cny"]) == (12271.796, 80470552.728)
    assert source["received_at"] == source["published_at"] == source["available_at"] == ready.stamp(seen)
    ref = result["evidence_index_ref"]
    with case.conn.begin():
        fresh = case.open_sources()
        assert fresh.store.verify(target, ref["receipt_id"]) == ref
        _, cached = fresh.cached(symbol, period, cutoff=target.cutoff)
        assert cached["sha256"] == first["raw_sha256"] and cached["received_at"] == seen.isoformat()
        row = common.read(next((case.directory / "checks").glob("*.json")))
        assert row["observed_at"] == ready.stamp(case.time) and row["observed_sha256"] != first["raw_sha256"]
        assert row["comparison"]["selected"] == first["raw_sha256"]
        assert row["comparison"]["fields"] == {
            "close": {"original": "12271.796", "observed": "12271.7963"},
            "amount": {"original": "80470552.728", "observed": "80470552.72821"},
        }


@pytest.mark.parametrize("change", [
    {"close": 12271.7955}, {"close": 12271.7965}, {"close": 12271.7966}, {"close": 12271.797},
    {"close": 12271.79631}, {"amount": 80470552.7275}, {"amount": 80470552.72855},
    {"amount": 80470552.728211}, {"pre_close": 12795.1708}, {"pct_chg": -4.0903},
    {"symbol": "000300.SH"}, {"fund_code": "002112"}, {"cutoff": CUTOFF},
])
def test_three_place_close_still_rejects_conflicts_and_other_scopes(case, change):
    query = receipts.request(change.get("symbol", "980017.SZ"), DAY)
    case.quote = [12271.796, 12795.1709, -4.0904, 80470552.728]
    first = case.provider.query(**query)[1]
    case.time = LATER
    case.quote = [change.get("close", 12271.7963), change.get("pre_close", 12795.1709),
                  change.get("pct_chg", -4.0904), change.get("amount", 80470552.72821)]
    current = case.provider.query(**query)[1]
    binding = dict(fund_code=change.get("fund_code", "008888"),
                   cutoff=change.get("cutoff", receipts.PRECISION_FROM.isoformat()))
    with pytest.raises(Unavailable, match="VERSION_CHANGED"):
        receipts.same_response(first, current, binding=binding)


def test_chip_last_return_digit_must_recompute_from_both_closes(case, monkeypatch):
    monkeypatch.setattr(receipts, "PRECISION_FROM", datetime.fromisoformat(CUTOFF))
    symbol = "980017.SZ"
    case.quote = [12795.17, 12953.1409, -1.2196, 67351017.514]
    first = stage(case, "008888", symbol)
    case.quote = [12795.1709, 12953.1409, -1.2195, 67351017.51409]
    target = scope("008888")
    found = consume(case, target, symbol)
    assert found["status"] == "REUSED_VERIFIED" and found["evidence_sha256"] == first["raw_sha256"]
    ref = found["evidence_index_ref"]
    with case.conn.begin():
        fresh = case.open_sources()
        assert fresh.store.verify(target, ref["receipt_id"]) == ref
        assert fresh.cached(symbol, DAY, cutoff=LATER)[1]["sha256"] == first["raw_sha256"]
        row = common.read(next((case.directory / "checks").glob("*.json")))
        proof = row["comparison"]
        assert proof["method"] == "CHIP_FIRST_PRECISION_V2" and proof["selected"] == first["raw_sha256"]
        assert proof["fields"]["pct_chg"] == {"original": "-1.2196", "observed": "-1.2195"}
        proof["fields"].pop("pct_chg")
        with pytest.raises(Unavailable, match="VERSION_CHANGED"):
            fresh.proofs.check_bytes(fresh.proofs.put("checks", row))


@pytest.mark.parametrize("symbol,first_rate,changed", [
    ("980017.SZ", -1.2196, [12795.17, 12953.1409, -1.2195, 67351017.51409]),
    ("980017.SZ", -1.2196, [12795.1701, 12953.1409, -1.2195, 67351017.51409]),
    ("980017.SZ", -1.2196, [12795.1709, 12953.1409, -1.2197, 67351017.51409]),
    ("980017.SZ", -1.2194, [12795.1709, 12953.1409, -1.2195, 67351017.51409]),
    ("980017.SZ", -1.2196, [12795.1709, 12953.1408, -1.2195, 67351017.51409]),
    ("980017.SZ", -1.2196, [12795.1709, 12953.1409, -1.2195, 67351017.51509]),
    ("000300.SH", -1.2196, [12795.1709, 12953.1409, -1.2195, 67351017.51409]),
])
def test_chip_changed_return_alone_or_conflicting_input_is_rejected(case, monkeypatch, symbol, first_rate, changed):
    monkeypatch.setattr(receipts, "PRECISION_FROM", datetime.fromisoformat(CUTOFF))
    case.quote = [12795.17, 12953.1409, first_rate, 67351017.514]
    stage(case, "008888", symbol)
    case.quote = changed
    assert consume(case, scope("008888"), symbol)["status"] != "REUSED_VERIFIED"
    assert not (case.directory / "checks").exists()


@pytest.mark.parametrize("symbol,changed,new_rule", [
    ("980017.SZ", [12953.1409, 12932.8406, 0.157, 79024503.46406], False),
    ("000300.SH", [12953.1409, 12932.8406, 0.157, 79024503.46406], True),
    ("980017.SZ", [12953.145, 12932.8406, 0.157, 79024503.46406], True),
    ("980017.SZ", [12953.1409, 12932.8407, 0.157, 79024503.46406], True),
    ("980017.SZ", [12953.1409, 12932.8406, 0.157, 79024503.46349], True),
    ("980017.SZ", [12953.14099, 12932.8406, 0.157, 79024503.46406], True),
])
def test_only_same_displayed_precision_for_new_chip_checks(case, monkeypatch, symbol, changed, new_rule):
    if new_rule:
        monkeypatch.setattr(receipts, "PRECISION_FROM", datetime.fromisoformat(CUTOFF))
    case.quote = [12953.14, 12932.8406, 0.157, 79024503.464]
    stage(case, "008888", symbol)
    case.quote = changed
    assert consume(case, scope("008888"), symbol)["status"] != "REUSED_VERIFIED"
    assert not (case.directory / "checks").exists()


def test_same_original_different_receipts_across_commits_and_restart(case):
    first = stage(case)
    a, b = scope(), scope("008888")
    one, two = consume(case, a), consume(case, b)
    assert one["status"] == two["status"] == "REUSED_VERIFIED"
    left, right = one["evidence_index_ref"], two["evidence_index_ref"]
    assert left["fact_version_id"] == right["fact_version_id"]
    assert left["receipt_id"] != right["receipt_id"]
    assert one["evidence_sha256"] == two["evidence_sha256"] == first["raw_sha256"]
    assert one["public_sources"][0]["published_at"] == ready.stamp(EARLY)
    with case.conn.begin():
        fresh = case.open_sources()
        assert fresh.receipts(a) == {"CLOSE:" + SYMBOL: left["receipt_id"]}
        assert fresh.receipts(b) == {"CLOSE:" + SYMBOL: right["receipt_id"]}
        assert fresh.receipts(scope(batch="another")) == {}
        assert fresh.store.verify(a, left["receipt_id"]) == left
        with pytest.raises(ValueError, match="RECEIPT_SCOPE"):
            fresh.store.verify(b, left["receipt_id"])
    assert len(case.calls) == 3


def test_published_after_cutoff_cannot_be_backdated(case):
    case.time = LATER
    case.provider.query(**receipts.request(SYMBOL, DAY))
    assert reason(consume(case, scope())) == "LATE"
    with case.conn.begin():
        assert case.conn.scalar(select(func.count()).select_from(usage)) == 0
    assert len(case.calls) == 1


def test_no_early_copy_does_not_trigger_a_useless_late_download(case):
    case.time = LATER
    assert reason(consume(case, scope())) == "LATE"
    assert case.calls == []


def test_precheck_is_not_a_new_observation(case):
    stage(case)
    case.clock_override = EARLY
    assert reason(consume(case, scope())) == "UNVERIFIED"


def test_early_cache_reused_before_dynamic_query(case):
    case.provider.query(**receipts.request(SYMBOL, DAY))
    case.time = LATER
    assert consume(case, scope())["status"] == "REUSED_VERIFIED"
    assert len(case.calls) == 2


def test_rollback_does_not_expose_a_receipt(case):
    stage(case)
    target = scope()
    with case.conn.begin():
        client = case.source.source_factory(target)
    with case.conn.begin() as tx:
        row = client.consume(task(target), scope=target)
        assert row["status"] == "REUSED_VERIFIED"
        tx.rollback()
    with case.conn.begin():
        assert case.source.receipts(target) == {}
    with case.conn.begin():
        assert client.consume(task(target), scope=target)["status"] == "REUSED_VERIFIED"


@pytest.mark.parametrize("key,value", [("enabled", False), ("retention_days", 0), ("rate_limit_per_minute", 0),
                                        ("authorized_api_names", ["daily"]), ("license_scope", "other"),
                                        ("authorization_verified_at", None), ("authorization_verified_at", LATER)])
def test_no_grant_no_io(case, key, value):
    case.grant[key] = value
    case.time = LATER
    assert consume(case, scope())["status"] == "ACCESS_REQUIRED"
    assert not case.calls


@pytest.mark.parametrize("key,value,expected", [("close", 102, "VERSION_CHANGED"), ("invalid", True, "TRUNCATED"),
                                                ("failures", True, "NETWORK_ERROR")])
def test_changed_or_partial_or_failed_does_not_issue_receipt(case, key, value, expected):
    stage(case)
    setattr(case, key, value)
    assert reason(consume(case, scope())) == expected
    with case.conn.begin():
        assert case.source.receipts(scope()) == {}


def test_check_and_raw_are_replayed_each_time(case):
    first = stage(case)
    target = scope()
    ref = consume(case, target)["evidence_index_ref"]
    with case.conn.begin():
        case.grant["enabled"] = False
        with pytest.raises(Unavailable, match="NO_PERMISSION"):
            case.source.store.verify(target, ref["receipt_id"])
        case.grant["enabled"] = True
        (case.raw / (first["raw_sha256"] + ".json")).write_bytes(b"{}")
        with pytest.raises(ValueError, match="VERSION_CHANGED"):
            case.source.store.verify(target, ref["receipt_id"])


@pytest.mark.parametrize("symbol,code", [("000300.SH", "002112"), ("000905.SH", "008888"),
                                          ("980017.SZ", "008888"), ("000171.SH", "002112")])
def test_observe_is_idempotent_and_bound_to_field(case, symbol, code):
    if symbol == "000171.SH":
        official(case)
    one = case.source.observe(code, symbol, DAY)
    assert one == case.source.observe(code, symbol, DAY)
    assert len(case.calls) == 1
    case.time = LATER
    target = scope(code)
    row = consume(case, target, symbol)
    assert row["status"] == "REUSED_VERIFIED"
    data = {"information_cutoff": CUTOFF, "market": {symbol: row["observations"]["quote"]}}
    packets = {key: {"input": data if key == "T1" else {"data": data}} for key in ("T1", "T5", "T20", "M6")}
    with case.conn.begin():
        _match_packets(case.conn, [row["evidence_index_ref"]], packets, target)
        assert case.source.receipts(target) == {"CLOSE:" + symbol: row["evidence_index_ref"]["receipt_id"]}
    assert not case.source.source_factory(scope()).supports("002112", "CLOSE:980017.SZ")


@pytest.mark.parametrize("symbol", ["000300.SH", "000905.SH"])
def test_two_funds_same_day_prefetch_only_once_across_instances(case, symbol):
    with case.conn.begin():
        first = case.source.observe("002112", symbol, DAY)
    with case.conn.begin():
        second = case.open_sources().observe("008888", symbol, DAY)
    assert first == second and len(case.calls) == 1 and len(list(case.raw.glob("*.json"))) == 1


def test_same_provider_check_and_scope_keep_frozen_identity(case):
    stage(case)
    target = scope()
    first = consume(case, target)["evidence_index_ref"]
    query = receipts.request(SYMBOL, DAY)
    item = ready.read(quotes.ROOT / "quote-receipts" / (digest(query) + ".json"))
    case.time += timedelta(minutes=3)
    case.source = case.open_sources()
    case.provider.query = lambda **kwargs: (ready.json.loads(receipts.original(item)), item)
    assert consume(case, target)["evidence_index_ref"] == first
    assert consume(case, scope("008888"))["evidence_index_ref"]["receipt_id"] != first["receipt_id"]


def test_wrong_date_or_early_schedule_does_not_fetch(case):
    case.time = EARLY - timedelta(minutes=10)
    with pytest.raises(Unavailable, match="LATE"):
        case.source.observe("002112", SYMBOL, DAY)
    case.time = LATER
    assert reason(consume(case, scope(), day="2026-12-15")) == "WRONG_BASIS"
    assert not case.calls


def test_no_other_endpoint_or_share_can_be_requested(case):
    with pytest.raises(Unavailable, match="DENIED"):
        case.source.query(**{**receipts.request(SYMBOL, DAY), "api": "fund_daily"})
    with pytest.raises(Unavailable, match="WRONG_SHARE"):
        case.source.observe("002112", "980017.SZ", DAY)
    assert not case.calls


def test_bond_identity_never_falls_through_to_old_quote(case):
    target = scope()
    assert case.source.source_factory(target).supports("002112", "CLOSE:CBA00203")
    result = consume(case, target, "CBA00203")
    assert result["observations"]["identity_status"] == "OFFICIAL_MAPPING_REQUIRED"
    assert result["status"] == "ACCESS_REQUIRED" and not case.calls


def test_overseas_no_registry_keeps_concrete_reason(case):
    target = Scope(digest("owner"), "017437", "batch", "2026-12-17T07:00:00+08:00")
    assert case.source.source_factory(target).supports("017437", "CLOSE:NDX.US")
    result = consume(case, target, "NDX.US")
    assert result["status"] == "ACCESS_REQUIRED" and reason(result) == "NO_PERMISSION"
    assert not case.calls
