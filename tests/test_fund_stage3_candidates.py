"""第三阶段原件和自指核查。只用合成回执与独立小文件，不接生产或网络。"""

from datetime import timedelta

import pytest
from app.commands import fund_stage3_candidates as c
from app.services.direction_1d_protocol import digest

AFTER = c.CUTOFF + timedelta(hours=14)
SHA = "a" * 64


def grant(**overrides):
    return {c.TS: dict({"source_code": c.TS, "enabled": True, "authorization_verified_at": AFTER,
                        "license_scope": c.LICENSE, "rate_limit_per_minute": 1, "retention_days": 365,
                        "authorized_api_names": ["index_daily"]}, **overrides)}


def test_current_grant_not_backdated():
    source = {"source": c.TS, "api": "index_daily"}
    checked = c._access(source, grant(), AFTER)
    assert checked["state"] == "CURRENT_API_REGISTERED" and checked["cutoff_grant"] == "REGISTRY_AFTER_CUTOFF"
    assert c._access(source, grant(authorization_verified_at=c.CUTOFF), AFTER)["cutoff_grant"] == "NEEDS_FIELD_SCOPE"
    assert c._access(source, {}, AFTER)["state"] == "NO_MATCHING_REGISTRY"
    assert "license_scope" not in checked


@pytest.mark.parametrize("change", [
    {"authorized_api_names": ["daily"]}, {"enabled": False}, {"retention_days": 0}, {"rate_limit_per_minute": 0},
    {"authorization_verified_at": None}, {"authorization_verified_at": AFTER + timedelta(minutes=1)},
    {"license_scope": "UNKNOWN"}, {"authorization_verified_at": AFTER.replace(tzinfo=None)},
])
def test_unknown_scope_not_promoted(change):
    checked = c._access({"source": c.TS, "api": "index_daily"}, grant(**change), AFTER)
    assert checked["state"] == "SCOPE_UNVERIFIED" and checked["cutoff_grant"] == "NOT_PROVEN"


def test_receipt_cannot_hide_newer_version_or_different_article():
    article = "AN202610271830986930"
    params = c.announcement_params(article)
    source = {"url": c.BODY_URL, "article_id": article, "request_hash": digest([c.BODY_URL, params]),
              "sha256": SHA, "received_at": AFTER.isoformat()}
    ref = {"url": c.BODY_URL, "params": params, "file": "sources/" + SHA + ".json",
           "sha256": SHA, "received_at": c.CUTOFF.isoformat()}
    assert c._notice_receipt(source, ref)["earlier_than_ledger"]
    assert c._notice_receipt(source, {**ref, "sha256": "b" * 64})["same_request"] == "CHANGED_VERSION"
    for field, value in (("params", {}), ("url", "https://example.org"), ("file", "../outside.json")):
        with pytest.raises(ValueError, match="NOTICE_"):
            c._notice_receipt(source, {**ref, field: value})


def test_market_pointer_not_equivalent_to_original(tmp_path, monkeypatch):
    monkeypatch.setattr(c, "ROOT", tmp_path)
    monkeypatch.setattr(c, "DEFAULT_DIRECTORY", tmp_path)
    source = {"request_hash": SHA, "api": "index_daily", "receipt_hash": "b" * 64, "sha256": SHA}
    assert c._market(source) == {"pointer": "ABSENT", "first_receipt": "ABSENT"}
    current = tmp_path / "quote-receipts" / (SHA + ".json")
    current.parent.mkdir()
    current.write_text("{}", encoding="utf-8")
    monkeypatch.setattr(c, "_load", lambda path: {"locator": "bad"})
    assert c._market(source)["pointer"] == "DIFFERENT_VERSION"
    pointer = tmp_path / "first" / (SHA + ".json")
    pointer.parent.mkdir()
    pointer.write_text("{}", encoding="utf-8")
    with pytest.raises(ValueError, match="PREFETCH_LOCATOR"):
        c._market(source)
    with pytest.raises(ValueError, match="REQUEST_HASH"):
        c._market(dict(source, request_hash="../outside"))


@pytest.mark.parametrize("stamp,issue", [
    ("LATE_RECEIPT", "RECEIVED_AFTER_CUTOFF"), ("LATE_PRE_REQUEST_ONLY", "REQUEST_ONLY_AFTER_CUTOFF"),
])
def test_no_request_or_receipt_manufactures_public_time(stamp, issue):
    q = dict(type="QUOTE", field="CLOSE:abc", fund_code="008888", required_date="2026-12-15", ordinal=1,
             time=stamp, fact_hash=SHA, sha256=SHA, scope="REQUESTED_ONLY")
    sources = {SHA: dict(receipt_id="ref", current_access={"cutoff_grant": "NOT_PROVEN"})}
    out = c._candidate(q, sources)
    assert out["status"] == issue and out["accepted"] is False
    assert not out["checks"]["exact_public_time"]
    assert out["checks"]["scope"] == "REQUESTED_ONLY"


def test_derived_ledger_checked_against_each_row(tmp_path):
    folder = tmp_path / "batch"
    path = folder / "worker-evidence/017437/derived/cutoff-source-and-business-review.json"
    detail = dict(status="NEW_VERIFIED", public_sources=[{"published_date": c.DAY}], summary="x", next_source="y")
    row = dict(field="FX", fund_code="017437", required_date=c.DAY, evidence_ref=str(path), evidence_sha256=SHA,
               **detail)
    idx = {**row, "old_status": "NEW_VERIFIED", "top_hash": True, "self_ref": False}
    directory = dict(fund_code="017437", cutoff=c.CUTOFF.isoformat(), job_id="j", results_by_field={"FX": detail})
    checked = c._other_row(row, idx, 5, {"job_id": "j"}, folder, directory)
    assert not checked["accepted"] and checked["exact_public_times"] == 0 and checked["evidence"] == "DERIVED_ONLY"
    for change in (dict(summary="other"), dict(evidence_ref=str(folder / "other.json")), dict(public_sources=[])):
        with pytest.raises(ValueError, match="DERIVED"):
            c._other_row(dict(row, **change), idx, 5, {"job_id": "j"}, folder, directory)


def test_self_reference_and_inconsistent_path(tmp_path):
    row = dict(field="rating", fund_code="002112", required_date=c.DAY, status="NOT_ATTEMPTED",
               evidence_ref=str(tmp_path / "supplement-funds/002112.json"))
    idx = {**row, "old_status": row["status"], "top_hash": False, "self_ref": True}
    assert c._other_row(row, idx, 4, {}, tmp_path, {})["evidence"] == "SELF_ONLY"
    with pytest.raises(ValueError, match="SELF_REFERENCE"):
        c._other_row(row, idx, 4, {}, tmp_path / "other", {})


def test_non_public_records_have_no_external_scope():
    for field, status in (("VALUATION_CALENDAR", "WINDOW_ONLY"), ("advice_ledger", "ACCOUNT_ARCHIVE_CONFLICT"),
                          ("advice_funding", "FUNDING_VERSION_ONLY")):
        q = dict(type="CALENDAR" if field == "VALUATION_CALENDAR" else "PRIVATE_VERSION", field=field,
                 fund_code="002112", required_date=c.DAY, ordinal=1, fact_hash=SHA,
                 verification={"archive_current_flag": "CONFLICT"})
        out = c._candidate(q, {})
        assert out["status"] == status and not out["accepted"] and "source_sha256" not in out["checks"]


def test_bound_read_rejects_changed_or_oversize_inputs(tmp_path):
    path = tmp_path / "proof.json"
    path.write_bytes(b"{}")
    assert c._small(path, 2) == {}
    with pytest.raises(ValueError, match="LIMIT"):
        c._small(path, 1)
    with pytest.raises(ValueError, match="HASH"):
        c._small(path, 2, SHA)


def _synth():
    refs = [c._seal(dict(sha256=digest(i), current_access=dict(cutoff_grant="NOT_PROVEN"))) for i in range(8)]
    sources = {s["sha256"]: s for s in refs}
    candidates = []
    old = []
    other = []
    kinds = ["QUOTE"] * 100 + ["REPORT"] * 3 + ["CALENDAR"] * 2 + ["ACCOUNT"] * 4
    for n in range(203):
        raw = {"fund_code": "002112", "field": "f" + str(n), "required_date": c.DAY,
               "old_status": "REUSED_VERIFIED" if n < 109 else "NOT_ATTEMPTED"}
        old.append(raw)
        row = dict(raw, ordinal=n + 1, accepted=False)
        if n < 109:
            source = refs[n % 8]
            checks = {"source_sha256": source["sha256"], "receipt": source["receipt_id"], "matching_bytes": True,
                      "permission": "NOT_PROVEN", "exact_public_time": False, "corrections_verified": False}
            candidates.append(c._seal(dict(row, checks=checks, status="SAMPLE", kind=kinds[n])))
        else:
            other.append(c._seal(row))
    packet = {"rows": candidates, "other_rows": other, "version": c.VERSION, "production_accepted": 0,
              "input_sha256": {**c.replay.AUDITS, "f02-replay": c.PRIOR_HASH}, "cutoff": c.CUTOFF.isoformat(),
              "checked_at": AFTER.isoformat(), "sources": sources, "counts": {"SAMPLE": 109}}
    return {**packet, "report_id": digest(packet)}, {"rows": old}


@pytest.mark.parametrize("error", ["missing", "repeated", "status", "grant", "receipt", "accepted", "report"])
def test_summary_binds_all_original_keys_and_receipts(error):
    packet, index = _synth()
    assert c.verify(packet, index)
    row = packet["rows"][0]
    if error == "missing":
        packet["rows"].pop()
    elif error == "repeated":
        packet["other_rows"][0] = packet["other_rows"][1]
    elif error == "status":
        packet["other_rows"][0]["old_status"] = "NEW_VERIFIED"
    elif error == "grant":
        packet["sources"][row["checks"]["source_sha256"]]["current_access"]["cutoff_grant"] = "APPROVED"
    elif error == "receipt":
        row["checks"]["receipt"] = "unknown"
    elif error == "accepted":
        row["accepted"] = True
    else:
        packet["report_id"] = ""
    with pytest.raises(ValueError, match="STAGE3_"):
        c.verify(packet, index)
