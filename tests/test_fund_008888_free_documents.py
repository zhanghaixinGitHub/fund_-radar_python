"""只读定位和既有验收分别测试。不得借新公告倒填、借空响应推断零分红。"""

from copy import deepcopy
from datetime import datetime, timedelta

import pytest
from app.services import fund_008888_free_documents as docs
from app.services.direction_1d_protocol import calendar
from app.services.fund_008888_rating_documents import GROUP

AT = datetime.fromisoformat("2026-12-18T18:51:00+08:00")
DAYS = [str(d) for d in calendar()[0] if docs.history.START <= str(d) <= docs.history.AS_OF]


@pytest.fixture
def options(monkeypatch):
    monkeypatch.setattr(docs, "now", lambda: AT)
    meta = {k: dict(status="NO_PERMISSION", reason="需复用证明") for k in docs.FIELDS}
    for key in ("dividend", "dividend:012630", "dividend:012970"):
        meta[key].update(status="EX_DATE_CHECKED_NOTICE_AND_RIGHTS_REQUIRED", required_days=726, eligible_days=0,
                         directory_days=103, report_days=623, directory_rows=2621, event_hits=[], accepted=False)
    meta["peer_holdings"].update(quarter="2026-09-30", targets=["159801", "159813"], peers=["012630", "012970"])
    data = dict(_rating_checks=meta, _chip_review="RATING_REVIEW_V1", nav=DAYS, index_980017=DAYS,
                peer_eligibility=True, theme_group=True)
    data.update({"nav:" + p: DAYS for p in docs.history.PEERS})
    return dict(available=data, sessions=DAYS, month_end=docs.history.AS_OF, peers=docs.history.PEERS)


def test_routes_are_informational_and_keep_the_old_cutoff(options, monkeypatch):
    before = deepcopy(options)
    monkeypatch.setattr(docs, "_options", lambda at: pytest.fail("重复读账户"))
    out = docs.review(AT, options=options)
    assert options == before
    assert set(out) == set(docs.LABELS) - {"peer_benchmarks", "official_benchmark", "cash_rate",
                                          "theme_group", "peer_eligibility"}
    assert len(out) == 12
    for row in out.values():
        assert row["needs"] and row["free_access"] and not row["candidate_authorized"] and not row["admitted"]
        assert all(s["url"].startswith("https://") for s in row["sources"] + row["rights"])
        assert all(s.get("published_on", "") <= docs.history.AS_OF for s in row["sources"])
        assert all(s["scope"] for s in row["rights"])
    contract = out["contract"]
    assert contract["sources"][0]["published_on"] == "2025-04-19"
    assert contract["later_notices"][0]["published_on"] == "2026-12-15"
    assert contract["later_notices"][0]["after_month_end"] and not contract["observed"]["full_contract_verified"]
    assert {s["url"] for s in out["holdings"]["sources"]} >= {
        "https://fund.chinaamc.com/c/2026-10-27/1013755.shtml",
        "https://fund.chinaamc.com/c/2026-10-27/1013286.shtml"}
    assert out["holdings"]["observed"]["scope"] == "DISCLOSED_ONLY"
    assert out["peer_holdings"]["observed"]["targets"] == ["159801", "159813"]
    assert {s["share"] for s in out["peer_holdings"]["sources"] if "share" in s} == set(GROUP) - {"008888"}
    for field in docs.history.FEES:
        assert docs.history.SUMMARY_URL in {s["url"] for s in out[field]["sources"]}


def test_dividends_are_distinct_and_empty_results_do_not_prove_absence(options):
    rows = docs.review(AT, options=options)
    for k, symbol in (("dividend", "008888"), ("dividend:012630", "012630"), ("dividend:012970", "012970")):
        row = rows[k]
        actual = row["observed"]
        assert symbol in row["sources"][0]["name"] and symbol == actual["share"]
        assert actual["directory_days"] + actual["report_days"] == actual["required_days"] == 726
        assert actual["hits"] == actual["eligible_days"] == 0
        assert not actual["zero_inferred"] and not row["admitted"]
    del options["available"]["_rating_checks"]["dividend"]
    absent = docs.review(AT, options=options)["dividend"]
    assert absent["observed"]["hits"] is None and not absent["admitted"]


def test_link_report_evidence_does_not_prove_complete_lookthrough(options, monkeypatch):
    meta = options["available"]["_rating_checks"]["peer_holdings"]
    meta["references"] = docs.exposure.MONTHLY
    monkeypatch.setattr(docs.history, "_inputs", lambda at: {"r5_inputs": {}})
    q3 = {code: dict(target=docs.exposure.PAIRS[code], published_on="2026-10-27", version="xyz")
          for code in docs.history.PEERS}
    monkeypatch.setattr(docs.exposure, "_peers", lambda inputs, at: dict(quarter_funds=q3))
    row = docs.review(AT, options=options)["peer_holdings"]
    assert not row["admitted"] and row["observed"]["located_link_reports"] == q3
    meta["quarter"] = "2026-06-30"
    assert docs.review(AT, options=options)["peer_holdings"]["observed"]["located_link_reports"] == {}


def test_checked_flag_or_reference_alone_is_insufficient(options):
    data = options["available"]
    data["report"] = True
    data["_rating_checks"]["holdings"]["status"] = "CHECKED"
    rows = docs.review(AT, options=options)
    assert not rows["holdings"]["admitted"] and not rows["report"]["admitted"]
    data["holdings"] = True
    item = docs.review(AT, options=options)["holdings"]
    assert item["admitted"] and not item["candidate_authorized"] and not item["needs"]


@pytest.mark.parametrize("bad_time", [
    docs.REVIEW_FROM - timedelta(seconds=1), docs.history.NEXT_MONTH,
    AT + timedelta(seconds=1), AT.replace(tzinfo=None),
])
def test_old_future_and_different_month_cannot_use_new_review(bad_time, options):
    with pytest.raises(ValueError, match="CUTOFF"):
        docs.review(bad_time, options=options)


def test_live_position_and_current_business_version_are_required(monkeypatch, options):
    monkeypatch.setattr(docs, "owner_id", lambda: "test-only")
    states = iter([(False, "a"), (True, "a"), (True, "b"), (True, "b"), (True, "b")])

    def current(self, scope):
        assert scope.fund_code == "008888"
        positive, version = next(states)
        return dict(positive=positive, business_version=version)

    monkeypatch.setattr(docs.AccountReaders, "positions", current)
    monkeypatch.setattr(docs.AccountReaders, "rating_options", lambda self, scope: options)
    for problem in ("NO_POSITION", "POSITION_CHANGED"):
        with pytest.raises(ValueError, match=problem):
            docs.review(AT)
    assert len(docs.review(AT)) == 12
