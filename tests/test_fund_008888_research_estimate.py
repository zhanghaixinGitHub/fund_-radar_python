"""仅用独立临时目录和人工单元测试样本，不读取本人记录或调用业务服务。"""

from contextlib import nullcontext
from copy import deepcopy
from datetime import datetime, timedelta
from hashlib import sha256
from types import SimpleNamespace

import pytest
from app.services import fund_008888_auto_receipts as auto
from app.services import fund_008888_research_estimate as estimate
from app.services import fund_daily_advice as advice
from app.services import fund_daily_evidence as evidence
from app.services import fund_ready_account as readers
from app.services import fund_ready_account_execution as trade
from app.services.direction_1d_protocol import digest
from app.services.fund_daily_scope import select_single_holding
from app.services.fund_exposure_common import read, save
from app.services.fund_f03_impact import verify_execution
from app.services.fund_f03_preparation import Preparation, scope_of
from app.services.prediction_window_v2 import window

CODE = "008888"
AT = datetime.fromisoformat("2026-12-22T00:40:00+08:00")
DAY = AT.date().isoformat()


@pytest.fixture
def sample(tmp_path, monkeypatch):
    folder = tmp_path / ".local-runs" / "batch"
    folder.mkdir(parents=True)
    monkeypatch.setattr(evidence, "PYTHON_ROOT", tmp_path)
    monkeypatch.setattr(auto, "PROJECT", tmp_path)
    state = dict(scope=[CODE], scope_hash=digest([CODE]), window=window(AT), owner_user_id="owner",
                 scope_selection=select_single_holding(CODE, [CODE]), supplement_run_id="job",
                 checked_at=AT.isoformat())
    scope = scope_of(state)
    fields = ("discovery_basics", "advice_ledger", "advice_funding", "advice_conditions")
    tasks = [dict(fund_code=CODE, field=k, required_date=DAY) for k in fields]
    tasks[0]["information_cutoff"] = scope.cutoff
    binding = auto._binding(state, tasks)
    marker = state[auto.MARKER] = dict(version=auto.VERSION, binding=binding, groups={})
    original = folder / "sample.json"
    original.write_bytes(b"isolated prospectus fixture")
    sha = sha256(original.read_bytes()).hexdigest()
    monkeypatch.setattr(estimate, "PROSPECTUS", sha)
    monkeypatch.setitem(estimate.PUBLIC, "original", sha)
    article = dict(article_id=estimate.PUBLIC["source"], published_date="2026-12-18",
                   available_at="2026-12-19T00:30:00+08:00", kind="ANNOUNCEMENT",
                   url="https://example.org/disclosure", raw_path=str(original), raw_sha256=sha)
    terms = dict(estimate.PUBLIC, article_id=article["article_id"])
    version = digest("same-account")
    held = {CODE: dict(version=digest("ledger"), pending=[], shares="2")}
    monkeypatch.setattr(estimate, "_live_version", lambda *a: version)
    monkeypatch.setattr(readers.AccountReaders, "_bound",
                        lambda self, s: ("owner", datetime.fromisoformat(s.cutoff)))
    monkeypatch.setattr(readers.AccountReaders, "_execution_holdings", lambda *a: deepcopy(held))
    monkeypatch.setattr(trade, "exposure", lambda *a: dict(watch=[dict(security="A", combined_pct="9")]))
    rows = []
    for task in tasks:
        field = task["field"]
        group = "disclosures" if field == "discovery_basics" else "account"
        details = dict(account_version=version, advice_only=True, execution_approved=False)
        value = dict(status="NEW_VERIFIED", attempted_source="test", summary="test", next_source="test",
                     observations=details)
        if field == "discovery_basics":
            value.update(status="REVIEW_REQUIRED", public_sources=[article], observations=dict(terms=terms))
        if field == "advice_conditions":
            value.update(status="REVIEW_REQUIRED")
            details.update(prospectus=terms, fee_terms_match=True, registered_bands_match=True,
                           terms_version=digest(rows[0]), unconfirmed=["channel", *estimate.CONDITIONS])
        path, checksum = auto._proof(folder, binding, group,
                                     dict(field=field, required_date=DAY, result=value), write=True)
        row = dict(task, **value, evidence_ref=path, evidence_sha256=checksum, auto_receipt=auto.VERSION,
                   attempted_at=AT.isoformat())
        rows.append(row)
        record = marker["groups"].setdefault(group, dict(at=AT.isoformat(), hashes={}, verified=[]))
        record["hashes"][field] = digest(row)
        if row["status"] == "NEW_VERIFIED":
            record["verified"].append(field)
    save(folder / "run.json", state)
    save(folder / "supplement-catalog.json", dict(tasks=tasks, job_id="job", window=state["window"]))
    path = folder / "supplement-funds" / "008888.json"
    save(path, dict(items=rows, fund_code=CODE, day=DAY, job_id="job", window=state["window"]))
    reader = readers.AccountReaders(folder, clock=lambda: AT)
    service = Preparation(account_reader=reader.account_reader, clock=lambda: AT)
    service.bind(state)
    return SimpleNamespace(state=state, folder=folder, ledger=path, held=held, original=original, scope=scope,
                           service=service, reader=reader, cutoff=datetime.fromisoformat(scope.cutoff))


def signed(row):
    return dict(row, receipt_hash=digest(row))


def inspect(s, record, blocked=False):
    result = dict(outputs=dict(advice=dict(eligible=not blocked, blocked=["other"] if blocked else [])))
    verify_execution(signed(record), digest(s.scope.keys()), CODE, s.cutoff, result)
    return result


def test_estimate_is_for_advice_only_and_rechecked_on_readback(sample):
    s = sample
    account = s.reader.account_reader(s.scope)
    assert account["pending"] == ["advice_conditions"] and "trade_conditions" not in account
    record = s.service.execution(s.state)
    assert record["status"] == "ESTIMATED" and record["advice_only"] and record["execution_approved"] is False
    assert record["missing"] == estimate.MISSING and len(record["missing"]) == 5
    assert inspect(s, record)["execution_estimate"]["execution_approved"] is False
    estimate.verify_current(s.folder, s.state, signed(record), clock=lambda: AT + timedelta(minutes=1))
    with pytest.raises(ValueError, match="ADVICE_EVIDENCE"):
        inspect(s, record, blocked=True)
    s.held[CODE]["version"] = digest("changed")
    with pytest.raises(ValueError, match="ESTIMATE_CHANGED"):
        estimate.verify_current(s.folder, s.state, signed(record), clock=lambda: AT)


@pytest.mark.parametrize("changed", [
    {"status": "VERIFIED"}, {"execution_approved": True}, {"missing": []}, {"advice_only": False},
    {"platform": "其他"}, {"code": "002112"}, {"verified": True}, {"overlap": None},
    {"checked_at": "2026-12-23T00:32:00+08:00"},
])
def test_rehash_cannot_authorize_or_relabel_an_estimate(sample, changed):
    record = sample.service.execution(sample.state)
    with pytest.raises(ValueError):
        inspect(sample, dict(record, **changed))


@pytest.mark.parametrize("key", ["source", "original", "binding", "redemption_lt7_pct", "transfer_is_arrival"])
def test_rehashed_changed_terms_fail(sample, key):
    record = sample.service.execution(sample.state)
    record["estimate"][key] = "wrong"
    record["conditions"] = digest(record["estimate"])
    with pytest.raises(ValueError, match="ESTIMATE_READBACK"):
        inspect(sample, record)


@pytest.mark.parametrize("issue", ["FUNDING_REVIEW", "POSITION_REVIEW", "AVAILABILITY_REVIEW", "FEE_SCHEDULE_REVIEW"])
def test_never_covers_account_gaps(sample, issue):
    sample.held[CODE]["pending"].append(issue)
    record = sample.service.execution(sample.state)
    assert record["status"] == "PENDING" and issue in record["missing"]


def test_replay_rejects_changed_document_ledger_or_account(sample, monkeypatch):
    s = sample
    raw = s.original.read_bytes()
    s.original.write_bytes(raw + b"!")
    with pytest.raises(ValueError, match="DIGEST_MISMATCH"):
        s.service.execution(s.state)
    s.original.write_bytes(raw)
    monkeypatch.setattr(estimate, "_live_version", lambda *a: digest("different"))
    with pytest.raises(ValueError, match="ESTIMATE_ACCOUNT_CHANGED"):
        s.service.execution(s.state)
    ledger = read(s.ledger)
    ledger["items"][-1]["summary"] = "changed"
    save(s.ledger, ledger, replace=True)
    with pytest.raises(ValueError, match="ESTIMATE_RECEIPT"):
        s.service.execution(s.state)
    ledger["job_id"] = "foreign"
    save(s.ledger, ledger, replace=True)
    with pytest.raises(ValueError, match="BATCH"):
        s.service.execution(s.state)


def test_missing_funding_or_overlap_stays_pending(sample, monkeypatch):
    s = sample
    monkeypatch.setattr(trade, "exposure", lambda *a: dict(watch=[]))
    assert "disclosed_overlap" in s.service.execution(s.state)["missing"]
    ledger = read(s.ledger)
    ledger["items"][2]["status"] = "REVIEW_REQUIRED"
    save(s.ledger, ledger, replace=True)
    assert s.service.execution(s.state)["missing"] == ["advice_conditions"]


def test_runtime_only_marks_the_current_estimate_and_rechecks_after_generation(sample, monkeypatch):
    from app.services.fund_daily_runtime import LocalDailyBackend

    calls = []
    backend = SimpleNamespace(directory=sample.folder, preparation=sample.service)
    final = dict(funds=[dict(fund_code=CODE, horizons=[])])

    def generate(_, scope, dependencies, **kwargs):
        calls.append((scope, dependencies, kwargs))
        return dict(reports_read_back=1, items=[dict(fund_code=CODE, read_back=True)])

    checked = []
    monkeypatch.setattr(advice, "generate_advice", generate)
    monkeypatch.setattr(estimate, "verify_current", lambda *args: checked.append(args))
    receipt = LocalDailyBackend.advice(backend, sample.state, final)
    assert calls[0][2] == dict(alipay_estimate=True)
    assert {p["step"] for p in calls[0][1][CODE]} == {"MONTHLY_RATING", "COMPLETE_RATING"}
    assert checked == [(sample.folder, sample.state, receipt["f03_execution"])]
    sample.held[CODE]["pending"].append("FUNDING_REVIEW")
    receipt = LocalDailyBackend.advice(backend, sample.state, final)
    assert calls[1][2] == {} and receipt["f03_execution"]["status"] == "PENDING" and len(checked) == 1
    assert calls[1][1][CODE][-1]["step"] == "EXECUTION_CONDITIONS"


def test_commander_readback_preserves_estimate_only_with_same_business_receipt(sample):
    from app.services.fund_daily_commander import aggregate_business, identity

    s = sample
    record = signed(s.service.execution(s.state))
    item = dict(fund_code=CODE, read_back=True, report_id="test", status="QUALIFIED", advice_state="QUALIFIED",
                decision="HOLD", missing=[estimate.NOTE], daily_reference_advice=True, reassessment_conditions=["核对"])
    business = dict(identity=identity(s.state), fund_code=CODE, advice=dict(f03_execution=record, items=[item]))
    path = s.folder / "fund-business" / CODE / "business-status.json"
    save(path, business)
    aggregate_business(s.folder, s.state)
    assert read(s.folder / "advice-status.json")["f03_execution"] == record
    report = dict(fundCode=CODE, strategyVersion=advice.VERSION, reportId="test", adviceState="QUALIFIED",
                  alipayEstimate=True, dailyReferenceAdvice=True, decision="HOLD",
                  missingOptionalFactors=item["missing"], reassessmentConditions=item["reassessment_conditions"])
    conn = SimpleNamespace(execute=lambda *a: SimpleNamespace(scalar_one_or_none=lambda: report))
    engine = SimpleNamespace(connect=lambda: nullcontext(conn), dispose=lambda: None)
    backend = SimpleNamespace(get=lambda _: dict(report, applicability="CURRENT"),
                              settings=SimpleNamespace(core_service_base_url="https://example.org"))

    def reread():
        row, = advice.read_saved_advice("owner", s.state["advice"], backend=backend, engine_factory=lambda: engine)
        return row["inputs_current"]

    assert reread()
    report["alipayEstimate"] = False
    assert not reread()
    report["alipayEstimate"] = True
    save(path, dict(business, inputs_changed=True), replace=True)
    aggregate_business(s.folder, s.state)
    assert "f03_execution" not in s.state["advice"] and not reread()


@pytest.mark.parametrize("change", [None, "old_java", "ready", "no_note", "repeated_note", "not_reference"])
def test_java_estimate_requires_matching_persisted_qualified_advice(monkeypatch, change):
    monkeypatch.setattr(advice, "owner_scope", lambda *args: [CODE])
    row = dict(fundCode=CODE, strategyVersion=advice.VERSION, reportId="report", adviceState="QUALIFIED",
               alipayEstimate=True, dailyReferenceAdvice=True, decision="HOLD",
               missingOptionalFactors=[estimate.NOTE], reassessmentConditions=["核对变化"])
    if change == "old_java":
        del row["alipayEstimate"]
    if change == "ready":
        row["adviceState"] = "READY"
    if change == "no_note":
        row["missingOptionalFactors"] = []
    if change == "repeated_note":
        row["missingOptionalFactors"] *= 2
    if change == "not_reference":
        row["dailyReferenceAdvice"] = False
    calls = []

    def post(url, **kw):
        calls.append(kw["params"])
        return SimpleNamespace(raise_for_status=lambda: None, json=lambda: row)

    backend = SimpleNamespace(client=SimpleNamespace(post=post), owner="owner",
                              settings=SimpleNamespace(core_service_base_url="https://example.org"))
    connection = SimpleNamespace(execute=lambda *a: SimpleNamespace(scalar_one=lambda: row))
    engine = SimpleNamespace(connect=lambda: nullcontext(connection), dispose=lambda: None)
    receipt = advice.generate_advice(backend, [CODE], {}, engine_factory=lambda: engine, alipay_estimate=True)
    assert calls == [dict(dailyReference="true", alipayEstimate="true")]
    assert receipt["counts"] == {("FAILED" if change else "QUALIFIED"): 1}
    assert receipt["reports_read_back"] == (0 if change else 1)
    with pytest.raises(ValueError, match="ESTIMATE_SCOPE"):
        advice.generate_advice(backend, ["002112"], {}, alipay_estimate=True)
