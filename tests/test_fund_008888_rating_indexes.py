"""同类指数价格与合同基准分开；目录、实收、授权与原件必须一起成立。"""

import json
from contextlib import nullcontext
from copy import deepcopy
from datetime import datetime, timedelta
from hashlib import sha256
from types import SimpleNamespace

import pytest
from app.services import fund_008888_rating_indexes as idx
from app.services.direction_1d_protocol import ZONE, digest
from app.services.fund_evidence_index import Scope, stamp

AT = datetime(2026, 12, 18, 20, tzinfo=ZONE)
DAYS = [idx.history.START, idx.history.AS_OF]
SYMBOL = "000685.SH"
OWNER = digest("owner")
GRANT = dict(version=digest("grant"), valid_from=stamp(AT - timedelta(days=1)), retention=365, rate=200)
CTX = dict(owner_hash=OWNER, grant=GRANT, catalog=digest("catalog"), basis="PRICE_COMPONENT_ONLY",
           purpose="RATING", field="peer_benchmarks", share="C")


def _document(api, symbol=SYMBOL):
    query = idx._query(symbol, api)
    market, title, _ = idx.EXPECTED[symbol]
    items = ([[symbol, "简称", title, market]] if api == idx.BASIC else
             [[symbol, d.replace("-", ""), 1234.56] for d in reversed(DAYS)])
    return {"code": 0, "data": {"fields": query["fields"], "items": items, "has_more": False}}


def _encode(payload):
    return json.dumps(payload, ensure_ascii=False).encode()


@pytest.mark.parametrize("symbol", list(idx.EXPECTED))
def test_index_candidate_and_verified_same_symbol(symbol):
    for api in (idx.BASIC, idx.DAILY):
        doc = _document(api, symbol)
        idx._parse(symbol, api, _encode(doc), DAYS)
        assert idx._query(symbol, api)["params"]["ts_code"] == symbol
    assert idx._query(symbol, idx.DAILY)["params"] == dict(
        ts_code=symbol, start_date="20231130", end_date="20261130")


@pytest.mark.parametrize("symbol", ["980017.SZ", "000685.CSI", "000300.SH", "990001.SZ"])
def test_other_codes_excluded(symbol):
    with pytest.raises(ValueError):
        idx._query(symbol, idx.DAILY)


@pytest.mark.parametrize("field,bad", [(0, "000685.CSI"), (1, ""), (2, "科创芯片"),
                                       (2, "上证科创板芯片全收益指数"), (3, "CSI")])
def test_wrong_identity(field, bad):
    doc = _document(idx.BASIC)
    doc["data"]["items"][0][field] = bad
    with pytest.raises(ValueError):
        idx._parse(SYMBOL, idx.BASIC, _encode(doc), DAYS)


@pytest.mark.parametrize("field,bad", [(0, "000685.CSI"), (1, "20231130"), (1, "2023-11-30"), (1, "20261129"),
                                       (2, 0), (2, -1), (2, True), (2, float("nan")), (2, "3000")])
def test_wrong_history(field, bad):
    doc = _document(idx.DAILY)
    doc["data"]["items"][0][field] = bad
    with pytest.raises(ValueError):
        idx._parse(SYMBOL, idx.DAILY, _encode(doc), DAYS)


@pytest.mark.parametrize("api", [idx.BASIC, idx.DAILY])
@pytest.mark.parametrize("problem", ["empty", "extra", "truncated", "wrong_fields", "rejected", "duplicate_field"])
def test_ambiguous_or_incomplete(api, problem):
    doc = _document(api)
    table = doc["data"]
    if problem == "empty":
        table["items"] = []
    elif problem == "extra":
        table["items"].append(table["items"][0])
    elif problem == "truncated":
        table["has_more"] = True
    elif problem == "wrong_fields":
        table["fields"] = list(reversed(table["fields"]))
    elif problem == "rejected":
        doc["code"] = False
    raw = _encode(doc)
    if problem == "duplicate_field":
        raw = b'{"code":0,' + raw[1:]
    with pytest.raises(ValueError):
        idx._parse(SYMBOL, api, raw, DAYS)


@pytest.mark.parametrize("market", ["CSI", "SSE", "SZSE"])
def test_discovery_is_bound_to_exact_number_and_market(market):
    binding = idx._lookup(CTX, market)
    assert binding["query"]["params"] == dict(symbol="990001", market=market)
    doc = _document(idx.BASIC, "990001.CSI")
    row = doc["data"]["items"][0]
    row[3] = market
    assert idx._matches(_encode(doc), binding) == [row[0]]
    row[2] = "名称不符"
    assert idx._matches(_encode(doc), binding) == []
    row[0] = "990002.CSI"
    with pytest.raises(ValueError):
        idx._matches(_encode(doc), binding)


@pytest.fixture
def packets(monkeypatch):
    files, blobs, receipts = {}, {}, {}
    monkeypatch.setattr(idx, "now", lambda: AT)
    monkeypatch.setattr(idx, "location_exists", lambda path: path in files)
    monkeypatch.setattr(idx, "read", lambda path: files[path])
    monkeypatch.setattr(idx, "original_bytes", lambda path, *, expected_hash: blobs[expected_hash])
    monkeypatch.setattr(idx, "receipt", lambda key: receipts[key])
    monkeypatch.setattr(idx, "_owner", lambda: OWNER)
    monkeypatch.setattr(idx.history, "_calendar", lambda: DAYS)
    monkeypatch.setattr(idx, "_context", lambda *a: CTX)
    proofs = idx.Proofs(idx.DEFAULT_DIRECTORY)
    for symbol in idx.EXPECTED:
        identity = None
        for api in (idx.BASIC, idx.DAILY):
            binding = idx._binding(CTX, symbol, api, identity)
            raw = _encode(_document(api, symbol))
            key = sha256(raw).hexdigest()
            blobs[key] = raw
            item = dict(**binding["query"], file=f"raw/{key}.json", sha256=key, received_at=AT.isoformat(),
                        expires_at=(AT + timedelta(days=365)).isoformat())
            receipts[digest(item)] = deepcopy(item)
            evidence = dict(binding=binding, item=item, started_at=AT.isoformat(), checked_at=AT.isoformat())
            files[proofs.path(idx.SECTION, digest(binding))] = evidence
            identity = digest(evidence)
    return proofs, files, blobs, receipts


@pytest.mark.parametrize("problem", ["owner", "grant", "purpose", "field", "original", "expires", "query",
                                     "start", "checked", "cutoff", "late", "changed_receipt", "missing"])
def test_replay_checks_original_cutoff_and_purpose(packets, problem):
    proofs, files, blobs, receipts = packets
    binding = idx._binding(CTX, SYMBOL, idx.BASIC, None)
    path = proofs.path(idx.SECTION, digest(binding))
    ev = files[path] = deepcopy(files[path])
    cutoff = AT
    if problem in ("owner", "grant", "purpose", "field"):
        ev["binding"]["owner_hash" if problem == "owner" else problem] = "other"
    elif problem == "original":
        blobs[ev["item"]["sha256"]] += b" "
    elif problem == "expires":
        ev["item"]["expires_at"] = AT.isoformat()
    elif problem == "query":
        ev["item"]["params"]["ts_code"] = "other"
    elif problem == "start":
        ev["started_at"] = (AT - timedelta(days=2)).isoformat()
    elif problem == "checked":
        ev["checked_at"] = (AT - timedelta(seconds=1)).isoformat()
    elif problem == "cutoff":
        cutoff = AT - timedelta(seconds=1)
    elif problem == "late":
        ev["item"]["received_at"] = (AT + timedelta(minutes=1)).isoformat()
    elif problem == "changed_receipt":
        binding = idx._binding(CTX, SYMBOL, idx.DAILY, digest(ev))
        row = files[proofs.path(idx.SECTION, digest(binding))]
        receipts[digest(row["item"])]["sha256"] = "other"
    else:
        files.pop(path)
    with pytest.raises(ValueError):
        idx._read(proofs, binding, cutoff, DAYS)


def _options():
    return {"_rating_checks": {
        "peer_benchmarks": dict(source="CHIP_DISCLOSURE", status="REVIEW_REQUIRED",
                                references=idx.docs.exposure.MONTHLY),
        "theme_group": dict(status="CHECKED", receipt=CTX["catalog"])}}


def test_all_prices_never_promote_composite_and_no_network(packets, monkeypatch):
    monkeypatch.setattr(idx.quotes.Provider, "query", lambda *a, **kw: pytest.fail("network"))
    options = _options()
    scope = Scope(OWNER, idx.CODE, "read", AT.isoformat())
    for _ in range(2):
        idx.apply_existing(None, scope, AT, DAYS, options)
        row = options["_rating_checks"]["peer_benchmarks"]
        assert row["index_components"]["price_series"] == 5
        assert row["index_components"]["composite_verified"] is False
        assert "peer_benchmarks" not in options and row["status"] == "REVIEW_REQUIRED"
    packets[1].clear()
    idx.apply_existing(None, scope, AT, DAYS, options)
    assert options == _options()


@pytest.mark.parametrize("problem", ["code", "owner", "days", "receipt", "cutoff", "theme", "month", "frozen"])
def test_existing_does_not_change_unrelated_scope(packets, problem):
    options = _options()
    checks = options["_rating_checks"]
    if problem == "receipt":
        checks["theme_group"]["receipt"] = "other"
    if problem == "theme":
        checks["theme_group"]["status"] = "REVIEW_REQUIRED"
    if problem == "frozen":
        checks["peer_benchmarks"]["references"] = "different"
    snapshot = deepcopy(options)
    scope = Scope(OWNER if problem != "owner" else digest("other"), "002112" if problem == "code" else idx.CODE,
                  "read", (AT - timedelta(seconds=1) if problem == "cutoff" else AT).isoformat())
    days = DAYS[1:] if problem == "days" else DAYS[:-1] if problem == "month" else DAYS
    idx.apply_existing(None, scope, AT, days, options)
    assert options == snapshot


def test_acquire_reuses_every_packet_without_fetch(packets, monkeypatch):
    monkeypatch.setattr(idx, "check_storage", lambda: None)
    monkeypatch.setattr(idx, "_session", lambda: nullcontext(None))
    monkeypatch.setattr(idx, "_verify", lambda context: None)
    monkeypatch.setattr(idx, "get_settings", lambda: SimpleNamespace(
        tushare_api_url=idx.URL, tushare_token=SimpleNamespace(get_secret_value=lambda: "test")))
    monkeypatch.setattr(idx.quotes, "Provider", lambda: SimpleNamespace(
        limit=5, count=0, source=dict(rate_limit_per_minute=200, retention_days=365)))
    monkeypatch.setattr(idx.httpx, "Client", lambda **kwargs: nullcontext(None))
    monkeypatch.setattr(idx, "query_lock", lambda *args: nullcontext(None))
    monkeypatch.setattr(idx, "attempt", lambda *a, **kw: pytest.fail("network"))
    report = idx.acquire()
    assert report["network_requests"] == report["production_writes"] == 0 and not report["published"]
    assert report["components"]["price_series"] == 5
