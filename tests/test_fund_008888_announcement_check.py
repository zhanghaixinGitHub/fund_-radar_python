"""隔离复验公告查变、原件和正式建议之间的绑定，不访问网络、数据库或原批次。"""

from copy import deepcopy
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
from app.services import fund_008888_announcement_check as check
from app.services import fund_008888_auto_account as account
from app.services import fund_008888_auto_receipts as receipts
from app.services import fund_008888_sandbox_release_advice as sandbox
from app.services import fund_daily_advice as saved_advice
from app.services import fund_daily_quality, fund_rating
from app.services import fund_daily_quality_readback as quality
from app.services.direction_1d_protocol import digest
from app.services.fund_daily_advice import announcement_readback
from app.services.fund_daily_analysis import PERIODS
from app.services.fund_daily_commander import identity
from app.services.fund_daily_scope import select_single_holding
from app.services.fund_daily_supplements import task_key
from app.services.fund_exposure_common import read, save
from app.services.fund_f03_preparation import scope_of
from app.services.prediction_window_v2 import window

CODE = "008888"
DAY = "2026-12-24"
CUTOFF = datetime.fromisoformat(DAY + "T00:30:00+08:00")
AT = CUTOFF + timedelta(minutes=6)
EARLIER = (CUTOFF - timedelta(days=1)).isoformat()
SYMBOLS = [str(600000 + n) for n in range(10)]


def _facts():
    proof = dict(directory_id="entry", directory_public_time_hint=EARLIER, listed=EARLIER[:10], received=EARLIER)
    per = {s: dict(originals={}, pending_ids=["entry"]) for s in SYMBOLS}
    per[SYMBOLS[0]] = dict(originals={"pdf": proof}, pending_ids=[])
    queries = dict(notices=dict(observed_at=AT.isoformat(), excluded_or_undated=2))
    book = dict(companies=per, checked_companies=1, by_symbol={s: ["entry"] for s in SYMBOLS},
                sample_only=True, evidence_eligible=False, adopted_in_predictions=False,
                confirmed_company_events=False, current_positions_confirmed=False, originals=1, matched=1,
                pending=9, queries=queries, gaps=[], missing_channels=[], unavailable=[], unverified_originals=[],
                conflicts=[])
    return dict(directory_review=book, evidence_eligible=False, cutoff=CUTOFF.isoformat(),
                catalog_checks=[dict(fund_code=k, checked_at=AT.isoformat()) for k in (CODE, "159995")],
                fund_notices=dict(start="2026-11-24", checked=1,
                                  originals={"id": {"date": EARLIER[:10], "received": EARLIER}},
                                  missing=[["159995", "other"]], shared_scope_pending=1))


def _write(path, data):
    save(path, data, replace=True, share_materials=False)


@pytest.fixture
def batch(tmp_path, monkeypatch):
    state = dict(owner_user_id="fixture", scope=[CODE], scope_hash=digest([CODE]), checked_at=AT.isoformat(),
                 created_at=(CUTOFF + timedelta(minutes=1)).isoformat(), supplement_run_id="job",
                 scope_selection=select_single_holding(CODE, [CODE]), window=window(CUTOFF))
    tasks = [dict(field=k, fund_code=CODE, information_cutoff=CUTOFF.isoformat(), required_date=DAY)
             for k in sorted(check.FIELDS)]
    catalog = dict(tasks=tasks, job_id="job", window=state["window"])
    observations = _facts()
    found = {task_key(t): dict(status="REUSED_VERIFIED" if t["field"] in check.disclosures.REPORTS
                               else "REVIEW_REQUIRED", attempted_source="样例", summary="核对", next_source="复核",
                               observations=observations if t["field"] in check.disclosures.COMPANIES
                               else {"version": "report"}) for t in tasks}
    # 本组只替代外部原件和解析，仍由真实合同生成签收，并在每次验证时只读复算及核对文件指纹。
    monkeypatch.setattr(receipts, "PROJECT", tmp_path)
    monkeypatch.setattr(receipts, "validate_supplement_sources", lambda *args: None)
    monkeypatch.setattr(receipts, "validate_reuse", lambda *args: None)
    monkeypatch.setattr(check.disclosures, "collect", lambda *a, **kw: deepcopy(found))
    binding = receipts._binding(state, tasks)
    values = receipts._rows(tmp_path, "disclosures", binding, tasks, found, CUTOFF, AT, write=True)
    items = list(values.values())
    group = dict(at=AT.isoformat(), hashes={v["field"]: digest(v) for v in items},
                 verified=sorted(check.disclosures.REPORTS))
    state[receipts.MARKER] = dict(binding=binding, version=receipts.VERSION, groups=dict(disclosures=group))
    ledger = dict(items=items, fund_code=CODE, day=DAY, job_id="job", window=state["window"])
    discovery = dict(identity=identity(state), fund_code=CODE, observed_at=AT.isoformat(), cutoff=CUTOFF.isoformat(),
                     evidence_eligible=False, details=dict(sample_only=True, evidence_eligible=False))
    _write(tmp_path / "run.json", state)
    _write(tmp_path / "supplement-catalog.json", catalog)
    _write(tmp_path / "supplement-funds/008888.json", ledger)
    _write(tmp_path / "worker-evidence/008888/observations/discovery.json", discovery)
    companies = [dict(stockCode=s, name=s, impact="按披露权重估算", reason="缺正文，未证实", weightPct="1.00")
                 for s in SYMBOLS]
    evidence = dict(fundCode=CODE, sourceCutoff=CUTOFF.isoformat(), holdingAsOf="2026-09-30", releaseId="release",
                    coveragePct="10.00", companies=companies, recentEvents=[])
    projection = deepcopy(evidence)
    monkeypatch.setattr(sandbox, "_companies", lambda *a: projection)
    report = dict(fundCode=CODE, reportId="same", adviceState="QUALIFIED", applicability="CURRENT",
                  decision="AVOID", reassessmentConditions=["有新公告"], generatedAt=AT.isoformat(),
                  executionConstraints=[], missingOptionalFactors=["缺正文"],
                  predictionSnapshot=dict(adviceEvidence=evidence),
                  adviceBrief=dict(evidence, action="暂缓操作", reasons=["待核"], reconsider="有新公告"),
                  diagnosisSnapshot=dict(fundCode=CODE, items=list(range(7)), disclosedOverlap=dict(checked=False)))
    periods = [dict(horizon=k, review_complete=True, direction_available=True, record_ids=[f"release:{CODE}:{k}"],
                    counts_as_dated_forecast=True) for k in PERIODS]
    business = sandbox.business(state, periods, dict(status="SCORED"), report, {}, "release")
    _write(tmp_path / "fund-business/008888/business-status.json", business)
    advice = business["advice"]["items"]
    return SimpleNamespace(**locals())


def _verify(batch):
    return check.verify(batch.tmp_path, batch.state, batch.advice, at=AT)


def test_actual_review_is_distinct_from_complete_coverage(batch):
    before = read(batch.tmp_path / "run.json")
    result = _verify(batch)
    assert result["passed"] and result["counts"]["matched_company_originals"] == 1
    assert result["gaps"]["unmatched_leads"] == 9 and result["gaps"]["publication_time_excluded"] == 2
    assert result["gaps"]["shared_scope"] == 1 and result["gaps"]["fund_originals"] == 1
    assert result == _verify(batch) and read(batch.tmp_path / "run.json") == before
    assert all(batch.advice[0][k] == v for k, v in announcement_readback(batch.report, CODE, DAY, True).items())


@pytest.mark.parametrize("change", ["owner", "job", "clock", "early", "late", "replay", "missing", "file", "catalog"])
def test_reject_wrong_batch_time_contract_or_original(batch, change):
    s = batch
    if change == "owner":
        s.state["owner_user_id"] = "other"
    elif change == "job":
        s.state["supplement_run_id"] = "other"
    elif change == "clock":
        s.state["checked_at"] = (AT + timedelta(seconds=1)).isoformat()
    elif change in {"early", "late"}:
        observed = CUTOFF if change == "early" else AT + timedelta(seconds=1)
        s.discovery["observed_at"] = observed.isoformat()
        _write(s.tmp_path / "worker-evidence/008888/observations/discovery.json", s.discovery)
    elif change == "replay":
        s.observations["directory_review"]["pending"] = 0
    elif change == "missing":
        s.ledger["items"].pop()
        _write(s.tmp_path / "supplement-funds/008888.json", s.ledger)
    elif change == "file":
        Path(s.items[0]["evidence_ref"]).write_bytes(b"{}")
    else:
        s.tasks[0]["required_date"] = "2026-12-23"
        _write(s.tmp_path / "supplement-catalog.json", s.catalog)
    result = _verify(s)
    assert not result["passed"] and not result["checks"]["news_checked_today"] and result["evidence_hash"] is None


@pytest.mark.parametrize("change", ["old", "late", "title_only", "out_of_order", "held", "same_day_late", "adopted"])
def test_directory_hint_or_late_body_is_not_confirmation(change):
    facts = _facts()
    book = facts["directory_review"]
    original = book["companies"][SYMBOLS[0]]["originals"]["pdf"]
    if change == "old":
        book["queries"]["notices"]["observed_at"] = EARLIER
    elif change == "late":
        original["received"] = AT.isoformat()
    elif change == "title_only":
        book["companies"][SYMBOLS[0]] = dict(originals={}, pending_ids=["entry"])
        book.update(originals=0, matched=0, pending=10)
    elif change == "out_of_order":
        original["directory_id"] = "not-in-catalog"
    elif change == "held":
        book["current_positions_confirmed"] = True
    elif change == "same_day_late":
        original["directory_public_time_hint"] = AT.isoformat()
    else:
        book["adopted_in_predictions"] = True
    with pytest.raises(ValueError):
        check._review(facts, {"status": "REVIEW_REQUIRED"}, CUTOFF, CUTOFF)


def test_old_body_alone_does_not_prove_a_recent_review():
    facts = _facts()
    original = facts["directory_review"]["companies"][SYMBOLS[0]]["originals"]["pdf"]
    original.update(listed="2026-10-24", directory_public_time_hint="2026-10-24T00:30:00+08:00")
    counts, gaps = check._review(facts, {"status": "REVIEW_REQUIRED"}, CUTOFF, CUTOFF)
    assert counts["earlier_matched_company_originals"] == 1 and gaps["no_recent_company_original"]
    facts["fund_notices"].update(checked=0, originals={})
    with pytest.raises(ValueError, match="BODY_REQUIRED"):
        check._review(facts, {"status": "REVIEW_REQUIRED"}, CUTOFF, CUTOFF)


@pytest.mark.parametrize("change", ["cutoff", "release", "order", "reading", "hash", "impact", "duplicate"])
def test_same_day_release_or_companies_cannot_be_substituted(batch, change):
    row = batch.advice[0]
    if change == "cutoff":
        row["company_source_cutoff"] = AT.isoformat()
    elif change == "release":
        row["company_release_id"] = "other"
    elif change == "order":
        row["company_symbols"].reverse()
    elif change == "reading":
        row["read_back"] = False
    elif change == "hash":
        row.pop("company_evidence_hash")
    elif change == "impact":
        batch.projection["companies"][0]["impact"] = "错误影响"
    else:
        batch.advice.append(row)
    result = _verify(batch)
    assert not result["passed"] and result["checks"]["news_checked_today"]
    assert result["issues"] == ["ANNOUNCEMENT_IMPACT_NOT_VERIFIED"]


def test_attempted_does_not_sign_absent_report_or_invent_page_reopening(batch, monkeypatch):
    s = batch
    field = "advice_announcement_tradeoff"

    def review():
        return account._business(s.tmp_path, s.state, scope_of(s.state), s.report, AT, {field}, lambda: None)

    monkeypatch.setattr(account, "_report_matches", lambda *a: False)
    assert not review()
    monkeypatch.setattr(account, "_report_matches", lambda *a: True)
    monkeypatch.setattr(fund_rating, "read", lambda *a, **kw: {})
    monkeypatch.setattr(quality, "_read_release", lambda *a: (_ for _ in ()).throw(ValueError("NO_RELEASE")))
    incomplete = review()[field]
    assert incomplete["status"] == "REVIEW_REQUIRED" and not incomplete["observations"]["body_checked"]
    assert not incomplete["observations"]["page_reopened"]


def test_impact_ties_to_actual_ten_companies_even_when_reopening_pending(batch, monkeypatch):
    s = batch
    field = "advice_announcement_tradeoff"
    rating = s.business["ratings"]["readback"][0]
    rating.update(fundCode=CODE, ratingRef="version")
    _write(s.tmp_path / "fund-business/008888/business-status.json", s.business)
    periods = [dict(kind="DATED_ANALYSIS", horizonId=k, endDate="2026-12-25") for k in PERIODS]
    s.report.update(ratingSnapshot=rating, periodAssessments=periods)
    s.report["predictionSnapshot"].update(adoptedAt=AT.isoformat(), fundCode=CODE, periods=periods)
    monkeypatch.setattr(account, "_report_matches", lambda *a: True)
    monkeypatch.setattr(fund_rating, "read", lambda *a, **kw: rating)
    monkeypatch.setattr(fund_daily_quality, "rating_breakdown", lambda *a, **kw: {"kind": "估算评分"})
    monkeypatch.setattr(quality, "_check_release", lambda *a: None)
    monkeypatch.setattr(quality, "_read_release", lambda *a: (dict(published_view=dict(periods=periods)), [], AT))

    def review():
        return account._business(s.tmp_path, s.state, scope_of(s.state), s.report, AT, {field}, lambda: None)[field]

    pending = review()
    assert pending["status"] == "REVIEW_REQUIRED" and pending["observations"]["body_checked"]
    assert not pending["observations"]["page_reopened"]
    s.projection["companies"][0]["weightPct"] = "2.00"
    assert not review()["observations"]["body_checked"]


def test_same_report_id_on_current_api_does_not_mask_changed_company_evidence(batch):
    from unittest.mock import MagicMock

    batch.report["strategyVersion"] = saved_advice.VERSION
    live = deepcopy(batch.report)
    backend = SimpleNamespace(settings=SimpleNamespace(core_service_base_url="http://local"), get=lambda _: live)
    factory = MagicMock()
    connection = factory.return_value.connect.return_value.__enter__.return_value
    connection.execute.return_value.scalar_one_or_none.return_value = batch.report

    def row():
        return saved_advice.read_saved_advice("fixture", batch.business["advice"], backend=backend,
                                             engine_factory=factory, announcement_date=DAY)[0]

    assert row()["company_evidence_hash"] == batch.advice[0]["company_evidence_hash"]
    live["predictionSnapshot"]["adviceEvidence"]["companies"][0]["impact"] = "另一份材料"
    changed = row()
    assert not changed["announcement_evidence_current"] and not changed["advice_body_current"]
