"""临时目录验证网络查变、首收、隔离入库及重读。任何测试均不接触生产授权库或外网。"""

import json
from contextlib import nullcontext
from dataclasses import replace
from datetime import datetime, timedelta
from functools import partial
from hashlib import sha256
from types import SimpleNamespace

import httpx
import pytest
from app.services import fund_008888_sandbox_sources as source
from app.services import fund_008888_sandbox_sources_remote as remote
from app.services.direction_1d_protocol import canonical, digest
from app.services.fund_evidence_index import Scope
from app.services.fund_exposure_common import save
from app.services.fund_f03_sources import Unavailable
from tests import fund_008888_legacy_index as legacy

AT = datetime.fromisoformat("2026-12-21T17:00:00+08:00")
DAY = "2026-12-18"
PERIOD = "20261218"
SCOPE = Scope(digest("owner"), "008888", "fresh-test-a", "2026-12-21T00:30:00+08:00")
INDEX = "000300.SH"
SECRET = "fixture-private"


def _raw(query, *, last=101, rid="initial"):
    values = [query["params"]["ts_code"], PERIOD, last, 100, last - 100, 5000]
    return dict(code=0, request_id=rid, data=dict(has_more=False, count=1, fields=query["fields"], items=[values]))


@pytest.fixture
def case(tmp_path, monkeypatch):
    root, shared = tmp_path / "fresh", tmp_path / "readonly"
    root.mkdir()
    monkeypatch.setattr(source.chip.quotes, "ROOT", shared)
    monkeypatch.setattr(source, "ReadySources", partial(source.ReadySources, directory=shared / "first"))
    monkeypatch.setattr(source.chip, "_owner", lambda: SCOPE.owner_hash)
    monkeypatch.setattr(source.chip, "_session", lambda: nullcontext(SimpleNamespace(connection=lambda: None)))
    monkeypatch.setattr(source, "now", lambda: AT)
    monkeypatch.setattr(legacy, "now", lambda: AT)
    monkeypatch.setattr(remote, "now", lambda: AT)
    monkeypatch.setattr(remote, "get_settings", lambda: SimpleNamespace(
        tushare_api_url=source.chip.URL, tushare_token=SimpleNamespace(get_secret_value=lambda: SECRET)))
    row = dict(source_code=source.chip.TS, license_scope=source.chip.LICENSE, source_id="test", enabled=True,
               authorized_api_names=["index_daily"], authorization_verified_at=AT - timedelta(days=9),
               rate_limit_per_minute=60, retention_days=10)
    monkeypatch.setattr(legacy.indices, "registry", lambda conn: row)
    monkeypatch.setattr(legacy.indices, "reference", lambda code, symbol: dict(
        domain=legacy.indices.DOMAIN, subject="fund:" + code, related="index:" + symbol, kind="INDEX",
        valid_from=DAY, disclosed=(AT - timedelta(days=6)).isoformat(), version=digest([code, symbol])))
    query = legacy.indices.request(INDEX, DAY)
    raw = canonical(_raw(query)).encode()
    checksum = sha256(raw).hexdigest()
    first = dict(**query, sha256=checksum, file=f"raw/{checksum}.json",
                 received_at=(AT - timedelta(days=3)).isoformat(), expires_at=(AT + timedelta(days=7)).isoformat())
    (shared / "raw").mkdir(parents=True)
    (shared / first["file"]).write_bytes(raw)
    save(shared / "quote-receipt-versions" / (digest(first) + ".json"), first)
    pointer = dict(grant=legacy.indices.permission(None, AT)["version"], first_receipt=digest(first))
    local = dict(evidence_sha256=checksum, observations=dict(local_check=pointer), status="REUSED_VERIFIED")
    return SimpleNamespace(root=root, shared=shared, query=query, registry=row, first=first, local=local, raw=raw)


@pytest.mark.parametrize("mode", ["match", "tamper", "revoke", "cross_batch", "different", "late"])
def test_real_index_rules_in_private_database(case, mode, monkeypatch, historical_tushare_http):
    original = {p: p.read_bytes() for p in case.shared.rglob("*") if p.is_file()}
    requests = []

    def send(request):
        assert request.url == source.chip.URL and json.loads(request.content)["token"] == SECRET
        requests.append(request.url)
        return httpx.Response(200, json=_raw(case.query, last=102 if mode == "different" else 101, rid="changed"))

    if mode == "late":
        monkeypatch.setattr(remote, "now", lambda: AT + timedelta(days=1))
    with source._store(case.root, create=True) as (store, ready):
        def sign():
            return legacy._sign(httpx.MockTransport(send), case.root, store, ready, SCOPE, DAY, INDEX, case.local,
                                lambda: None)
        if mode in {"different", "late"}:
            with pytest.raises(Unavailable, match="VERSION_CHANGED|LATE"):
                sign()
            assert len(requests) == int(mode == "different")
            return
        result = sign()
    assert len(requests) == 1
    assert {p: p.read_bytes() for p in case.shared.rglob("*") if p.is_file()} == original
    assert all(SECRET.encode() not in p.read_bytes() for p in case.root.rglob("*") if p.is_file())
    with source._store(case.root) as (store, _):
        key = result["evidence_index_ref"]["receipt_id"]
        assert store.verify(SCOPE, key, publishing=AT) == result["evidence_index_ref"]
        if mode == "match":
            return
        if mode == "revoke":
            case.registry["enabled"] = False
        if mode == "tamper":
            next(case.root.glob("*.raw")).write_bytes(b"changed")
        scope = replace(SCOPE, batch_id="other") if mode == "cross_batch" else SCOPE
        with pytest.raises((ValueError, KeyError)):
            store.verify(scope, key, publishing=AT)


@pytest.mark.parametrize("bad", ["network", "rejected", "echo", "truncated", "empty", "wrong_field"])
def test_fetch_refuses_bad_wire_data_and_hides_secret(case, bad, historical_tushare_http):
    def send(request):
        if bad == "network":
            raise httpx.ReadTimeout(SECRET)
        data = _raw(case.query)
        if bad == "rejected":
            data.update(code=403, msg=SECRET)
        elif bad == "echo":
            data.update(msg=SECRET)
        elif bad == "truncated":
            data["data"]["has_more"] = True
        elif bad == "empty":
            data["data"]["items"] = []
        elif bad == "wrong_field":
            data["data"]["fields"] = ["wrong"]
        return httpx.Response(200, json=data)

    with httpx.Client(transport=httpx.MockTransport(send)) as client, pytest.raises(Unavailable) as exc:
        remote._body(client, case.query, SECRET, rate=45, before_send=lambda: None)
    assert SECRET not in str(exc.value) and not list(case.root.iterdir())


def test_no_real_directory_or_unsigned_local_copy(tmp_path):
    with pytest.raises(ValueError, match="BATCH_PATH"):
        source.collect(tmp_path / "daily-prediction-20261221-fund-008888", {}, guard=lambda: None)
    assert not list(tmp_path.iterdir())
    chosen = {field: (None, dict(status="NOT_ATTEMPTED")) for field in source.FIELDS}
    report = source._from_main(None, SCOPE, DAY, chosen, tmp_path)
    assert not report["verified"] and not report["checked"] and set(report["missing"]) == source.FIELDS
    assert all(row["status"] == "REVIEW_REQUIRED" and row["reason"] == "UNVERIFIED_FIRST_RECEIPT"
               for row in report["rows"])
    chosen["CLOSE:" + INDEX] = (None, dict(status="REUSED_VERIFIED"))
    with pytest.raises(ValueError, match="PRICE_MAIN_LEDGER"):
        source._from_main(None, SCOPE, DAY, chosen, tmp_path)
    assert not list(tmp_path.iterdir())
