"""只用临时目录和合成数据复核 008888 的现行授权及跨版本比较。"""

import json
from contextlib import nullcontext
from datetime import datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace

import pytest
from app.services import fund_008888_benchmark as bench
from app.services import fund_exposure_common as common
from app.services.direction_1d_protocol import digest
from app.services.fund_evidence_index import Scope, stamp
from app.services.fund_f03_sources import Unavailable
from app.services.fund_stage4_rating_access import existing

AT = datetime.fromisoformat("2026-12-17T20:28:00+08:00")
CUTOFF = AT + timedelta(hours=1)
OLD = AT - timedelta(days=16)


def _payload(days):
    return {"code": 0, "data": {"fields": list(bench.QUERY["fields"]), "has_more": False,
                               "items": [["980017.SZ", d.replace("-", ""), 1234] for d in reversed(days)]}}


@pytest.fixture
def case(monkeypatch, tmp_path):
    days = bench._days()
    grant = dict(version=digest("current"), valid_from=stamp(AT - timedelta(days=1)), retention=365, rate=200)
    root = tmp_path / "shared"
    monkeypatch.setattr(bench.quotes, "ROOT", root)
    monkeypatch.setattr(common, "ROOT", root)
    monkeypatch.setattr(bench, "DEFAULT_DIRECTORY", tmp_path / "proofs")
    monkeypatch.setattr(bench, "owner_id", lambda: "owner")
    monkeypatch.setattr(bench, "now", lambda: AT)
    monkeypatch.setattr(bench, "storage_check", lambda since: None)
    session = SimpleNamespace(connection=lambda: None)
    monkeypatch.setattr(bench, "_session", lambda: nullcontext(session))
    monkeypatch.setattr(bench, "permission", lambda conn, when: dict(grant))
    monkeypatch.setattr(bench, "_existing", lambda *args: dict(status="NO_PERMISSION"))
    monkeypatch.setattr(bench, "get_settings", lambda: SimpleNamespace(
        tushare_api_url=bench.URL, tushare_token=SimpleNamespace(get_secret_value=lambda: "test-only")))
    refs = {name: {"acquired_at": OLD.isoformat()} for name in (bench.ISSUER, bench.INDEX)}
    levels = {d: Decimal(1234) for d in days}
    monkeypatch.setattr(bench, "_history", lambda _days: (
        refs, {d: Decimal(1) for d in days[:-38]}, dict.fromkeys(days[:623]), levels))
    calls, payload = [], _payload(days)
    common.save(root / "plan.json", {"maximum_provider_requests_per_command": 1})

    class Provider:
        source = dict(rate_limit_per_minute=200, retention_days=365)
        count, limit = 0, 1

        def query(self, **query):
            assert self.count == 0 and self.limit == 1 and query == bench.QUERY
            calls.append(("query", digest(query)))
            self.count += 1
            checksum, filename = common.blob(json.dumps(payload).encode(), "json")
            item = dict(**query, sha256=checksum, file=filename, received_at=AT.isoformat(),
                        expires_at=(AT + timedelta(days=365)).isoformat())
            common.save(root / "quote-receipt-versions" / (digest(item) + ".json"), item)
            common.save(root / "quote-receipts" / (digest(query) + ".json"), item)
            return payload, item

    monkeypatch.setattr(bench.quotes, "Provider", Provider)
    return SimpleNamespace(session=session, days=days, grant=grant, payload=payload,
                           calls=calls, root=root, levels=levels)


def _apply(case, *, at=CUTOFF, owner="owner", key=bench.INDEX):
    scope = Scope(digest(owner), bench.CODE, "isolated", at.isoformat())
    held = dict(dates=list(case.days), originals=[key], reason="HISTORICAL_GRANT_PENDING")
    available = {"_observations": {"index_980017": held}}
    bench.apply_existing(case.session, scope, at, case.days, available)
    return available


def test_default_is_read_only_and_38_are_the_only_unseen_dates(case):
    result = bench.run()
    assert result["sessions"] == result["index"]["observed"] == 726
    assert result["official"]["previous_overlap"] == 623
    assert result["official"]["observed"] == 688 and result["official"]["latest_observed"] == "2026-09-30"
    assert result["official"]["missing_dates"] == case.days[-38:]
    assert result["official"]["usable"] == result["index"]["usable"] == 0
    assert not result["ready"] and not result["network_requests"] and not case.calls
    assert not bench.DEFAULT_DIRECTORY.exists()
    assert "test-only" not in json.dumps(result)


def test_one_query_persists_license_and_real_entry_reopens_only_after_receipt(case, monkeypatch, historical_tushare):
    first = bench.acquire()
    assert first["network_requests"] == 1 and first["index"]["usable"] == 726
    assert first["index"]["historical_rights"] == "UNPROVEN"
    assert first["official"]["usable"] == 0 and not first["ready"]
    assert first["checks"]["index"]["conflicts"] == 0
    assert bench.acquire()["network_requests"] == 0
    assert case.calls == [("query", digest(bench.QUERY))]
    assert _apply(case, at=AT - timedelta(seconds=1))["_rating_checks"]["index_980017"]["status"] == "LATE"
    assert not _apply(case, owner="other").get("index_980017")
    assert not _apply(case, key="changed").get("index_980017")
    assert not _apply(case, at=AT + timedelta(days=365)).get("index_980017")
    from app.services import fund_stage4_rating_access as access

    monkeypatch.setattr(access, "_existing", lambda *args: dict(status="NO_PERMISSION"))
    scope = Scope(digest("owner"), bench.CODE, "isolated", CUTOFF.isoformat())
    available = _apply(case, at=AT - timedelta(seconds=1))
    existing(case.session, scope, CUTOFF, case.days, available)
    assert available["index_980017"] == case.days
    assert "index_980017" not in available["_observations"] and not available.get("official_benchmark")


def test_changed_authorization_cannot_relabel_a_cached_receipt(case, historical_tushare):
    bench.acquire()
    case.grant["version"] = digest("new")
    assert "index_980017" not in _apply(case)
    refused = bench.acquire()
    assert refused["acquisition"] == "REVISION_PENDING" and not refused["network_requests"]
    assert refused["index"]["usable"] == 0 and len(case.calls) == 1


def test_source_permission_denied_before_request(case, monkeypatch):
    def denied(conn, at):
        raise Unavailable("NO_PERMISSION")

    monkeypatch.setattr(bench, "permission", denied)
    result = bench.acquire()
    assert result["index"]["reason"] == "NO_PERMISSION" and not case.calls


def test_revocation_after_request_does_not_create_usable_proof(case, monkeypatch, historical_tushare):
    monkeypatch.setattr(bench, "_current", lambda: dict(case.grant, version=digest("new"))
                        if len(case.calls) == 1 else dict(case.grant))
    result = bench.acquire()
    assert result["network_requests"] == 1 and result["acquisition"] == "DENIED"
    assert "index_980017" not in _apply(case)


def test_same_calendar_but_one_revised_close_keeps_all_dates_on_hold(case, historical_tushare):
    case.payload["data"]["items"][0][2] += 1
    result = bench.acquire()
    assert result["index"]["reason"] == "CONFLICT" and result["index"]["usable"] == 0
    assert result["checks"]["index"]["conflicting_dates"] == [bench.END]
    assert "index_980017" not in _apply(case)
    assert bench.acquire()["network_requests"] == 0


def test_raw_bytes_must_match_receipt_on_every_read(case, historical_tushare):
    result = bench.acquire()
    bench.path_for(result["checks"]["index"]["original"]).write_bytes(b"{}")
    assert bench.run()["index"]["usable"] == 0


def test_disabled_index_does_not_start_a_benchmark_query(case):
    result = bench.acquire()
    assert result["acquisition"] == "PAID_API_DISABLED" and not result["network_requests"]
    assert not result["index"]["usable"] and not case.calls
    assert "index_980017" not in _apply(case)


@pytest.mark.parametrize("bad", ["duplicate", "wrong_code", "date", "row", "missing", "nan", "negative",
                                 "truncated", "fields", "boolean", "duplicate_key"])
def test_strict_response_rejects_invalid_rows_and_partial_ranges(bad):
    days = ["2026-11-27", bench.END]
    doc = _payload(days)
    data, rows = doc["data"], doc["data"]["items"]
    if bad == "duplicate":
        rows[1][1] = rows[0][1]
    elif bad == "wrong_code":
        rows[0][0] = "000171.SH"
    elif bad == "date":
        rows[0][1] = "20261201"
    elif bad == "row":
        rows[0].append(1)
    elif bad == "missing":
        rows.pop()
    elif bad in ("nan", "negative"):
        rows[0][2] = "NaN" if bad == "nan" else -1
    elif bad == "truncated":
        data["has_more"] = True
    elif bad == "fields":
        data["fields"][-1] = "pre_close"
    elif bad == "boolean":
        doc["code"] = False
    raw = json.dumps(doc).encode()
    if bad == "duplicate_key":
        raw = raw.replace(b'"code": 0', b'"code": 1,"code": 0')
    with pytest.raises(ValueError):
        bench._series(raw, days)
