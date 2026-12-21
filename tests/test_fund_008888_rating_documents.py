"""目录只补月评资格，原始报告、分红、实际排名、持仓证据分别验收。"""

from contextlib import nullcontext
from dataclasses import replace
from datetime import date, datetime, timedelta
from types import SimpleNamespace

import pytest
from app.integrations.tushare import TushareFundBasic
from app.services import fund_008888_rating_documents as docs
from app.services.direction_1d_protocol import ZONE, digest
from app.services.fund_evidence_index import Scope
from app.services.fund_f03_nav_source import Grant, SourceIssue

AT = datetime(2026, 12, 18, 19, tzinfo=ZONE)
OWNER = digest("test-owner")
GRANT = Grant(docs.TS, frozenset(("fund_nav", "fund_basic")), AT - timedelta(days=5), 200, 365, digest("test"))
DAYS = [docs.history.START, docs.history.AS_OF]


def _row(code):
    name = docs._THEMES[code]
    return TushareFundBasic(ts_code=code + ".OF", name=name + "ETF联接-C", management=code, market="O",
                            fund_type="股票型", status="L", found_date=date(2020, 11, 23),
                            invest_type="被动指数型", benchmark=name + "指数收益率×95%+银行活期存款利率(税后)×5%")


def _data():
    rows = {code: _row(code) for code in docs.GROUP}
    nav = {k: {d: SimpleNamespace(nav_date=date.fromisoformat(d), ann_date=date.fromisoformat(d))
               for d in DAYS} for k in rows if k not in docs.exposure.PAIRS}
    keys = ["nav", "nav:012630", "nav:012970"]
    detail = dict(grant=GRANT.fingerprint, checked_dates=dict.fromkeys(keys, len(DAYS)), history=digest("nav"))
    return rows, nav, {**{k: list(DAYS) for k in keys}, "_rating_checks": {"fund_history": detail}}


def _result(rows, nav, available):
    return docs._admission(rows, nav, DAYS, AT, available, GRANT)


@pytest.mark.parametrize("field,value", [
    ("ts_code", "008887.OF"), ("market", "E"), ("status", "D"), ("name", "芯片ETF联接-A"),
    ("name", "全球芯片ETF联接-C"), ("name", "港股芯片ETF联接-C"), ("name", "普通指数联接-C"),
    ("fund_type", "债券型"), ("invest_type", "增强指数型"), ("management", None),
    ("found_date", date(2023, 12, 1)), ("found_date", None), ("due_date", date(2026, 1, 1)),
    ("delist_date", date(2026, 6, 30)), ("benchmark", None),
    ("benchmark", "国证半导体芯片指数收益率×100%"), ("benchmark", "国证半导体芯片指数收益率×95%+活期存款利率(税前)×5%"),
    ("benchmark", "中证芯片产业指数收益率×95%+活期存款利率(税后)×5%"),
])
def test_bad_member_cannot_be_excluded_to_improve_cohort(field, value):
    rows, nav, available = _data()
    rows["012630"] = replace(rows["012630"], **{field: value})
    result = _result(rows, nav, available)
    assert result["identity_review"] == ["012630"] and not result["peer_eligibility"] and not result["theme_group"]


@pytest.mark.parametrize("key", ["nav", "nav:012630", "nav:012970"])
@pytest.mark.parametrize("problem", ["missing", "no_grant", "unverified"])
def test_same_index_coverage_requires_prior_verified_dates(key, problem):
    rows, nav, available = _data()
    if problem == "missing":
        available[key].pop()
    elif problem == "no_grant":
        available["_rating_checks"]["fund_history"]["checked_dates"][key] -= 1
    else:
        available["_observations"] = {key: {"dates": DAYS}}
    result = _result(rows, nav, available)
    assert not result["peer_eligibility"] and not result["theme_group"]


def test_same_company_does_not_count_twice():
    rows, nav, available = _data()
    rows["012630"] = replace(rows["012630"], management=rows["012970"].management)
    assert not _result(rows, nav, available)["peer_eligibility"]


@pytest.mark.parametrize("problem", ["missing", "late", "no_announcement"])
def test_unrelated_theme_gap_does_not_remove_valid_980017_members(problem):
    rows, nav, available = _data()
    code, day = "019633", DAYS[0]
    if problem == "missing":
        nav[code].pop(day)
    else:
        nav[code][day].ann_date = AT.date() if problem == "late" else None
    result = _result(rows, nav, available)
    assert result["peer_eligibility"] and not result["theme_group"] and result["nav_review"] == [code]


def test_different_grant_or_changed_group():
    rows, nav, available = _data()
    with pytest.raises(SourceIssue, match="GRANT_CHANGED"):
        docs._admission(rows, nav, DAYS, AT, available, replace(GRANT, fingerprint="other"))
    rows.pop("007301")
    with pytest.raises(SourceIssue, match="WRONG_COHORT"):
        _result(rows, nav, available)


@pytest.fixture
def receipts(monkeypatch, tmp_path):
    monkeypatch.setattr(docs, "ROOT", tmp_path)
    monkeypatch.setattr(docs, "now", lambda: AT)
    binding = docs._binding(GRANT, OWNER)
    first, seal = docs._paths(binding)
    first.touch()
    seal.touch()
    anchor = dict(binding=binding, started_at=(AT - timedelta(minutes=2)).isoformat())
    proofs = {"receipt": dict(received_at=(AT - timedelta(minutes=1)).isoformat())}
    result = dict(anchor=digest(anchor), proofs=proofs, checked_at=AT.isoformat())
    monkeypatch.setattr(docs, "read", lambda p: {first: anchor, seal: result}[p])
    monkeypatch.setattr(docs, "_collect", lambda *args: (None, None, proofs))
    return binding, result


def test_late_missing_mismatched_receipt_not_eligible(receipts, monkeypatch):
    binding, result = receipts
    assert docs._replay(GRANT, binding, AT)[-1] == result
    with pytest.raises(SourceIssue, match="AFTER_CUTOFF"):
        docs._replay(GRANT, binding, AT - timedelta(seconds=1))
    with pytest.raises(SourceIssue, match="NOT_COLLECTED"):
        docs._replay(GRANT, {**binding, "owner_hash": digest("another")}, AT)
    with pytest.raises(SourceIssue, match="SCOPE_OR_GRANT_CHANGED"):
        docs._replay(replace(GRANT, fingerprint=digest("renewed")), binding, AT)
    monkeypatch.setattr(docs, "_collect", lambda *args: (None, None, {}))
    with pytest.raises(SourceIssue, match="RECEIPT_CHANGED"):
        docs._replay(GRANT, binding, AT)


def test_tampered_raw_fails_closed(receipts, monkeypatch):
    def damaged(*args):
        raise RuntimeError("NAV_RAW_CHANGED")

    monkeypatch.setattr(docs, "_collect", damaged)
    with pytest.raises(SourceIssue, match="RECEIPT_CHANGED"):
        docs._replay(GRANT, receipts[0], AT)


def test_qualification_does_not_claim_dividends_fees_contract_or_holdings(monkeypatch):
    rows, nav, available = _data()
    checks = available["_rating_checks"]
    checks["holdings"] = dict(source="CHIP_DISCLOSURE", status="NO_PERMISSION")
    checks["peer_holdings"] = dict(source="CHIP_DISCLOSURE", status="REVIEW_REQUIRED")
    checks["target_159995"] = dict(status="CHECKED", version="other")
    checks["fund_history"].update(fees="MONTHLY_TERMS_CHECKED", summary=docs.history.SUMMARY)
    scope = Scope(OWNER, docs.CODE, "test-rating", AT.isoformat())
    source = dict(sources={"prospectus": dict(published_on=docs.history.PUBLISHED,
                                              title="联接基金招募说明书")},
                  current_catalog_refs=["catalog"], performance={"funds": {docs.CODE: {"contract_report_ref": "q3"}}})
    monkeypatch.setattr(docs, "now", lambda: AT)
    monkeypatch.setattr(docs, "_cohort", lambda *args: source)
    monkeypatch.setattr(docs.history, "_calendar", lambda: DAYS)
    monkeypatch.setattr(docs.history, "owner_id", lambda: "test-owner")
    monkeypatch.setattr(docs.history, "_grant_info", lambda _: GRANT)
    monkeypatch.setattr(docs, "_replay", lambda *args: (rows, nav, {"checked_at": AT.isoformat()}))
    docs.apply_existing(None, scope, AT, DAYS, available)
    assert {k for k, v in available.items() if v is True} == {"theme_group", "peer_eligibility"}
    assert checks["holdings"]["status"] == "NO_PERMISSION"
    assert checks["contract"]["status"] == checks["peer_holdings"]["status"] == "REVIEW_REQUIRED"
    assert checks["target_159995"] == dict(status="CHECKED", version="other")
    assert all(checks[key]["status"] == "NO_PERMISSION" for key in docs.history.FEES)
    assert all("references" in checks[key] for key in docs.history.FEES)
    assert checks["theme_group"]["days"] == len(DAYS)
    assert len(checks["theme_group"]["members"]) == 12
    assert len(checks["peer_eligibility"]["members"]) == 3
    monkeypatch.setattr(docs.history, "_grant_info", lambda _: None)
    docs.apply_existing(None, scope, AT, DAYS, available)
    assert not any(v is True for v in available.values())
    assert checks["peer_eligibility"]["issue"] == "NO_PERMISSION"


def test_catalog_requires_explicit_api_grant():
    with pytest.raises(SourceIssue, match="NO_PERMISSION"):
        docs._binding(replace(GRANT, apis=frozenset({"fund_nav"})), OWNER)
    assert docs.FIELDS["fund_basic"].split(",").count("benchmark") == 1


@pytest.mark.parametrize("count", [0, 2])
def test_duplicate_or_empty_response(count, monkeypatch):
    monkeypatch.setattr(docs, "_ts_rows", lambda *args, **kwargs: [{}] * count)
    with pytest.raises(SourceIssue, match="MISSING_OR_DUPLICATE_SHARE"):
        docs._table(None, docs.CODE)


def test_internal_retries_count_against_request_limit_and_no_partial_seal(tmp_path, monkeypatch):
    monkeypatch.setattr(docs, "now", lambda: AT)
    monkeypatch.setattr(docs, "ROOT", tmp_path)
    monkeypatch.setattr(docs, "check_storage", lambda: None)
    monkeypatch.setattr(docs, "_owner", lambda: OWNER)
    monkeypatch.setattr(docs, "_session", nullcontext)
    monkeypatch.setattr(docs.history, "_grant_info", lambda s: GRANT)
    monkeypatch.setattr(docs, "_cohort", lambda at: None)
    monkeypatch.setattr(docs, "_current_grant", lambda *args: True)
    monkeypatch.setattr(docs, "get_engine", object)
    monkeypatch.setattr(docs, "file_write_lock", lambda *a, **k: nullcontext())
    anchor = dict(binding=docs._binding(GRANT, OWNER), started_at=AT.isoformat())
    monkeypatch.setattr(docs, "save", lambda *a, **k: pytest.fail("no partial evidence"))
    monkeypatch.setattr(docs, "read", lambda p: anchor)
    first, seal = docs._paths(anchor["binding"])
    first.touch()
    sent, closed = [], []

    def repeated(api, params, *, rate, before_request):
        for _ in range(22):
            before_request()
            sent.append(api)

    client = SimpleNamespace(close=lambda: closed.append(True), read_market_page=repeated)
    monkeypatch.setattr(docs, "TushareFundSyncService", lambda: client)
    monkeypatch.setattr(docs, "_collect", lambda grant, start, guard, fetch: fetch(grant, docs.API, {}))
    with pytest.raises(SourceIssue, match="REQUEST_LIMIT"):
        docs.acquire()
    assert len(sent) == 21 and closed == [True] and not seal.exists()
