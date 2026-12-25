"""个人 008888 账本证明。只用隔离样本、临时原件和只读替身。"""

from datetime import timedelta
from decimal import Decimal
from hashlib import sha256
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock

import pytest
from app.services import simulation_dividend_eid as svc
from app.services import simulation_recovery as recovery

from test_fund_008888_eid_div import _row
from test_fund_008888_eid_nav import raw
from test_fund_008888_eid_sync import AT, DAY, OWNER, SEEN, SOURCE, local  # noqa: F401

CODE = "008888"
MARK = dict(status="FAILED", message="DIVIDEND_EMPTY_UNRESOLVED")


@pytest.fixture
def case(local, tmp_path, monkeypatch):  # noqa: F811
    monkeypatch.setattr(svc, "HOME", tmp_path / "proofs" / "interval")
    monkeypatch.setattr(svc, "RECEIPTS", tmp_path / "proofs")
    monkeypatch.setattr(svc, "_owner", lambda: "account")
    monkeypatch.setattr(svc, "_account", lambda: (OWNER, DAY, {DAY}))
    monkeypatch.setattr(svc, "now", lambda: SEEN)
    monkeypatch.setattr(svc, "calendar", lambda: ([DAY], "official"))
    monkeypatch.setattr(recovery, "now", lambda: AT)
    local.reports = dict(status="NO_DISTRIBUTION_IN_REPORTS", start=str(svc.div.INCEPTION),
                         through="2026-06-30", count=3, proof="9" * 64)
    monkeypatch.setattr(svc.eid, "report_summary", lambda *_: local.reports)
    local.nav["aaData"][0]["totalNetValue"] = "1.2345"
    item = svc.price.parse(raw(local.nav), DAY, DAY, 0, SEEN)[0][0]
    local.row_nav = SimpleNamespace(nav_date=DAY, fund_code=CODE, unit_nav=item.unit_nav,
                                    accumulated_nav=item.accumulated_nav, content_hash=item.content_hash,
                                    source_id=local.row.source_id, ann_date=None, source_published_at=SEEN,
                                    adjusted_nav=None, accumulated_dividend=None, created_at=SEEN, updated_at=SEEN)
    local.before.last = DAY
    local.before.navs = [(local.row_nav, SOURCE)]
    local.session = Mock()
    local.session.get.return_value = SimpleNamespace(**MARK)
    local.session.scalar.return_value = None
    monkeypatch.setattr(svc.nav, "_snapshot", lambda *_: local.before)
    local.evidence = lambda: svc._evidence(svc._baseline(local.session, DAY), DAY, AT,
                                           transport=local.pages().transport)
    local.market = lambda: svc.for_market(local.session, CODE, local.before.navs, [], MARK)
    return local


def test_receive_replay_bind_exact_values_and_no_research_watermark(case):
    assert case.market() is None
    review = svc.eid.check_dividends(case.pages(), AT.date())
    assert len(case.calls) == 6 and review["status"] == "NO_MATCHING_NOTICE"
    proof, points = case.evidence()
    assert case.calls == ["fund_div"] * 6 + ["fund_nav"]
    assert proof["days"] == 1 and proof["observed_at"] == SEEN.isoformat()
    assert "dividends_verified_at" not in proof and "ann_date" not in proof
    row = points[0]
    value = f"{DAY}|1.2345|1.2345|{row.content_hash}|{int(SEEN.timestamp())}\n"
    assert proof["navs_sha256"] == sha256(value.encode()).hexdigest()
    key = svc._publish(proof)
    assert svc.signed_revision(case.session) == key
    view, prices = case.market()
    assert view["evidence_sha256"] == key and view["observed_at"] == SEEN
    assert prices == [(row, SOURCE)] and row.ann_date is None and row.source_published_at == SEEN
    assert svc.for_market(case.session, "008887", prices, [], MARK) is None
    assert svc.for_market(case.session, CODE, prices, [object()], MARK) is None
    assert svc.for_market(case.session, CODE, prices * 2, [], MARK) is None
    assert len(case.calls) == 7


@pytest.mark.parametrize("fault", ["grant", "owner", "start", "pending", "event", "sync", "changed", "expiry",
                                   "receipt", "pointer", "body", "original", "reports", "calendar"])
def test_replay_stops_on_change_never_redownloads(case, fault, monkeypatch):
    proof, _ = case.evidence()
    key = svc._publish(proof)
    if fault == "grant":
        case.before.grants.clear()
    elif fault == "owner":
        monkeypatch.setattr(svc, "_owner", lambda: "another")
    elif fault == "start":
        monkeypatch.setattr(svc, "_account", lambda: (OWNER, DAY - timedelta(days=1), set()))
    elif fault == "pending":
        monkeypatch.setattr(svc, "_account", lambda: (OWNER, DAY, {DAY - timedelta(days=1)}))
    elif fault == "event":
        case.session.scalar.return_value = CODE
    elif fault == "sync":
        case.session.get.return_value.message = "DIVIDEND_NOTICE_REVIEW"
    elif fault == "changed":
        case.row_nav.unit_nav = case.row_nav.accumulated_nav = Decimal("9.8765")
    elif fault == "expiry":
        monkeypatch.setattr(svc, "now", lambda: SEEN + svc.MAX_AGE)
    elif fault == "receipt":
        recovery._save(svc.RECEIPTS / (proof["receipts"][0][0] + ".json"), {})
    elif fault == "pointer":
        recovery._save(svc.HOME / "current.json", dict(sha256="9" * 64))
    elif fault == "body":
        recovery._save(svc.HOME / (key + ".json"), dict(proof, days=2))
    elif fault == "original":
        monkeypatch.setattr(svc.Pages, "_read_raw", lambda *_: b"changed")
    elif fault == "reports":
        case.reports["count"] = 2
    elif fault == "calendar":
        monkeypatch.setattr(svc, "calendar", lambda: ([DAY], "changed"))
    assert case.market() is None and svc.signed_revision(case.session) is None
    assert len(case.calls) == 7


@pytest.mark.parametrize("fault", ["code", "missing", "correction", "dividend", "memo", "split", "price",
                                   "wrong_source", "partial", "early", "reported", "no_control"])
def test_positive_controls_and_full_daily_nav_required(case, fault):
    if fault in {"code", "memo", "split", "price"}:
        case.nav["aaData"][0].update({"code": dict(code="008887"), "memo": dict(memo="份额折算"),
                                     "split": dict(splitRatio="1.05"), "price": dict(totalNetValue="1.28")}[fault])
    elif fault == "missing":
        case.nav.update(aaData=[], iTotalRecords=0, iTotalDisplayRecords=0)
    elif fault == "correction":
        case.docs["008887", svc.div.TEMP][0]["correctionsNum"] = 1
    elif fault == "dividend":
        case.docs["008887", svc.div.DIV].append(
            _row(777777, svc.div.DIV, "华夏国证半导体芯片ETF联接分红公告", str(DAY), str(DAY)))
    elif fault == "wrong_source":
        case.before.navs = [(case.row_nav, svc.nav.TS)]
    elif fault == "partial":
        case.before.navs = []
    elif fault == "early":
        transport = case.pages().transport
        with pytest.raises(svc.SourceIssue, match="RECEIPT_TIME"):
            svc._evidence(svc._baseline(case.session, DAY), DAY, AT,
                          transport=lambda *a: (*transport(*a)[:2], AT - timedelta(seconds=2)))
        return
    elif fault == "reported":
        case.reports["status"] = "REVIEW_REQUIRED"
    elif fault == "no_control":
        case.docs["008887", svc.div.CONTROL].clear()
    with pytest.raises((svc.SourceIssue, ValueError)):
        case.evidence()
    assert not (svc.HOME / "current.json").exists()


def _result():
    review = dict(status="NO_MATCHING_NOTICE", flags=[], through=str(AT.date()))
    return dict(fund_code=CODE, status="PARTIAL", nav_status="SUCCEEDED", dividend_status="EMPTY_UNRESOLVED",
                message=MARK["message"], latest_nav_date=str(DAY), read_back_at=SEEN.isoformat(),
                new_dividend_events=0, distribution_review=review, network_requests=6)


@pytest.mark.parametrize("change", [dict(new_dividend_events=1), dict(nav_status="PARTIAL"),
                                    dict(nav_conflicts=[str(DAY)]), dict(read_back_at=None), dict(status="BUSY",
                                    nav_status="BUSY"), dict(distribution_review=dict(flags=["correction"])),
                                    dict(dividend_status="DIVIDEND_NOTICE_REVIEW")])
def test_sync_immediately_revokes_and_keeps_first_failure(case, monkeypatch, change):
    proof, _ = case.evidence()
    key = svc._publish(proof)
    monkeypatch.setattr(svc, "collect", lambda **_: pytest.fail("不应联网"))
    row = dict(at=AT.isoformat(), result=dict(_result(), **change))
    state = dict(owner_hash=OWNER, funds={CODE: row})
    ledger = dict(owner_hash=OWNER, codes=[CODE])
    svc.after_sync(state, ledger, dict(attempted=[], network_requests=0), lambda: None)
    assert svc.signed_revision(case.session) == key
    svc.after_sync(state, ledger, dict(attempted=[CODE], network_requests=6), lambda: None)
    assert row["interval"]["status"] == "UNRESOLVED" and svc.signed_revision(case.session) is None
    svc._revoke("SECOND")
    removed = recovery._read(svc.HOME / "current.json")
    assert removed["reason"] == "EID_INTERVAL_SYNC_UNVERIFIED" and removed["previous_sha256"] == key
    assert recovery._read(svc.HOME / (key + ".json")) == proof


def test_sync_reuses_six_receipts_before_the_next_fund(case, tmp_path, monkeypatch):
    ledger = dict(owner_hash=OWNER, codes=[CODE, "other"], pending_orders=[])
    state = dict(owner_hash=OWNER, funds={})

    def collect(*, cutoff, budget):
        assert cutoff == AT and case.calls == ["fund_div"] * 6
        proof, _ = case.evidence()
        return dict(status="VERIFIED", network_requests=1, end=str(DAY), basis=svc.BASIS,
                    evidence_sha256=svc._publish(proof))

    def sync(code, *args, **kwargs):
        if code == CODE:
            svc.eid.check_dividends(case.pages(), AT.date())
            return _result()
        assert svc.current_pointer(state["funds"][CODE]["interval"])
        return dict(fund_code=code, status="BUSY", network_requests=0)

    monkeypatch.setattr(svc, "collect", collect)
    run = recovery._refresh(state, ledger, tmp_path, lambda: None, sync, eid_interval=svc.after_sync)
    assert run["network_requests"] == 7 and run["intervals_checked"] == [CODE]
    assert case.calls == ["fund_div"] * 6 + ["fund_nav"]


def test_account_scope_rechecks_binding_status_and_opening_day(monkeypatch):
    engine = MagicMock()
    connection = engine.connect.return_value.__enter__.return_value
    query = connection.execute.return_value.mappings.return_value.one_or_none
    monkeypatch.setattr(svc, "core_engine", lambda: engine)
    monkeypatch.setattr(svc, "_owner", lambda: "account")
    query.return_value = None
    with pytest.raises(svc.SourceIssue, match="OWNER"):
        svc._account()
    assert str(connection.execute.call_args_list[0].args[0]) == "SET TRANSACTION READ ONLY"
    sql, args = connection.execute.call_args.args
    assert args == dict(owner="account", code=CODE)
    assert "u.status='ACTIVE'" in str(sql) and "shares')::numeric>0" in str(sql)
    query.return_value = dict(opening=[DAY.year, DAY.month, DAY.day], first=DAY, pending=[DAY])
    assert svc._account() == (OWNER, DAY, {DAY})
    query.return_value["first"] = DAY - timedelta(days=1)
    with pytest.raises(svc.SourceIssue, match="START"):
        svc._account()
    assert engine.dispose.call_count == 3


def test_unfinished_attestation_does_not_leave_old_proof_active(case, monkeypatch):
    proof, _ = case.evidence()
    svc._publish(proof)
    row = dict(at=AT.isoformat(), result=_result())
    state = dict(owner_hash=OWNER, funds={CODE: row})
    ledger = dict(owner_hash=OWNER, codes=[CODE])
    monkeypatch.setattr(svc, "collect", Mock(side_effect=recovery.BudgetReached))
    with pytest.raises(recovery.BudgetReached):
        svc.after_sync(state, ledger, dict(attempted=[CODE], network_requests=6), lambda: None)
    assert svc.signed_revision(case.session) is None
    assert recovery._read(svc.HOME / "current.json")["reason"] == "EID_INTERVAL_TIME_LIMIT"
