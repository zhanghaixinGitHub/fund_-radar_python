"""仅用内存中的授权、文档摘要和工单检查依赖拆分。"""

from copy import deepcopy

import pytest
from app.services import fund_008888_applicable_terms as terms
from app.services.direction_1d_protocol import digest
from app.services.fund_f03_rating import plan_rating, rating_gaps

h, e = terms.history, terms.exposure


@pytest.fixture
def sample():
    dates = h._calendar()
    grant, history = digest("grant"), digest("nav")
    checks = dict(fund_history=dict(fees="MONTHLY_TERMS_CHECKED", grant=grant, history=history,
                                    summary=h.SUMMARY, permitted_fields=[]))
    for key, members in (("peer_eligibility", (h.CODE, *h.PEERS)), ("theme_group", terms.documents.GROUP)):
        checks[key] = dict(source=terms.documents.SOURCE, status="CHECKED", review=[], as_of=h.AS_OF,
                           days=len(dates), members=list(members), frozen=e.MONTHLY, receipt=digest("receipt"),
                           grant=grant, nav_history=history)
    refs = dict(product=h.SUMMARY, prospectus=digest("prospectus"), catalog=digest("list"), quarterly=digest("Q3"))
    evidence = dict(version=h.SUMMARY, supporting=refs["prospectus"],
                    catalog=refs["catalog"], quarterly=refs["quarterly"])
    for key in terms.TRADE:
        checks[key] = dict(source=terms.documents.SOURCE, references=refs.copy(), status="NO_PERMISSION",
                           local_verification=dict(version=digest([h.AS_OF, key, evidence]),
                                                   status="PARTIAL", remaining="用途待核"))
    av = dict(_rating_checks=checks, peer_eligibility=True, theme_group=True, index_980017=dates)
    return av, dates


def _plan(av, dates):
    plan = plan_rating(h.CODE, "2026-12-21", available=av, peers=h.PEERS, month_end=h.AS_OF, sessions=dates)
    plan["maintenance"]["independent_checks"] = ["dividend"]
    return plan


def test_cost_keeps_both_missing_permissions_and_all_disclosure_work(sample):
    av, dates = sample
    plan = _plan(av, dates)
    frozen, before = deepcopy(av), deepcopy(plan)
    terms.adapt(plan, av, dates, h.PEERS)
    gap = rating_gaps(dict(plan=plan), "rating_cost", h.AS_OF)
    assert gap["missing"] == gap["dependencies"] == list(terms.TRADE)
    review = plan["maintenance"]["terms_review"]
    assert review["rating_cost"]["disclosure_pending"] and review["rating_cost"]["catalog_identity"]
    assert review["rating_product_detail"]["scored"] is False
    assert plan["maintenance"]["independent_checks"] == ["dividend", *terms.SEPARATE]
    assert all(k in plan["missing"] for k in terms.SEPARATE)
    assert av == frozen and plan["missing"] == before["missing"] and plan["ready"] is False
    assert plan["maintenance"]["checks"] == before["maintenance"]["checks"]
    for key, dependencies in plan["dependencies"].items():
        if key != "rating_cost":
            assert dependencies == before["dependencies"][key]
    once = deepcopy(plan)
    terms.adapt(plan, av, dates, h.PEERS)
    assert plan == once


@pytest.mark.parametrize("defect", ["month", "code", "peers", "calendar", "grant", "member", "receipt",
                                    "catalog", "version", "inconsistent", "unproven", "conflict", "malformed"])
def test_unbound_or_inconsistent_evidence_keeps_existing_dependencies(sample, defect):
    av, dates = sample
    checks, peers = av["_rating_checks"], h.PEERS
    cohort = checks["peer_eligibility"]
    if defect == "grant":
        cohort["grant"] = digest("changed")
    elif defect == "member":
        cohort["members"][0] = "008887"
    elif defect == "receipt":
        cohort.pop("receipt")
    elif defect == "catalog":
        checks["redemption_365"]["references"]["catalog"] = digest("correction")
    elif defect == "version":
        checks["purchase_fee"]["local_verification"]["version"] = digest("other")
    elif defect == "inconsistent":
        av["purchase_fee"] = True
    elif defect == "unproven":
        checks["purchase_fee"]["status"] = "CHECKED"
    elif defect == "conflict":
        checks["adjusted_return"] = dict(status="CHECKED", grant=cohort["grant"], cohort=digest("changed"))
    elif defect == "malformed":
        checks["redemption_365"]["local_verification"] = None
    plan = _plan(av, dates)
    if defect == "peers":
        peers = peers[:1]
    elif defect == "calendar":
        dates = dates[1:]
    elif defect == "month":
        plan["as_of"] = "2026-12-31"
    elif defect == "code":
        plan["fund_code"] = "002112"
    before = deepcopy(plan["dependencies"])
    terms.adapt(plan, av, dates, peers)
    assert plan["dependencies"] == before


def test_permission_for_one_fee_cannot_cover_the_other_or_annual_disclosure(sample):
    av, dates = sample
    checks = av["_rating_checks"]
    av["purchase_fee"] = True
    checks["fund_history"]["permitted_fields"] = ["purchase_fee"]
    checks["purchase_fee"]["status"] = "CHECKED"
    checks["purchase_fee"]["local_verification"].update(status="CHECKED", remaining="")
    plan = _plan(av, dates)
    terms.adapt(plan, av, dates, h.PEERS)
    assert rating_gaps(dict(plan=plan), "rating_cost", h.AS_OF)["missing"] == ["redemption_365"]
    assert "annual_operation_fee" in plan["missing"] and not plan["ready"]


@pytest.mark.parametrize("defect", ["", "grant", "purpose", "period", "one_report", "version", "theme"])
def test_combined_permission_is_limited_to_concentration(sample, defect):
    av, dates = sample
    checks = av["_rating_checks"]
    version = digest(["holdings", e.MONTHLY, e.REPORT_REFS, e.BOOK_REFS, e.PEER_REFS])
    row = checks["holdings"] = dict(source="CHIP_DISCLOSURE", as_of=h.AS_OF, version=version,
                                    grant=digest("permission"), source_count=2, status="CHECKED",
                                    local_verification=dict(status="CHECKED", version=digest("both"), remaining=""))
    av["holdings"] = True
    if defect == "grant":
        row["grant"] = None
    elif defect == "purpose":
        row["local_verification"]["status"] = "PARTIAL"
    elif defect == "period":
        row["as_of"] = "2026-10-30"
    elif defect == "one_report":
        row["source_count"] = 1
    elif defect == "version":
        row["version"] = digest("changed")
    elif defect == "theme":
        checks["theme_group"]["members"].pop()
    plan = _plan(av, dates)
    original = deepcopy(plan["dependencies"])
    terms.adapt(plan, av, dates, h.PEERS)
    if defect:
        assert plan["dependencies"]["rating_holdings"] == original["rating_holdings"]
    else:
        assert plan["dependencies"]["rating_holdings"] == ["holdings", "theme_group", "peer_holdings"]
    assert plan["dependencies"]["rating_product_detail"] == original["rating_product_detail"]
    assert set(terms.REPORTS) <= set(plan["missing"]) and "peer_holdings" in plan["missing"]
