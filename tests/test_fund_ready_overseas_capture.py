"""境外共用原件登记、独立授权、同版查变和估值映射。测试只写临时目录。"""

from datetime import datetime
from hashlib import sha256

import pytest
from app.integrations.fund_publisher_samples import PAGES
from app.services import fund_ready_overseas_access as access
from app.services import fund_ready_overseas_capture as capture
from app.services.direction_1d_protocol import canonical, digest
from app.services.fund_evidence_index import domain_key
from app.services.fund_evidence_workflow import EvidenceStore
from app.services.fund_ready_overseas import DOMAIN, PARSERS, OverseasAccess, OverseasReview, map_valuations
from app.services.fund_ready_overseas_sources import CODE, RULE_DATE, RULE_HASH, RULE_URL
from app.services.original_downloads import _identities, lookup_original

from test_fund_ready_overseas import CHECKED, DAY, RECEIVED, SCOPE, _nav, _stock, _task
from test_fund_ready_overseas import controlled as controlled
from test_fund_ready_overseas import sample as sample


def _grant():
    return dict(version=digest("permission"), valid_from="2026-12-01T00:00:00+08:00",
                expires_at="2027-01-01T00:00:00+08:00", allowed=True, owner_hash=SCOPE.owner_hash,
                provider="FSFUND", resource="C_NAV", domain_key=domain_key(DOMAIN), fund_code=CODE, market="CN",
                entity="fund:017437", field="OVERSEAS_NAV", basis="OFFICIAL_UNIT_NAV", period=DAY, purpose="PREDICTION")


@pytest.mark.parametrize("change", ["none", "statement", "basis", "owner", "period", "retention"])
def test_structured_registry_scope_does_not_infer_rights(change):
    grant = _grant()
    permission = dict(use="AUTHORIZED_RESEARCH_REPLAY", recheck=True, store_original=change != "retention",
                      owner_hash=SCOPE.owner_hash if change != "owner" else digest("other"),
                      period_from="2026-12-01", period_through="2026-12-01" if change == "period" else DAY,
                      valid_from=grant["valid_from"], expires_at=grant["expires_at"],
                      permissions=[{k: grant[k] for k in ("fund_code", "purpose", "resource", "market", "entity",
                                                           "field", "basis")}])
    if change == "basis":
        permission["permissions"][0]["basis"] = "OTHER"
    registry = dict(source_id="test", retention_days=3, rate_limit_per_minute=1,
                    authorization_verified_at=grant["valid_from"],
                    license_scope="unknown" if change == "statement" else canonical(permission))
    result = access.registered_grant(SCOPE, grant, grant, "PREDICTION", registry)
    assert bool(result) == (change == "none")


@pytest.mark.parametrize("change", ["none", "same_request", "revoked", "future", "different", "mismatched_publication"])
def test_capture_requires_distinct_receipts_and_permission(sample, monkeypatch, tmp_path, change):
    raw = _nav()
    sample.path.write_bytes(raw)
    clock = lambda: datetime.fromisoformat(CHECKED)  # noqa: E731
    reader = OverseasAccess(sample.conn, directory=tmp_path, clock=clock, budget=lambda: None)
    consumer = EvidenceStore(sample.conn, reader.read_raw, PARSERS, reader.read_check, reader.read_publication,
                             reader.authorize, clock)
    requests, observed, reads = {}, {}, []
    for version in ("first", "observation"):
        request = dict(url=PAGES[CODE], version=version)
        requests[version] = request
        locator = _identities(request["url"], "html", None, version)[1]
        data = raw if change != "different" or version == "first" else raw.replace(b"1.123", b"1.122")
        stamp = RECEIVED if version == "first" else CHECKED
        if change == "future" and version == "first":
            stamp = CHECKED
        observed[locator] = (data, dict(received_at=stamp, sha256=sha256(data).hexdigest(), byte_count=len(data)))

    def read(locator, kind, limit):
        reads.append(locator)
        assert kind == "html"
        return observed[locator]

    def auth(*args):
        return None if change == "revoked" else _grant()

    def publication(source):
        return canonical(dict(provider=source["provider"], resource=source["resource"], published_at=RECEIVED,
                              raw_sha256=digest("other") if change == "mismatched_publication"
                              else source["raw_sha256"])).encode()

    monkeypatch.setattr(capture, "read_original_receipt", read)
    monkeypatch.setattr(access, "read_original_receipt", read)
    monkeypatch.setattr(reader, "authorize", auth)
    consumer = EvidenceStore(sample.conn, reader.read_raw, PARSERS, reader.read_check, reader.read_publication,
                             auth, clock)
    args = dict(field="OVERSEAS_NAV", required_date=DAY, original=requests["first"], read_publication=publication,
                refreshed=requests["first" if change == "same_request" else "observation"])
    if change != "none":
        with pytest.raises(ValueError):
            reader.capture(SCOPE, **args)
        if change == "revoked":
            assert reads == []
        assert not reader.root.exists()
        return
    version = reader.capture(SCOPE, **args)
    assert reader.capture(SCOPE, **args) == version
    review = OverseasReview(SCOPE, store=consumer, recheck=reader.recheck, raw_path=lambda source: sample.path)
    row = review.consume(_task("OVERSEAS_NAV"), scope=SCOPE)
    assert row["status"] == "REUSED_VERIFIED", row
    assert row["evidence_index_ref"]["fact_version_id"] == version
    assert len(list(reader.root.rglob("*.json"))) == 3


def test_real_prospectus_plus_same_day_nav_and_ndx_needed(controlled):
    found = lookup_original(RULE_URL, "html", 524288)
    if found is None:
        pytest.skip("该环境未挂载原轮受控招募书")
    x = controlled
    raw, _ = found
    version = x.add("US_VALUATION_RULE", raw, period=RULE_DATE)
    assert version and sha256(raw).hexdigest() == RULE_HASH
    rule = x.review.consume(_task("US_VALUATION_RULE", RULE_DATE), scope=SCOPE)
    assert rule["status"] == "REUSED_VERIFIED"
    assert x.review.consume(_task("VALUATION_CALENDAR"), scope=SCOPE)["status"] == "REVIEW_REQUIRED"
    x.add("CLOSE:NDX.US", _stock("us.NDX"))
    close = x.review.consume(_task("CLOSE:NDX.US"), scope=SCOPE)
    x.add("VALUATION_CALENDAR", _nav())
    actual = x.review.consume(_task("VALUATION_CALENDAR"), scope=SCOPE)
    assert actual["status"] == "REUSED_VERIFIED", actual
    facts = {"fund_code": CODE, "valuation_rule": {**rule["observations"], "source_ref": RULE_HASH},
             "valuation_dates": [actual["observations"]], "closes": [close["observations"]["quote"]]}
    mapped, = map_valuations(facts)["valuations"]
    assert mapped["trade_date"] == mapped["valuation_date"] == DAY and mapped["contract_version"] == RULE_HASH
    assert map_valuations(dict(facts, closes=[]))["valuations"] == []
    assert map_valuations(dict(facts, valuation_rule=None))["valuations"] == []
    assert map_valuations(dict(facts, closes=[dict(facts["closes"][0], symbol="QQQ.US")]))["valuations"] == []
