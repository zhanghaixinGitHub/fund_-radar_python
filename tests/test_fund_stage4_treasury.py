"""D 盘短目录和内存索引演练。HTTP 只走临时模拟传输。"""

from datetime import datetime
from hashlib import sha256
from types import SimpleNamespace
from uuid import uuid4
from xml.sax.saxutils import escape

import httpx
import pytest
from app.models.fund import SourceRegistry
from app.services import fund_evidence_index as index
from app.services import fund_exposure_common as exposure
from app.services import fund_ready_overseas_access as access
from app.services import fund_stage4_treasury as treasury
from app.services.direction_1d_protocol import canonical, digest
from app.services.fund_ready_sources import ReadySources
from app.services.original_downloads import fetch_original, lookup_original
from sqlalchemy import text

from test_fund_ready_overseas import CHECKED, CUTOFF, DAY, RECEIVED, SCOPE, _task
from test_fund_ready_overseas import sample as sample

PUBLIC = "2026-12-17T05:21:00+08:00"
URL = treasury.REAL + "202612"
RAW = (
    f'<feed xmlns="http://www.w3.org/2005/Atom"><id>{escape(treasury.FEED_ID)}</id>'
    f'<title>DailyTreasuryRealYieldCurveRateData</title><entry><id>{escape(treasury.FEED_ID)}&amp;id=256</id>'
    f'<NEW_DATE>{DAY}T00:00:00</NEW_DATE><updated>2026-12-16T16:01:00-05:00</updated>'
    '<TC_10YEAR>2.34</TC_10YEAR></entry></feed>'
).encode()


@pytest.fixture
def case(tmp_path, sample, monkeypatch):
    root = tmp_path / ".local-runs" / "a"
    c = SimpleNamespace(conn=sample.conn, at=RECEIVED, calls=[], raw=RAW, status=200)
    c.clock = lambda: datetime.fromisoformat(c.at)
    monkeypatch.setattr(exposure, "ROOT", root)
    monkeypatch.setattr(access, "ROOT", root)
    monkeypatch.setattr(exposure, "now", c.clock)
    c.adapters = ReadySources(c.conn, directory=tmp_path / "p", budget=lambda: None, clock=c.clock)
    c.access = c.adapters.overseas

    def stream(method, url, **kw):
        assert method == "GET" and url == URL and kw["follow_redirects"] is False
        c.calls.append(url)
        return httpx.Client(transport=httpx.MockTransport(lambda _: httpx.Response(c.status, content=c.raw))).stream(
            method, url
        )

    monkeypatch.setattr(treasury.httpx, "stream", stream)
    c.run = lambda scope=SCOPE: treasury.maintain(c.adapters, scope, budget=lambda: None, clock=c.clock)
    c.permission = dict(
        use="AUTHORIZED_RESEARCH_REPLAY", store_original=True, recheck=True, owner_hash=SCOPE.owner_hash,
        period_from="2026-12-01", period_through="2026-12-31", valid_from="2026-12-01T00:00:00+08:00",
        expires_at="2027-01-01T00:00:00+08:00", collection=dict(treasury.COLLECTION),
        permissions=[dict(fund_code="017437", purpose="PREDICTION", resource="REAL_10Y", market="US",
                          entity="macro:TIPS_10Y", field="US_REAL_YIELD", basis="ACTUAL")],
    )

    def register():
        cols = ", ".join(col.name for col in SourceRegistry.__table__.columns)
        c.conn.exec_driver_sql("CREATE TABLE source_registry (" + cols + ")")
        c.conn.execute(text(
            "INSERT INTO source_registry (source_id,source_code,enabled,authorized_api_names,"
            "authorization_verified_at,retention_days,rate_limit_per_minute,license_scope) "
            "VALUES (:id,'UST',1,'[\"REAL_10Y\"]','2026-11-30T00:00:00+08:00',30,5,:license)"
        ), {"id": uuid4().hex, "license": canonical(c.permission)})

    def publish(raw=RAW, published=PUBLIC, **changes):
        sha = sha256(raw).hexdigest()
        proof = dict(provider="UST", resource="REAL_10Y", raw_sha256=sha, published_at=published)
        exposure.save(c.access._path("publication", digest(proof)), proof, share_materials=False)
        release = dict(period=DAY, url=URL, cutoff=CUTOFF, raw_sha256=sha, publication_proof=digest(proof),
                       verified_at=published)
        exposure.save(treasury.release_path(c.access, DAY, CUTOFF), {**release, **changes}, share_materials=False)

    c.register, c.publish = register, publish
    return c


def test_no_production_grant_or_no_version_evidence_means_no_request(case):
    result = case.run()
    assert result["reason"] == "NO_PERMISSION"
    assert len(result["quarter_valuations"]) == 3
    assert all(row["status"] == "REVIEW_REQUIRED" for row in result["quarter_valuations"])
    case.register()
    assert case.run()["reason"] == "PUBLICATION_REQUIRED"
    assert case.calls == []


@pytest.mark.parametrize("change", [
    {"collection": None}, {"collection": {**treasury.COLLECTION, "column": "BC_10YEAR"}},
    {"collection": {**treasury.COLLECTION, "automated_month_query": False}},
    {"store_original": False}, {"recheck": False}, {"owner_hash": digest("other")},
    {"period_from": "2026-12-16"}, {"period_through": "2026-12-15"},
    {"expires_at": CUTOFF}, {"valid_from": CUTOFF}, {"permissions": []},
])
def test_exact_period_use_and_automated_collection_required(case, change):
    case.permission.update(change)
    case.register()
    case.publish()
    assert case.run()["status"] == "PENDING" and case.calls == []


@pytest.mark.parametrize("change", [
    {"url": URL + "0"}, {"period": "2026-12-15"}, {"raw_sha256": digest("other")},
    {"published": CHECKED}, {"verified_at": CHECKED}, {"cutoff": CHECKED},
])
def test_no_unbound_or_late_release_proof(case, change):
    case.register()
    case.publish(**change)
    assert case.run()["status"] == "PENDING" and case.calls == []


def test_prefetch_and_recheck_reuse_in_same_batch_and_certify_with_disclosed_relation(case):
    case.register()
    case.publish()
    original = case.run()
    assert original["status"] == "COLLECTED", original
    assert case.run()["status"] == "REUSED" and case.calls == [URL]
    case.at = CHECKED
    checked = case.run()
    assert checked["status"] == "CAPTURED", checked
    assert checked["requests"] == 1 and checked["original"] != checked["observation"]
    assert checked["received_at"] == index.stamp(RECEIVED) and checked["observed_at"] == index.stamp(CHECKED)
    again = case.run()
    assert again["fact_version_id"] == checked["fact_version_id"] and again["requests"] == 0
    assert case.calls == [URL, URL]
    assert len(list((exposure.ROOT / "raw").glob("*.xml"))) == 1
    review = case.adapters.source_factory(SCOPE)
    assert review.consume(_task(treasury.FIELD), scope=SCOPE)["observations"]["reason"] == "RELATION_REQUIRED"
    index.add_relation(case.conn, domain=access.DOMAIN, subject="fund:017437", related="macro:TIPS_10Y", kind="MACRO",
                       disclosed="2026-10-27T12:00:00+08:00", valid_from="2026-10-27", version=digest("evidence"))
    accepted = review.consume(_task(treasury.FIELD), scope=SCOPE)
    assert accepted["status"] == "REUSED_VERIFIED", accepted
    assert accepted["observations"]["value"] == "2.34"
    assert accepted["evidence_index_ref"]["fact_version_id"] == checked["fact_version_id"]
    assert case.conn.in_transaction()


def test_post_cutoff_never_downloads_a_missing_first_copy(case):
    case.register()
    case.publish()
    case.at = CHECKED
    assert case.run()["reason"] == "LATE"
    assert case.calls == []


def test_same_raw_already_shared_keeps_its_actual_receipt_and_is_not_downloaded(case):
    case.register()
    case.publish()
    fetch_original(URL, "xml", treasury.LIMIT, lambda: RAW)
    case.at = "2026-12-17T06:00:00+08:00"
    result = case.run()
    assert result["status"] == "REUSED" and result["received_at"] == index.stamp(RECEIVED)
    assert case.calls == []


def test_revoked_after_prefetch_does_not_recheck_or_accept(case):
    case.register()
    case.publish()
    assert case.run()["status"] == "COLLECTED"
    case.conn.exec_driver_sql("UPDATE source_registry SET enabled=0")
    case.at = CHECKED
    assert case.run()["reason"] == "NO_PERMISSION" and case.calls == [URL]


def test_revision_is_not_registered_as_a_match(case):
    case.register()
    case.publish()
    assert case.run()["status"] == "COLLECTED"
    case.at, case.raw = CHECKED, RAW.replace(b"2.34", b"2.45")
    assert case.run()["reason"] == "VERSION_CHANGED"
    assert not (case.access.root / "observations").exists()
    assert lookup_original(URL, "xml", treasury.LIMIT, version=sha256(RAW).hexdigest())[0] == RAW


@pytest.mark.parametrize("bad", [
    RAW.replace(b"TC_10YEAR", b"BC_10YEAR"), RAW.replace(b"real_yield", b"nominal_yield"),
    RAW.replace(b"id=256", b"id=XYZ"), RAW.replace(b"2026-12-16T00", b"2026-11-16T00"),
    RAW.replace(b"</feed>", b'<link rel="next"/></feed>'), RAW.replace(b"16:01:00", b"17:31:30"),
    RAW.replace(b"2.34", b"NaN"), b"<!DOCTYPE feed><feed/>",
])
def test_bad_series_month_or_partial_table_never_archived(case, bad):
    case.register()
    case.publish(bad)
    case.raw = bad
    assert case.run()["status"] == "PENDING"
    assert lookup_original(URL, "xml", treasury.LIMIT, version=sha256(bad).hexdigest()) is None


@pytest.mark.parametrize(("status", "reason"), [(403, "DENIED"), (429, "RATE_LIMITED"), (503, "NETWORK_ERROR")])
def test_failed_fetch_is_bounded_and_shared_request_budget_blocks_an_immediate_retry(case, status, reason):
    case.register()
    case.publish()
    case.status = status
    assert case.run()["reason"] == reason
    assert case.run()["reason"] == ("DENIED" if status == 403 else "RATE_LIMITED")
    assert case.calls == [URL]


def test_new_batch_and_new_adapter_cannot_reset_the_shared_retry_limit(case, tmp_path):
    case.register()
    case.publish()
    case.status = 503
    assert case.run()["reason"] == "NETWORK_ERROR"
    other = index.Scope(SCOPE.owner_hash, SCOPE.fund_code, "different-batch", CUTOFF)
    case.adapters = ReadySources(case.conn, directory=tmp_path / "p", budget=lambda: None, clock=case.clock)
    case.at = "2026-12-17T05:40:00+08:00"
    assert case.run(other)["reason"] == "NETWORK_ERROR"
    case.at = "2026-12-17T06:00:00+08:00"
    assert case.run(other)["reason"] == "RETRY_LIMIT"
    assert len(case.calls) == 2
