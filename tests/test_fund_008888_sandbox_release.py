"""真实本机策略和页面组件的离线联测，不读账户，不接触任何正式批次。"""

import sqlite3
from datetime import datetime
from decimal import Decimal
from types import SimpleNamespace

import pytest
from app.services import fund_008888_sandbox_release as sandbox
from app.services import fund_008888_sandbox_release_advice as advice
from app.services import fund_008888_sandbox_release_runtime as runtime
from app.services import fund_008888_sandbox_release_store as store
from app.services.direction_1d_protocol import digest
from app.services.fund_daily_quality_readback import DirectionUnavailable, _release_id, verify_quality
from app.services.prediction_review_v2 import policy_v2
from app.services.prediction_window_v2 import window

AT = datetime.fromisoformat("2026-12-21T00:30:00+08:00")


def test_query_is_pinned():
    assert runtime._personal_query().startswith("SELECT jsonb_build_object(")


def test_isolated_reader_rejected_outside_batch(tmp_path):
    with pytest.raises(ValueError, match="FRESH_BATCH_PATH"):
        verify_quality(tmp_path, {}, {}, [], release_reader=lambda *_: pytest.fail())
    with pytest.raises(ValueError, match="DAILY_SANDBOX_RELEASE_READER_REQUIRED"):
        verify_quality(tmp_path, {"sandbox_008888": "FRESH_V1"}, {}, [])


def test_java_policy_offline(tmp_path, monkeypatch):
    monkeypatch.setattr(runtime, "bound", lambda *_: {})
    position = dict(fundCode="008888", shares="12.00", availableShares="11", frozenShares="3",
                    navDate=[2026, 12, 18], marketValue="100")
    account = runtime._normalize(dict(position=position, portfolio=[position], orders=[], plans=[]))
    assert account["knownWeightPct"] == "100.00"
    payload = dict(personal=account, rating={}, review={}, diagnosis={}, at=AT.isoformat())
    result = runtime.decide(tmp_path, payload)
    assert result["strategyVersion"] == "HOLDING_ADVICE_V5_PERSONAL"
    assert result["adviceState"] == "QUALIFIED" and result["missingOptionalFactors"]
    assert result["positionSnapshot"]["availableShares"] == "8"


def test_vue_domestic_layout(tmp_path, monkeypatch):
    monkeypatch.setattr(runtime, "bound", lambda *_: {})
    companies = [dict(stockCode=f"{j:06}", name=f"测试公司{j}", weightPct="5.00", impact="需复核",
                      reason=f"测试依据{j}") for j in range(10)]
    report = dict(fundCode="008888", adviceBrief=dict(action="继续持有", reasons=["测试市场", "测试经营"],
                  reconsider="测试条件", coveragePct="50.00", holdingAsOf="2026-09-30",
                  companies=companies, sourceCutoff=AT.isoformat()), decision="HOLD",
                  diagnosisSnapshot=dict(disclosedOverlap=dict(checked=False)), executionConstraints=[])
    html = runtime.render(tmp_path, report, AT)
    assert "测试公司9" in html and "操作限制" not in html


def test_single_disclosure_date_keeps_ten_cashflow_rows(tmp_path, monkeypatch):
    monkeypatch.setattr(runtime, "bound", lambda *_: {})
    stocks = [dict(security=f"{i:06}.SZ", symbol=f"{i:06}", name=f"测试公司{i}", combined_pct=5) for i in range(10)]
    period = "2026-09-30"
    profile = dict(as_of=period, watch=stocks)
    statements = {r["security"]: dict(name=r["name"], quarter=True, weight_pct=5,
                  quarter_sales_cash_change_cny="350000000") for r in stocks}
    summary = dict(period=period)
    facts = dict(companies=statements, summary=summary, version=digest([statements, summary]))
    directory = dict(by_symbol={}, companies={})
    rows = [dict(field="analysis_operations", observations=dict(local_checks=dict(statements=facts))),
            dict(field="discovery_companies", observations=dict(directory_review=directory))]
    for stock in stocks:
        quote = dict(symbol=stock["security"], closed_at="2026-12-18T15:00:00+08:00", date="2026-12-18", change_pct=1)
        rows.append(dict(field="CLOSE:" + stock["security"], status="NEW_VERIFIED", observations=dict(quote=quote)))
    files = {"fund-profiles.json": {"008888": dict(market_portfolio=profile)}, "008888.json": dict(items=rows)}
    monkeypatch.setattr(advice, "read", lambda p: files[p.name])
    monkeypatch.setattr(advice, "_verified", lambda *_: profile)
    report = dict(fundCode="008888", decision="HOLD", diagnosisSnapshot=dict(disclosedOverlap=dict(checked=False)),
                  executionConstraints=[])
    for version in (1, 2):
        evidence = advice._companies(tmp_path, AT, layout=version)
        report["adviceBrief"] = dict(evidence, action="继续持有", reasons=["测试市场", "测试经营"],
                                     reconsider="测试条件", sourceCutoff=AT.isoformat())
        if version == 1:
            with pytest.raises(ValueError, match="F04_RELEASE_MISSING_OR_REPEATED"):
                runtime.render(tmp_path, report, AT)
        else:
            html = runtime.render(tmp_path, report, AT)
            assert html.count(period) == 1 and html.count("该季度销售收现同比变动+3.50亿元") == 10


@pytest.mark.parametrize("missing", [True, False])
def test_overlap_uses_only_current_disclosure_and_position(tmp_path, monkeypatch, missing):
    from app.services import fund_pilot_analysis

    own = dict(watch=[dict(security="000111.SZ", combined_pct=10)], reports={}, weight_missing=[],
               target_fund_pct=90, basis="DISCLOSED_ONLY")
    profile = dict(own, as_of="2026-09-30")
    other = dict(reports={"000001": {"endDate": profile["as_of"]}}, weight_missing=[],
                 watch=[dict(security="000111.SZ", name="测试公司", combined_pct=5)])
    data = {"008888": own, "000001": other}
    if missing:
        data["000002"] = dict(reports={"000002": {"endDate": "2026-06-30"}}, watch=[], weight_missing=[])
    disclosure = digest([profile, data, {"000001": Decimal("5")}])
    monkeypatch.setattr(advice, "read", lambda *_: {"008888": dict(market_portfolio=profile)})
    monkeypatch.setattr(fund_pilot_analysis, "exposure", lambda c, _: data[c])
    proof = dict(report_date=profile["as_of"], two_layers_match=True, disclosure_version=disclosure,
                 comparable=1, missing=int(missing), known_matches=1)
    row = dict(observations=proof, attempted_at=AT.isoformat())
    personal = dict(portfolioComplete=True, portfolio=[dict(fundCode=code, marketValue="100") for code in data])
    result = advice._overlap(tmp_path, personal, row)
    assert result["checked"] == (not missing) and result["compared"] == 1
    if missing:
        assert result["knownSubtotal"] == "5.00" and "additionalAmount" not in result
    else:
        assert result["additionalAmount"] == "5.00"
    proof["disclosure_version"] = "different"
    assert advice._overlap(tmp_path, personal, row) == {"checked": False}


def test_attempt_against_normal_directory_writes_nothing(tmp_path):
    result = sandbox.execute(tmp_path, {}, tmp_path / "trial")
    assert result["passed"] is result["formal"] is result["published"] is False
    assert result["blockers"] == ["FRESH_BATCH_PATH"]
    assert all(step["status"] == "NOT_REACHED" for step in result["steps"].values())
    assert list(tmp_path.iterdir()) == []


def test_sqlite_reopen_and_detect_content_change(tmp_path, monkeypatch):
    monkeypatch.setattr(store, "bound", lambda *_: None)
    monkeypatch.setattr(store, "identity", lambda _: {"job_id": "this-run"})
    db = store.Storage(tmp_path, {})
    body = {"fund_code": "008888", "terms": ["操作条件未核实"]}
    assert db.insert("advice", body) == body
    assert db.load("advice") == body
    readonly = store.Storage(tmp_path, {}, expected=db.hashes)
    assert readonly.load("advice") == body
    with pytest.raises(ValueError, match="STORE_READ_ONLY"):
        readonly.insert("extra", {})
    with pytest.raises(FileExistsError):
        store.Storage(tmp_path, {})
    conn = sqlite3.connect(db.path)
    with conn:
        conn.execute("UPDATE delivery SET body='{}' WHERE kind='advice'")
    conn.close()
    with pytest.raises(ValueError, match="STORE_CHANGED"):
        db.load("advice")


def test_limited_coverage_cannot_be_confirmed():
    topic = dict(status="LIMITED", effect="已核成交，未核实际到账。")
    assert advice._assessment(topic, None)["status"] == "NOT_CONFIRMED"
    with pytest.raises(ValueError, match="UNVERIFIED_TOPIC"):
        advice._assessment(topic, dict(status="CONFIRMED", assessment="已核到账。"))


def test_estimated_and_unavailable_horizons_are_never_upgraded(monkeypatch):
    plan = window(AT)
    state = dict(window=plan, supplement_run_id="test-job", checked_at=AT.isoformat(), owner_user_id="test-owner",
                 scope=["008888"])
    frozen = dict(data=dict(materials_path="unit-test", materials_hash=digest({})))
    monkeypatch.setattr(store, "read", lambda *_: {})
    monkeypatch.setattr(store, "materials_input_identity", lambda *_: "version")
    stored = dict(release_id="test", version="COMPREHENSIVE_REVIEW_V2", policyHash=digest(policy_v2()))
    cases = []
    for h in ("T1", "T5_V1", "T20_V1", "M6_V1"):
        review = {} if h != "T20_V1" else dict(output_kind="ESTIMATED_OUTLOOK", estimated_target=dict(day="2027-01-19"))
        binding = dict(owner_hash=digest("test-owner"), target_date=plan["target_nav_date"],
                       base_date=plan["base_nav_date"], deadline_at=plan["deadline_at"],
                       snapshot_verified=True, materials_input_hash="version", ex_ante_eligible=h != "T20_V1",
                       end_date="2026-12-22" if h != "T20_V1" else None)
        case = dict(fund_code="008888", horizon=h, decision="ABSTAIN" if h == "T1" else "UP")
        cases.append(dict(case=case, workflow_identity=binding, analysis=dict(review=review)))
    rows = store._periods(stored, state, frozen, cases, AT, AT)
    assert rows[0]["status"] == "REVIEWED_ABSTAIN" and not rows[0]["direction_available"]
    assert rows[2]["status"] == "ESTIMATED_SAVED" and not rows[2]["counts_as_dated_forecast"]
    with pytest.raises(DirectionUnavailable, match="DIRECTION_UNAVAILABLE:T1"):
        _release_id(rows, "008888")
    cases[0]["workflow_identity"]["owner_hash"] = digest("wrong-owner")
    with pytest.raises(ValueError, match="RELEASE_WINDOW"):
        store._periods(stored, state, frozen, cases, AT, AT)


def test_reference_terms_never_verify_execution(monkeypatch):
    from contextlib import nullcontext

    from app.services import fund_008888_sandbox_http

    monkeypatch.setattr(fund_008888_sandbox_http, "transport", lambda *_: nullcontext(({}, {})))
    monkeypatch.setattr(advice, "execution", lambda *_: (
        dict(status="PENDING", missing=["advice_conditions"]), "same-version"))
    monkeypatch.setattr(advice, "_terms", lambda *_: {"platform": "支付宝", "execution_approved": False})
    monkeypatch.setattr(advice, "_diagnosis", lambda *_: {})
    monkeypatch.setattr(runtime, "personal", lambda *_: {"position": {"fundCode": "008888", "shares": "1"}})
    monkeypatch.setattr(runtime, "decide", lambda *_: dict(
        generationStatus="SUCCEEDED", decision="HOLD", adviceState="READY", missingOptionalFactors=[],
        periodAssessments=[], personalSnapshot={"position": {"fundCode": "008888"}},
        ratingSnapshot={}, diagnosisSnapshot={},
        predictionSnapshot=dict(periods=[], currentForecastWindow={}, adviceEvidence={}),
        positionSnapshot={"fundCode": "008888"},
        validUntil="2026-12-22T00:00:00+08:00"))
    saved = {}

    def insert(key, row):
        saved[key] = row
        return row

    db = SimpleNamespace(batch=None, state={}, insert=insert, load=saved.__getitem__)
    data = dict(review={"periods": []}, window={}, adviceEvidence={})
    report, receipt = advice.advise(db, data, {}, {}, lambda: AT)
    assert receipt["status"] == "PENDING" and receipt["missing"] == ["advice_conditions"]
    assert report["adviceState"] == "QUALIFIED" and "支付宝" in report["missingOptionalFactors"][0]


@pytest.mark.parametrize("error", ["document", "approved", "binding", "state", "unmarked", "repeated", "missing"])
def test_only_bound_qualified_research_estimate_is_accepted(error):
    from app.services.fund_008888_research_estimate import NOTE

    estimate = dict(source="s", published_date="2026-12-18", binding="batch", original="doc")
    receipt = dict(code="008888", platform="支付宝", binding="batch", missing=["limits"], conditions=digest(estimate),
                   advice_only=True, execution_approved=False, estimate=estimate)
    original = dict(id="prospectus", article_id="s", published_date="2026-12-18", sha256="doc")
    terms = dict(evidence=[original], fund_code="008888", share_class="C", platform="支付宝", batch_binding="batch",
                 missing=["limits"], reference_available=True, verified=False, execution_approved=False,
                 advice_only=True)
    report = dict(fundCode="008888", adviceState="QUALIFIED", dailyReferenceAdvice=True, alipayEstimate=True,
                  missingOptionalFactors=[NOTE])
    advice.check_estimate(receipt, terms, report)
    target, key, bad = {
        "document": (original, "sha256", "other"), "approved": (receipt, "execution_approved", True),
        "binding": (terms, "batch_binding", "other"), "state": (report, "adviceState", "READY"),
        "unmarked": (report, "alipayEstimate", False), "missing": (terms, "missing", []),
        "repeated": (report, "missingOptionalFactors", report["missingOptionalFactors"] * 2),
    }[error]
    target[key] = bad
    with pytest.raises(ValueError, match="ESTIMATE_CHANGED"):
        advice.check_estimate(receipt, terms, report)


def test_finish_never_requested_on_failed_verification(tmp_path, monkeypatch):
    monkeypatch.setattr(sandbox, "check_storage", lambda: None)
    state = {"status": "OPEN", "created_at": AT.isoformat(), "window": {"deadline_at": "2026-12-22T00:00:00+08:00"}}
    monkeypatch.setattr(sandbox, "bound", lambda *_: state)
    monkeypatch.setattr(store, "Storage", lambda *_, **kwargs: SimpleNamespace(hashes={}))
    monkeypatch.setattr(store, "publish_rating", lambda *_: dict(ratingRef="local", asOfDate="2026-11-30"))

    def reject(*_):
        raise ValueError("V2_PUBLICATION_ALL_EVALUATED_PERIODS_REQUIRED")

    monkeypatch.setattr(store, "publish", reject)
    result = sandbox.execute(tmp_path, state, tmp_path / "trial", clock=lambda: AT)
    assert result["blockers"] == ["V2_PUBLICATION_ALL_EVALUATED_PERIODS_REQUIRED"]
    assert result["steps"]["publication"]["status"] == "BLOCKED"
    assert result["steps"]["finish"]["status"] == "NOT_REACHED"
    assert not result["passed"]
    reread = sandbox.verify(tmp_path, state, tmp_path / "trial", expected=result, clock=lambda: AT)
    assert reread["read_back"] and not reread["passed"] and reread["blockers"] == result["blockers"]
    changed = sandbox.verify(tmp_path, state, tmp_path / "trial", expected=dict(result, passed=True))
    assert not changed["read_back"] and not changed["passed"] and changed["blockers"] == ["FRESH_OUTCOME_CHANGED"]


def test_real_java_and_vue_read_same_reference(tmp_path, monkeypatch):
    monkeypatch.setattr(runtime, "bound", lambda *_: {})
    companies = [dict(stockCode=f"{j:06}", name=f"测试公司{j}", weightPct="5.00", impact="待核",
                      reason=f"单元测试第{j}项") for j in range(10)]
    evidence = dict(fundCode="008888", sourceCutoff=AT.isoformat(), holdingAsOf="2026-09-30",
                    coveragePct="50.00", companies=companies, recentEvents=[],
                    market=dict(status="NOT_CONFIRMED", assessment="市场支撑仍需核实。"),
                    operations=dict(status="NOT_CONFIRMED", assessment="经营回款仍需核实。"))
    rows = [dict(horizonId=h, sourceCutoff=AT.isoformat(), analysisAt=AT.isoformat(),
                 decision="ABSTAIN", kind="DATED_ANALYSIS", baseNavDate="2026-12-21",
                 startDate="2026-12-22", endDate="2026-12-22")
            for h in ("T1", "T5_V1", "T20_V1", "M6_V1")]
    review = dict(fundCode="008888", periods=rows, adviceEvidence=evidence)
    position = dict(fundCode="008888", shares="12.00", availableShares="11", frozenShares="3",
                    navDate=[2026, 12, 18], marketValue="100")
    payload = dict(personal=runtime._normalize(dict(position=position, portfolio=[position], orders=[], plans=[])),
                   review=review, rating={}, diagnosis=dict(disclosedOverlap=dict(checked=False)), at=AT.isoformat())
    report = runtime.decide(tmp_path, payload)
    report.update(fundCode="008888", diagnosisSnapshot=payload["diagnosis"])
    assert report["periodAssessments"] == rows and report["adviceState"] == "QUALIFIED"
    assert advice._complete_advice_body(report, evidence)
    assert report["adviceBrief"]["action"] in runtime.render(tmp_path, report, AT)
