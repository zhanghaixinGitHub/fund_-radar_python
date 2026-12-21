"""境外专项使用隔离原件和内存事务。没有线上授权、行情请求或生产写入。"""

from datetime import datetime
from hashlib import sha256
from types import SimpleNamespace

import pytest
from app.models.fund_evidence_v1 import usage
from app.repositories import fund_evidence_index as repo
from app.services import fund_evidence_index as index
from app.services.direction_1d_protocol import canonical, digest
from app.services.fund_evidence_workflow import EvidenceStore
from app.services.fund_f03_preparation import FactLayout
from app.services.fund_ready_overseas import (
    DOMAIN,
    PARSERS,
    OverseasAccess,
    OverseasReview,
    overseas_slots,
    overseas_tasks,
    register_response,
)
from app.services.fund_ready_overseas_sources import CODE, identity
from sqlalchemy import func, select

from test_fund_evidence_quotes import sample as sample

CUTOFF = "2026-12-17T07:00:00+08:00"
DAY = "2026-12-16"
CHECKED = "2026-12-17T07:05:00+08:00"
RECEIVED = "2026-12-17T05:30:00+08:00"
SCOPE = index.Scope(digest("owner"), CODE, "trial-1", CUTOFF)


def _stock(ticker="usNVDA.OQ", *rows):
    return canonical(dict(code=0, data={ticker: {"day": rows or [[DAY, 100, 101, 102, 99, 5]]}})).encode()


def _fx(currency="USD/CNY", value="7.1"):
    return canonical(dict(head=dict(rep_code="200"), data=dict(searchlist=[currency]),
                          records=[dict(date=DAY, values=[value])])).encode()


def _nav():
    return (f'<div id="product_title">纳斯达克精选C<em>017437</em></div>'
            f'<dl><dt>单位净值（{DAY}）</dt><dd><strong>1.123</strong></dd></dl>'
            f'<dl><dt>累计净值（{DAY}）</dt><dd><strong>1.233</strong></dd></dl>').encode()


def _real():
    return (f"<feed><entry><id>daily_treasury_real_yield_curve</id><NEW_DATE>{DAY}</NEW_DATE>"
            f"<updated>{DAY}T15:59:00-05:00</updated><TC_10YEAR>2.34</TC_10YEAR></entry></feed>").encode()


def _task(field="CLOSE:NVDA.US", day=DAY):
    return dict(field=field, fund_code=CODE, required_date=day, information_cutoff=CUTOFF)


@pytest.fixture
def controlled(sample):
    s, checks = sample, {}
    s.check.update(checked_at=CHECKED, received_at=RECEIVED, published_at=RECEIVED, available_at=RECEIVED)

    def recheck(scope, version, source):
        receipt, raw = s.consumer.recheck(scope, version, source)
        checks[receipt["check_locator"]] = raw
        return receipt, raw

    store = EvidenceStore(s.conn, s.consumer.read_raw, PARSERS, checks.__getitem__, s.consumer.read_publication,
                          s.consumer.authorize, lambda: datetime.fromisoformat(CHECKED))
    review = OverseasReview(SCOPE, store=store, recheck=recheck, raw_path=s.consumer.raw_path)

    def add(field="CLOSE:NVDA.US", raw=None, *, related=True, period=DAY):
        raw = raw or _stock()
        s.path.write_bytes(raw)
        s.versions[sha256(raw).hexdigest()] = raw
        version = register_response(s.conn, domain=DOMAIN, field=field, required_date=period, raw=raw,
                                    locator=digest(["request", raw]))
        entity = identity(field)[3]
        if related and not entity.startswith("fund:"):
            kind = {"index": "INDEX", "macro": "MACRO", "company": "HOLDING", "peer": "PEER"}[entity.split(":")[0]]
            index.add_relation(s.conn, domain=DOMAIN, subject="fund:017437", related=entity, kind=kind,
                               disclosed="2026-10-27T12:00:00+08:00", valid_from="2026-10-27", version=digest(entity))
        return version

    return SimpleNamespace(s=s, review=review, store=store, add=add)


@pytest.mark.parametrize("field,raw,collection,expected", [
    ("CLOSE:NVDA.US", _stock(), "closes", "NVDA.US"),
    ("CLOSE:NDX.US", _stock("us.NDX"), "closes", "NDX.US"),
    ("CLOSE:QQQ.US", _stock("usQQQ.OQ"), "closes", "QQQ.US"),
    ("FX", _fx(), "official_fx", "7.1"),
    ("US_REAL_YIELD", _real(), "macro", "2.34"),
    ("OVERSEAS_NAV", _nav(), "nav", "1.123"),
])
def test_registered_raw_recheck_readback_and_fact_layout(controlled, field, raw, collection, expected):
    c = controlled
    version = c.add(field, raw)
    row = c.review.consume(_task(field), scope=SCOPE)
    assert row["status"] == "REUSED_VERIFIED", row
    receipt, = c.review.receipts(SCOPE)
    ref, proof = index.inspect_use(c.s.conn, SCOPE, receipt)
    assert c.store.verify(SCOPE, receipt) == ref == row["evidence_index_ref"]
    assert ref["fact_version_id"] == version
    material = {receipt: dict(fact=repo.read_node(c.s.conn, version)["data"], published_at=proof["published_at"],
                              raw_sha256=proof["raw_sha256"])}
    facts, _ = FactLayout(overseas_slots(c.review.rows), ())(SCOPE, material)
    result = facts[collection]
    if collection == "macro":
        result = result["real_yield_pct"]
    elif collection != "nav":
        result, = result
    assert result.get("symbol") or result.get("value") or result.get("rate")
    assert (result.get("symbol") or result.get("value") or result.get("rate")) == expected
    assert result["source_ref"] == sha256(raw).hexdigest()
    assert result["published_at"] == index.stamp(RECEIVED)
    with pytest.raises(ValueError, match="DUPLICATE"):
        overseas_slots([row, row])


@pytest.mark.parametrize("field,raw", [
    ("CLOSE:NDX.US", _stock("usQQQ.OQ")), ("CLOSE:NVDA.US", _stock("usMETA.OQ")),
    ("CLOSE:NDX.US", _stock("usNDX.OQ")), ("CLOSE:NVDA.US", _stock("usNVDA.OQ", [DAY, 100, 101, 100, 99, 0])),
    ("CLOSE:NVDA.US", _stock("usNVDA.OQ", [DAY, 100, 101, 102, 99, 5], [DAY, 80, 80, 80, 79, 5])),
    ("CLOSE:NVDA.US", b'{"kind":"DISCOVERY"}'), ("FX", _fx("USD/CNH")), ("FX", _fx(value="710")),
    ("OVERSEAS_NAV", _nav().replace(b"017437", b"017436")), ("US_REAL_YIELD", b"<!DOCTYPE feed><feed/>"),
])
def test_wrong_input_cannot_register(controlled, field, raw):
    with pytest.raises(ValueError):
        controlled.add(field, raw)


@pytest.mark.parametrize("change,reason", [
    ("grant", "DENIED"), ("missing_relation", "RELATION_REQUIRED"), ("late", "LATE"), ("early", "LATE"),
    ("ambiguous", "AMBIGUOUS"), ("different_raw", "VERSION_CHANGED"), ("publication", "PUBLICATION_REQUIRED"),
    ("wrong_check", "RECHECK_REQUIRED"),
])
def test_fail_closed_and_no_accepted_usage(controlled, change, reason):
    x = controlled
    x.add(related=change != "missing_relation")
    if change == "grant":
        x.s.grant["allowed"] = False
    if change in {"early", "late"}:
        x.s.check["published_at"] = "2026-12-17T04:59:59+08:00" if change == "early" else "2026-12-17T07:00:01+08:00"
    if change == "ambiguous":
        x.add(raw=_stock("usNVDA.OQ", [DAY, 100, 102, 102, 99, 5]))
    if change == "different_raw":
        x.s.path.write_bytes(b"changed")
    if change == "publication":
        x.s.publication_override = b"other"
    if change == "wrong_check":
        x.s.check["binding"] = {**SCOPE.keys(), "batch_id": "other"}
    row = x.review.consume(_task(), scope=SCOPE)
    assert row["observations"]["reason"] == reason
    assert not x.review.receipts(SCOPE)
    assert x.s.conn.scalar(select(func.count()).select_from(usage)) == 0
    if change in ("grant", "missing_relation"):
        assert not x.s.reads


def _report():
    return dict(reports={CODE: dict(endDate="2026-09-30", publishedDate="2026-10-27", id="source",
                                    sourceUrl="https://test.invalid")}, watch=[dict(security="NVDA.US")])


@pytest.mark.parametrize("cutoff,dates", [
    (CUTOFF, {"2026-12-15", "2026-12-16"}),
    ("2026-12-16T00:30:00+08:00", {"2026-12-11", "2026-12-14"}),
    ("2026-11-28T07:00:00+08:00", {"2026-11-25", "2026-11-27"}),
])
def test_two_dates_are_derived_from_the_recorded_batch_not_local_today(cutoff, dates):
    s = index.Scope(digest("owner"), CODE, "new", cutoff)
    rows = overseas_tasks(s, _report())
    assert {r["required_date"] for r in rows if r["field"] == "CLOSE:NVDA.US"} == dates
    assert {r["required_date"] for r in rows if r["field"] == "CLOSE:NDX.US"} == dates
    assert [r["required_date"] for r in rows if r["field"] == "CLOSE:QQQ.US"] == [max(dates)]
    assert all(r["information_cutoff"] == cutoff for r in rows)


def test_wrong_report_or_scope_and_unverified_dates():
    report = _report()
    report["reports"][CODE]["publishedDate"] = "2026-12-17"
    with pytest.raises(ValueError):
        overseas_tasks(SCOPE, report)
    for name in ("NDX.US", "QQQ.US", "NVDA.SH"):
        with pytest.raises(ValueError):
            overseas_tasks(SCOPE, dict(_report(), watch=[dict(security=name)]))
    review = OverseasReview(SCOPE)
    with pytest.raises(ValueError, match="SCOPE"):
        review.consume(dict(_task(), information_cutoff="2026-12-17T00:30:00+08:00"), scope=SCOPE)
    assert review.consume(_task("VALUATION_CALENDAR"), scope=SCOPE)["status"] == "REVIEW_REQUIRED"
    assert review.consume(_task(day=None), scope=SCOPE)["status"] == "ACCESS_REQUIRED"
    stale = review.consume(_task(day="2026-12-14"), scope=SCOPE)
    assert stale["observations"]["reason"] == "NOT_RECENT_COMPLETED_SESSION"


def test_empty_isolated_registry_and_read_only_receipts(sample, tmp_path):
    access = OverseasAccess(sample.conn, directory=tmp_path, clock=lambda: CHECKED, budget=lambda: None)
    assert not access.permitted("FX")
    assert not access.has_check("0" * 64)
    with pytest.raises(ValueError):
        access.has_check("../checks")
    with pytest.raises(ValueError, match="UNVERIFIED"):
        access.recheck(SCOPE, "0" * 64, {})
    assert not (tmp_path / "overseas").exists()
