"""隔离检查。授权只在内存构造，不访问真实账户、授权表或文件。"""

import json
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest
from app.services import fund_008888_formal_documents as docs
from app.services.direction_1d_protocol import digest
from app.services.fund_evidence_index import Scope

h, e = docs.history, docs.exposure
AT = datetime.fromisoformat("2026-12-20T00:30:00+08:00")
SCOPE = Scope(digest("test"), h.CODE, "test-only", AT.isoformat())
DAYS = [h.START, h.AS_OF]
RECEIVED = "2026-11-18T12:00:00+08:00"


def _grant(provider):
    apis = ["PRODUCT_SUMMARY"] if provider == "CHINAAMC" else ["NOTICE_CATALOG", "REPORT_BODY"]
    rules = [dict(fund_code=h.CODE, purpose="RATING", resource=api, entity="fund:" + h.CODE, market="CN",
                  field=key, basis="C_SHARE_FEES") for api in apis for key in h.FEES]
    if provider == "EASTMONEY_FUND":
        rules.extend(dict(fund_code=h.CODE, purpose="RATING", resource="REPORT_BODY", entity="fund:" + code,
                          market="CN", field=key, basis="DISCLOSED_NAV_WEIGHT") for code in (h.CODE, h.TARGET)
                     for key in ("holdings", "report" if code == h.CODE else "target_159995"))
    terms = dict(valid_from="2026-09-01T00:00:00+08:00", expires_at="2027-01-01T00:00:00+08:00",
                 owner_hash=SCOPE.owner_hash, use="AUTHORIZED_RESEARCH_REPLAY", store_original=True, recheck=True,
                 period_from=e.Q3, period_through=h.AS_OF, permissions=rules)
    return dict(source_id="test-only", source_code=provider, enabled=True, license_scope=json.dumps(terms),
                authorized_api_names=apis, authorization_verified_at="2026-08-01T00:00:00+08:00",
                retention_days=180, rate_limit_per_minute=3)


@pytest.fixture
def sample(monkeypatch):
    monkeypatch.setattr(docs, "now", lambda: AT)
    monkeypatch.setattr(h, "owner_id", lambda: "test")
    monkeypatch.setattr(h, "_calendar", lambda: DAYS)
    registry = {provider: _grant(provider) for provider in ("CHINAAMC", "EASTMONEY_FUND")}
    monkeypatch.setattr(h, "_rights", lambda session, at: (registry, SCOPE.owner_hash, at, AT))
    rows = [dict(TITLE="招募说明书", ID="s", PUBLISHDATEDesc=h.PUBLISHED),
            dict(TITLE="三季报", ID="q", PUBLISHDATEDesc="2026-10-27")]
    bodies = {"s": "基金合同的内容摘要", "q": "基金主代码008887联接C下属分级基金的交易代码008887008888"}
    files = {r["ID"]: dict(data=dict(art_code=r["ID"], notice_date=r["PUBLISHDATEDesc"], notice_title=r["TITLE"],
                                      notice_content=bodies[r["ID"]])) for r in rows}
    files["list"] = dict(Data=rows)
    refs = {k: dict(acquired_at=RECEIVED, published_on=v.get("data", {}).get("notice_date")) for k, v in files.items()}
    archive = SimpleNamespace(json=files.__getitem__, original=refs.__getitem__)
    inputs = dict(performance=dict(funds={h.CODE: dict(contract_report_ref="q")}),
                  current_catalog_refs=["list"], sources=refs)
    fees = dict(status="MONTHLY_TERMS_CHECKED", quarterly="q", catalog="list", version=h.SUMMARY,
                received_at=RECEIVED, supporting="s", purchase_pct="0", redemption_lt_7d_pct="1.50",
                redemption_365_pct="0", annual_operating_pct="0.90", service_pct="0.30")
    monkeypatch.setattr(h, "_inputs", lambda at: dict(r5_inputs=inputs))
    monkeypatch.setattr(h, "_archive", lambda *args: archive)
    monkeypatch.setattr(h, "_fees", lambda *args: fees)
    book = dict(basis="DISCLOSED_ONLY", full_portfolio=False, covered_pct="63.01", uncovered_pct="36.99",
                target_fund_pct="92.30", reports={
                    h.CODE: dict(version="q", received_at=RECEIVED, published_on="2026-10-27"),
                    h.TARGET: dict(version="etf", received_at=RECEIVED, published_on="2026-10-27")})
    monkeypatch.setattr(e, "_review", lambda *args: (book, None, inputs, None))
    links = {c: dict(as_of=e.Q3, target=e.PAIRS[c], target_pct="91.50") for c in h.PEERS}
    monkeypatch.setattr(docs.documents, "_cohort", lambda at: inputs)
    monkeypatch.setattr(e, "_peers", lambda *args: dict(quarter_funds=links,
                                                       same_index_missing_target_books=["159801", "159813"]))
    accepted = {*docs.REPORTS, *h.FEES}
    checks = {k: dict(source=docs.documents.SOURCE if k in (*h.FEES, "contract") else "CHIP_DISCLOSURE",
                      status="CHECKED" if k in accepted else "REVIEW_REQUIRED") for k in docs.FIELDS}
    available = dict.fromkeys(accepted, True)
    available["_rating_checks"] = checks
    return SimpleNamespace(available=available, checks=checks, registry=registry, rows=rows, links=links, book=book)


def _review(sample):
    docs.apply_existing(None, SCOPE, AT, DAYS, sample.available)
    return {k: row["local_verification"] for k, row in sample.checks.items()}


def test_checked_rights_do_not_make_contract_abstract_or_partial_peers_complete(sample):
    results = _review(sample)
    assert results == _review(sample)
    assert {k for k, v in results.items() if v["status"] == "CHECKED"} == {*docs.REPORTS, *h.FEES}
    assert "全文" in results["contract"]["remaining"] and "9 只" in results["peer_holdings"]["remaining"]
    assert "63.01%" in results["holdings"]["basis"] and "36.99%" in results["holdings"]["basis"]
    assert len({r["version"] for r in results.values()}) == len(docs.FIELDS)


@pytest.mark.parametrize("issue", ["none", "expired", "retention", "purpose", "late", "owner"])
def test_stale_results_do_not_certify_unlicensed_material(sample, issue):
    _review(sample)
    for record in sample.registry.values():
        terms = json.loads(record["license_scope"])
        if issue == "expired":
            terms["expires_at"] = AT.isoformat()
        elif issue == "retention":
            record["retention_days"] = 1
        elif issue == "purpose":
            for rule in terms["permissions"]:
                rule["purpose"] = "PREDICTION"
        elif issue == "late":
            terms["valid_from"] = AT.isoformat()
        elif issue == "owner":
            terms["owner_hash"] = digest("another")
        record["license_scope"] = json.dumps(terms)
    if issue == "none":
        sample.registry.clear()
    rows = _review(sample)
    assert all(row["status"] == "PARTIAL" and row["basis"] and row["remaining"] for row in rows.values())
    assert not set(docs.FIELDS).intersection(sample.available)


def test_only_authorized_fields_are_admitted_and_upstream_gaps_survive(sample):
    sample.registry.pop("CHINAAMC")
    sample.available.pop("report")
    sample.checks["report"]["status"] = "VERSION_REVIEW"
    rows = _review(sample)
    assert set(docs.FIELDS).intersection(sample.available) == {"holdings", "target_159995"}
    assert rows["report"]["status"] == "REVIEW_REQUIRED"
    assert all(rows[k]["status"] == "PARTIAL" for k in h.FEES)


def test_license_for_a_different_field_cannot_be_shared(sample):
    record = sample.registry["EASTMONEY_FUND"]
    terms = json.loads(record["license_scope"])
    terms["permissions"] = [rule for rule in terms["permissions"]
                            if (rule["field"], rule["resource"]) != ("redemption_365", "NOTICE_CATALOG")
                            and (rule["field"], rule["entity"]) != ("holdings", "fund:" + h.TARGET)]
    record["license_scope"] = json.dumps(terms)
    rows = _review(sample)
    assert rows["redemption_365"]["status"] == rows["holdings"]["status"] == "PARTIAL"
    assert set(docs.FIELDS).intersection(sample.available) == {*docs.REPORTS, *h.FEES} - {"redemption_365", "holdings"}


def test_reused_dictionary_cannot_repeat_prior_observations_after_owner_change(sample, monkeypatch):
    _review(sample)
    monkeypatch.setattr(h, "_rights", lambda *args: (sample.registry, digest("other"), AT, AT))
    docs.apply_existing(None, SCOPE, AT, DAYS, sample.available)
    assert all("local_verification" not in row for row in sample.checks.values())


@pytest.mark.parametrize("issue", ["correction", "wrong_article", "different_day", "duplicate"])
def test_catalog_conflict_reopens_checks_without_changing_independent_group(sample, issue):
    if issue == "correction":
        sample.rows.append(dict(TITLE="三季报更正", ID="x", PUBLISHDATEDesc="2026-10-28"))
    elif issue == "wrong_article":
        sample.rows[-1]["ID"] = "other"
    elif issue == "different_day":
        sample.rows[-1]["PUBLISHDATEDesc"] = "2026-12-01"
    else:
        sample.rows.append(sample.rows[-1])
    results = _review(sample)
    assert results["report"]["status"] == results["share_terms"]["status"] == "REVIEW_REQUIRED"
    assert not set(docs.FIELDS).intersection(sample.available)
    assert results["peer_holdings"]["status"] == "PARTIAL"


def test_wrong_quarter_or_missing_fee_document_do_not_invalidate_other_reports(sample, monkeypatch):
    sample.links[h.PEERS[0]]["as_of"] = e.H1
    monkeypatch.setattr(h, "_fees", lambda *args: (_ for _ in ()).throw(FileNotFoundError()))
    rows = _review(sample)
    assert rows["peer_holdings"]["status"] == rows["share_terms"]["status"] == "REVIEW_REQUIRED"
    assert set(docs.FIELDS).intersection(sample.available) == set(docs.REPORTS)


@pytest.mark.parametrize("issue", ["cutoff", "code", "owner", "calendar", "month"])
def test_wrong_scope_cannot_read_evidence_or_touch_existing_rows(sample, monkeypatch, issue):
    scope = Scope(digest("other") if issue == "owner" else SCOPE.owner_hash,
                  "002112" if issue == "code" else h.CODE, "test",
                  (AT - timedelta(seconds=1)).isoformat() if issue == "cutoff" else AT.isoformat())
    dates = {"month": ["2026-10-30"], "calendar": [h.AS_OF]}.get(issue, DAYS)
    monkeypatch.setattr(h, "_rights", lambda *args: pytest.fail("不得查询其他范围"))
    docs.apply_existing(None, scope, AT, dates, sample.available)
    assert all("local_verification" not in row for row in sample.checks.values())
