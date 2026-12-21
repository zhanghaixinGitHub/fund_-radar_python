"""T15 原件先于评分。小样例只在测试目录、内存和查询替身间传递。"""

from copy import deepcopy
from datetime import date, datetime
from decimal import Decimal
from hashlib import sha256
from types import SimpleNamespace

import pytest
from app.services import fund_daily_rating_sources as sources
from app.services import fund_f03_rating as rating
from app.services import fund_rating_pipeline as pipeline
from app.services.direction_1d_protocol import canonical, digest
from app.services.fund_daily_supplements import DailySupplements
from app.services.fund_rating_reviewed_snapshot import BASIS, KEYS

DAY, END = "2026-12-16", "2026-11-30"
FROZEN = datetime.fromisoformat("2026-12-16T00:30:00+08:00")
SCOPE = dict(owner_user_id="fixture", scope=["002112"], checked_at=FROZEN.isoformat())


def _archive(root, value):
    raw = canonical(value).encode()
    key = sha256(raw).hexdigest()
    file = "sources/" + key + ".json"
    (root / "sources").mkdir(exist_ok=True)
    (root / file).write_bytes(raw)
    return dict(file=file, kind="json", sha256=key)


@pytest.fixture
def sample(tmp_path):
    bundle = rating._example("002112")
    report = _archive(tmp_path, dict(content="隔离报告"))
    identity = _archive(tmp_path, dict(identity_verified=True, code="002112", title="隔离测试C",
                                       published_on="2026-10-28", source=report, pages=["002112 隔离管理人"]))
    bundle.update(verified_at="2026-12-01T11:00:00+08:00", basis=BASIS,
                  identity=dict(legal_name="隔离测试C", manager_name="隔离管理人"),
                  research_format="single", research_archive=_archive(tmp_path, bundle["reviewed_document"]),
                  original_report_archive=report, identity_archive=identity)
    entry = {k: v for k, v in bundle.items() if k not in {"basis", "reviewed_document"}}
    ref = _archive(tmp_path, dict(basis=BASIS, entries=[entry]))
    return bundle, ref


def _record(bundle, result):
    calculation = result["calculation"]
    return dict(batch_id="pinned", bundle=bundle, status="PUBLISHED",
                dimension_values={KEYS[k]: row["candidate"] for k, row in calculation["dimensions"].items()},
                raw_score=calculation["partial_score"],
                valid_until="2026-12-30T00:00:00+08:00", rating=deepcopy(result["public"]))


def test_plan_requires_no_rating_and_does_not_invent_dividends():
    days = ["2026-11-26", "2026-11-27", END]
    plan = rating.plan_rating("002112", DAY, month_end=END, sessions=days, peers=["002112", "001728"],
                              available={"nav": days, "dividend": days[1:], "nav:001728": days[::2]})
    assert plan["missing_dates"]["nav:001728"] == [days[1]]
    assert plan["missing_dates"]["dividend"] == [days[0]] and "nav" not in plan["missing"]
    assert "bond_index" in plan["dependencies"]["rating_return"]
    assert "history_window" in plan["missing"] and not plan["ready"] and plan["readback_required"]
    assert "nav" not in plan["dependencies"]["rating_management"]


def test_calendar_mapping_and_validated_foreign_basis():
    plan = rating.plan_rating("017437", DAY, available={"comparison_basis": "CONTRACT"})
    fields = plan["dependencies"]["rating_risk"]
    assert {"ndx", "cny_fixing", "cash_rate", "cross_market_calendar"} <= set(fields)
    assert "peer_group" not in plan["missing"] and "QQQ" not in fields
    assert "peer_group" in rating.plan_rating("002112", DAY)["missing"]
    assert "target_159995" in rating.plan_rating("008888", DAY)["dependencies"]["rating_holdings"]


@pytest.mark.parametrize("kwargs", [
    dict(sessions=[END, END]), dict(month_end="2026-10-30"), dict(peers=["001728", "001728"]),
    dict(month_end="2026-11-27", sessions=[END]), dict(available={"dividend": True}),
])
def test_invalid_calendar_and_silent_zero_are_rejected(kwargs):
    with pytest.raises(ValueError, match="F03_RATING"):
        rating.plan_rating("002112", DAY, **kwargs)


def test_incremental_changes_are_local_to_one_series():
    dates = [f"{year}-{month:02d}-28" for year in range(2023, 2027) for month in range(1, 13)
             if (2023, 11) <= (year, month) < (2026, 11)] + [END]
    args = dict(month_end=END, sessions=dates, peers=["001728"])
    initial = rating.plan_rating("002112", DAY, **args)
    available = {k: True for k in initial["missing"]}
    available.update({k: dates for k in initial["missing_dates"]})
    assert rating.plan_rating("002112", DAY, available=available, **args)["ready"]
    available["dividend:001728"] = dates[1:]
    updated = rating.plan_rating("002112", DAY, available=available, **args)
    assert updated["missing"] == ["dividend:001728"]
    assert updated["missing_dates"] == {"dividend:001728": dates[:1]}


def test_original_not_published_support_before_monthly_score(tmp_path, sample, monkeypatch):
    bundle, ref = sample
    state = dict(SCOPE, f03_rating={"002112": dict(dossier_ref=ref)})
    preparation = SimpleNamespace(rating_input=lambda state, code: rating.rating_input(state, code, root=tmp_path))
    monkeypatch.setattr(sources, "published_inputs", lambda _: pytest.fail("must not touch published rating"))
    raw, legacy = sources.supplement_inputs(state, state["scope"], preparation)
    assert legacy == {} and raw["002112"]["record"]["bundle"] == bundle
    assert raw["002112"]["record"]["batch_id"] is None
    assert raw["002112"]["record"]["raw_input_id"] == ref["sha256"]
    with pytest.raises(ValueError, match="RAW_OPTIONS"):
        rating.rating_input(dict(SCOPE, f03_rating={"002112": {"score": 90}}), "002112")
    with pytest.raises(ValueError, match="OWNER_SCOPE"):
        rating.rating_input(SCOPE, "008888")


def _service():
    service = DailySupplements.__new__(DailySupplements)
    service.quote_consumer = None
    service.preparation = None
    service.window = {"base_nav_date": "2026-12-15"}
    service.requests = {}
    return service


def _acquire(service, support, field="rating_cost", day=END):
    task = dict(fund_code="002112", field=field, required_date=day)
    return service.acquire(task, {}, {}, {}, {}, support)


def test_supplement_new_route_uses_month_inputs_and_old_route_is_reversible(sample, monkeypatch):
    bundle, _ = sample
    original = dict(batch_id=None, raw_input_id="old", bundle=bundle, as_of=END)
    legacy = {"002112": dict(original, batch_id="legacy")}
    monkeypatch.setattr(sources, "published_inputs", lambda scope: legacy)
    assert sources.supplement_inputs(SCOPE, ["002112"], None) == ({}, legacy)
    monkeypatch.setattr(sources, "fees_from_originals", lambda record, *_: dict(as_of=END, batch=record["batch_id"]))
    support = {"rating_inputs": {"002112": dict(record=original, required_date=END)}, "published": legacy}
    service = _service()
    assert _acquire(service, support)["observations"]["batch"] is None
    assert _acquire(service, dict(published=legacy))["observations"]["batch"] == "legacy"
    assert _acquire(service, support, day="2026-10-31")["status"] == "REVIEW_REQUIRED"


@pytest.mark.parametrize("field", ["rating_return", "rating_risk", "rating_holdings", "rating_cost"])
def test_missing_original_preserves_specific_gaps_and_never_uses_published(field):
    original = rating.rating_input(SCOPE, "002112")
    support = {"rating_inputs": {"002112": original}, "published": {"002112": {"should_not_read": True}}}
    row = _acquire(_service(), support, field)
    assert row["status"] == "REVIEW_REQUIRED"
    assert row["observations"]["dependencies"] == original["plan"]["dependencies"][field]


def test_collect_before_compute_and_fetch_publication_last(tmp_path, sample):
    bundle, _ = sample
    events = []
    result = rating.prepare_rating(
        "002112", DAY, root=tmp_path, frozen_at=FROZEN,
        collect=lambda plan: events.append("collect") or plan["missing"], build_bundle=lambda *_: (
            events.append("bundle") or bundle), readback=lambda *_: events.append("readback"))
    assert events == ["collect", "bundle", "readback"] and result["state"] == "WAITING_READBACK"
    assert result["public"]["partialScore"] == "60.80" and result["public"]["score"] is None
    assert rating.check_readback(result, _record(bundle, result))["read_back"]


def test_missing_score_does_not_stop_collection_or_count_as_readback():
    requests = []
    result = sources.prepare_and_read_rating(
        None, "008888", DAY, frozen_at=FROZEN, collect=requests.append, build_bundle=lambda *_: None, batch_id=None)
    assert requests and "dividend" in requests[0]["missing"] and result["state"] == "WAITING_INPUT"
    assert not result["read_back"]


def test_monthly_pipeline_keeps_acquisition_plan_without_published_row(tmp_path, monkeypatch):
    from app.services import fund_market_review
    from sqlalchemy import create_engine

    monkeypatch.setattr(pipeline, "source_exists", lambda _: False)
    monkeypatch.setattr(pipeline, "current_inputs", lambda *_: {})
    monkeypatch.setattr(pipeline, "save", lambda *_: None)
    monkeypatch.setattr(fund_market_review, "rating_review_required", lambda _: False)
    result = pipeline.update_new_rules(["008888"], engine=create_engine("sqlite://"), root=tmp_path,
                                       as_of=date.fromisoformat(END))
    row, = result["items"]
    assert not row["published"] and row["status"] == "WAITING_DATA"
    assert "dividend" in row["rawDependencies"]["rating_execution"]
    assert "index_980017" in row["rawDependencies"]["rating_execution"]


def test_cache_only_reuses_identical_originals_and_plan_missing_fee_independent(monkeypatch):
    seen = []
    monkeypatch.setattr(sources, "performance_originals", lambda record, *_: seen.append(record["raw_input_id"]))
    service = _service()
    for version in ("v1", "v1", "v2"):
        service.rating_history("002112", END, "rating_risk", {"raw_input_id": version})
    assert seen == ["v1", "v2"]
    gaps = rating.rating_gaps(rating.rating_input(SCOPE, "002112"), "rating_cost", END)
    assert "history_window" not in gaps["missing"] and "annual_operation_fee" in gaps["missing"]


@pytest.mark.parametrize("change", ["status", "input", "month", "expiry", "score", "missing_interval", "raw_score"])
def test_missing_changed_expired_or_wrong_month_readback_fails(tmp_path, sample, change):
    bundle, _ = sample
    checked = rating.calculate_rating("002112", DAY, bundle, root=tmp_path, frozen_at=FROZEN)
    record = _record(bundle, checked)
    if change == "status":
        record["status"] = "COMPLETE"
    elif change == "input":
        record["bundle"] = dict(bundle, share_class="A")
    elif change == "month":
        record["rating"]["asOfDate"] = "2026-10-30"
    elif change == "expiry":
        record["valid_until"] = FROZEN.isoformat()
    elif change == "score":
        record["rating"]["partialScore"] = "70.00"
    elif change == "raw_score":
        record["raw_score"] = "60.8001"
    else:
        record["rating"]["scoreCoverage"]["intervalWeight"] = "0"
    with pytest.raises(ValueError, match="F03_RATING_"):
        rating.check_readback(checked, record)


@pytest.mark.parametrize("code", sorted(rating.CODES))
def test_zero_measured_never_passes(code):
    bundle = rating._example(code)
    doc = bundle["reviewed_document"]
    if code == "008888":
        doc["observations"].pop("fee")
    else:
        doc["dimensions"] = dict.fromkeys(KEYS)
    with pytest.raises(ValueError, match="NO_CURRENT_MEASUREMENT"):
        rating._compute(code, bundle)


def test_chip_exact_three_months_most_recent_and_no_chain():
    bundle = rating._example("008888")
    doc = bundle["reviewed_document"]
    initial = rating._compute("008888", bundle)
    rows = initial["calculation"]["dimensions"]
    assert [row["weight"] for row in rows.values()] == [25, 25, 25, 15, 10]
    assert rows["execution"]["state"].startswith("沿用 2026-08-31")
    assert rows["risk"]["state"] == "默认分" and Decimal(rows["risk"]["candidate"]) == 50
    assert initial["coverage"]["default_pct"] == "65"
    later = deepcopy(doc)
    later["observations"]["execution"]["as_of"] = "2026-09-30"
    selected = rating.chip_document(END, [later, doc])
    assert selected["observations"]["execution"]["as_of"] == "2026-09-30"
    assert "execution" not in rating.chip_document("2026-12-31", [doc])["observations"]
    newer = deepcopy(doc)
    newer["observations"]["fee"]["values"]["purchase"] = "1"
    with pytest.raises(ValueError, match="OBSERVATION_CONFLICT"):
        rating.chip_document(END, [doc, newer])


def test_wrong_month_stale_and_newer_month_do_not_create_coverage(tmp_path, sample):
    bundle, _ = sample
    with pytest.raises(ValueError, match="MONTH"):
        rating.calculate_rating("002112", "2027-01-01", bundle, root=tmp_path, frozen_at=FROZEN)
    with pytest.raises(ValueError, match="EXPIRED"):
        rating.calculate_rating("002112", DAY, dict(bundle, verified_at="2026-11-01T00:00:00+08:00"),
                                root=tmp_path, frozen_at=FROZEN)
    assert sources.dated_scoring_input(dict(bundle=bundle, as_of=END), "002112", "2026-10-31") is None


def test_pipeline_monthly_readback_and_wrong_month_block(tmp_path, sample, monkeypatch):
    bundle, _ = sample
    monkeypatch.setattr(pipeline, "datetime", SimpleNamespace(now=lambda _: FROZEN))
    member = dict(fund_code="002112", bundle=bundle)
    row = dict(input_snapshot={"members": [member]}, batch_id="pinned", as_of_date=date.fromisoformat(END))
    result = rating.calculate_rating("002112", DAY, bundle, root=tmp_path, frozen_at=FROZEN)
    output = pipeline._evaluate(row, "002112", tmp_path, row["as_of_date"],
                                readback=lambda *_: _record(bundle, result))
    assert output["readBack"] and output["status"] == "PARTIAL"
    assert output["ratingCoverage"]["measured_pct"] == "25"
    wrong = pipeline._evaluate(row, "002112", tmp_path, date(2026, 10, 31), readback=lambda *_: pytest.fail())
    assert wrong["status"] == "WAITING_DATA"
    with pytest.raises(ValueError, match="NOT_READ_BACK"):
        pipeline._evaluate(row, "002112", tmp_path, row["as_of_date"], readback=lambda *_: None)


def test_pinned_query_does_not_use_current_or_latest(sample):
    bundle, _ = sample
    result = rating._compute("002112", bundle)
    evidence_hash = digest(bundle)
    member = dict(fund_code="002112", bundle=bundle, evidence_hash=evidence_hash)
    snapshot = {"members": [member]}
    batch = digest(snapshot)
    output = dict(batch_id=batch, input_snapshot=snapshot, score=None, status="PUBLISHED",
                  result_status="PARTIAL", valid_until=FROZEN, evidence_hash=evidence_hash,
                  public_evidence=result["public"], dimension_values=_record(bundle, result)["dimension_values"],
                  raw_score=result["calculation"]["partial_score"])

    def execute(sql, params):
        assert params == dict(batch=batch, day=date.fromisoformat(END), code="002112")
        assert "fund_rating_current" not in str(sql) and "NOT e.revoked" in str(sql)
        return SimpleNamespace(mappings=lambda: SimpleNamespace(one_or_none=lambda: output))

    session = SimpleNamespace(execute=execute)
    assert sources.read_published_rating(session, "002112", END, batch_id=batch)["bundle"] == bundle
    output["score"] = Decimal("1.2")
    with pytest.raises(ValueError, match="READBACK_HASH"):
        sources.read_published_rating(session, "002112", END, batch_id=batch)
    output["score"] = None
    snapshot["revision"] = "tampered"
    with pytest.raises(ValueError, match="READBACK_HASH"):
        sources.read_published_rating(session, "002112", END, batch_id=batch)


def test_cross_year_target_and_unpublished_nav_never_enter_history():
    end = "2027-01-04"
    period = dict(end_date=end, status="RESOLVED")
    options = dict(day=end, official_end=end, nav_date=end, published_on=end)
    assert rating.history_eligibility(period, **options) == "DUE_FOR_REVIEW"
    assert rating.history_eligibility(period, **dict(options, day=DAY)) == "NOT_DUE"
    assert rating.history_eligibility(period, **dict(options, published_on="2027-01-05")) == "WAITING_NAV"
    assert rating.history_eligibility(period, **dict(options, official_end="2027-01-05")) == "WAITING_CALENDAR"
    assert rating.history_eligibility(dict(period, estimated_end_date="2027-01-01"), **options) == "ESTIMATED_ONLY"
    assert rating.self_check()["production_accepted"] == 0


@pytest.mark.parametrize("fault", [None, "receipt", "pointer", "input", "missing", "score", "status", "read_error"])
def test_monthly_publication_reads_same_transaction_or_rolls_back(tmp_path, sample, monkeypatch, fault, request):
    """实际内存事务。模拟发布先挪指针再读回，失败后从独立连接核原指针和已发布行均未改变。"""
    from app.services import fund_market_review, fund_rating_narrative_store, fund_rating_reviewed_snapshot
    from sqlalchemy import create_engine, text
    from sqlalchemy.orm import Session

    bundle, ref = sample
    result = rating.calculate_rating("002112", DAY, bundle, root=tmp_path, frozen_at=FROZEN)
    member = dict(fund_code="002112", bundle=bundle, evidence_hash=digest(bundle))
    snapshot = dict(members=[member], as_of_date=END)
    batch = digest(snapshot)
    engine = create_engine("sqlite://")
    request.addfinalizer(engine.dispose)
    with engine.begin() as conn:
        conn.execute(text("CREATE TABLE current_rating (batch TEXT)"))
        conn.execute(text("CREATE TABLE published (batch TEXT PRIMARY KEY)"))
        conn.execute(text("INSERT INTO current_rating VALUES ('old')"))
        conn.execute(text("INSERT INTO published VALUES ('old')"))
    events = []
    publisher = []

    class LocalSession(Session):
        def execute(self, statement, *args, **kwargs):
            if str(statement).startswith("SET "):
                return None
            return super().execute(statement, *args, **kwargs)

        def scalar(self, statement, *args, **kwargs):
            if "fund_rating_result" in str(statement):
                return None
            return super().scalar(statement, *args, **kwargs)

        def flush(self, *args, **kwargs):
            if publisher and self is publisher[0] and events[-1] == "publish":
                events.append("flush")
            return super().flush(*args, **kwargs)

    def current(session, codes):
        key = session.scalar(text("SELECT batch FROM current_rating"))
        if not publisher:
            assert key == "old"
            return {"002112": dict(batch_id=key, as_of_date=date(2026, 10, 30),
                                   input_snapshot={"members": [dict(fund_code="002112", bundle={})]})}
        assert session is publisher[0] and session.in_transaction() and events[-1] == "flush"
        events.append("current")
        frozen = deepcopy(snapshot)
        if fault == "input":
            frozen["members"][0]["bundle"]["share_class"] = "A"
        return {"002112": dict(batch_id=key, as_of_date=date.fromisoformat(END), input_snapshot=frozen)}

    def publish(session, *args, **kwargs):
        assert session.in_transaction()
        session.execute(text("INSERT INTO published VALUES (:batch)"), {"batch": batch})
        if fault != "pointer":
            session.execute(text("UPDATE current_rating SET batch=:batch"), {"batch": batch})
        publisher.append(session)
        events.append("publish")
        return dict(results=[dict(fundCode="002112", batch="wrong" if fault == "receipt" else batch,
                                  status="SCORED" if fault == "status" else "PARTIAL")])

    def readback(session, code, as_of, *, batch_id):
        assert session is publisher[0] and session.in_transaction()
        assert session.scalar(text("SELECT batch FROM current_rating")) == batch_id == batch
        assert (code, as_of) == ("002112", END)
        events.append("readback")
        if fault == "missing":
            return None
        if fault == "read_error":
            raise ValueError("fixture failure")
        record = dict(_record(bundle, result), batch_id=batch)
        if fault == "score":
            record["rating"]["partialScore"] = "99"
        return record

    pointer = canonical(dict(fund_code="002112", dossier=ref, as_of_date=END))
    monkeypatch.setattr(pipeline, "Session", LocalSession)
    monkeypatch.setattr(pipeline, "datetime", SimpleNamespace(now=lambda _: FROZEN))
    monkeypatch.setattr(pipeline, "current_inputs", current)
    monkeypatch.setattr(pipeline, "source_exists", lambda _: True)
    monkeypatch.setattr(pipeline, "source_size", lambda _: len(pointer))
    monkeypatch.setattr(pipeline, "source_text", lambda *a, **kw: pointer)
    monkeypatch.setattr(pipeline, "save", lambda *_: None)
    monkeypatch.setattr(fund_market_review, "rating_review_required", lambda _: False)
    monkeypatch.setattr(fund_rating_reviewed_snapshot, "publish_reviewed", publish)
    monkeypatch.setattr(fund_rating_narrative_store, "prepare", lambda *a, **kw: {})
    monkeypatch.setattr(sources, "read_published_rating", readback)
    result_row = pipeline.update_new_rules(
        ["002112"], engine=engine, root=tmp_path, as_of=date.fromisoformat(END))["items"][0]
    assert events[:3] == ["publish", "flush", "current"]
    assert ("readback" in events) == (fault not in {"receipt", "pointer", "input"})
    with engine.connect() as conn:
        assert conn.scalar(text("SELECT batch FROM current_rating")) == ("old" if fault else batch)
        assert set(conn.scalars(text("SELECT batch FROM published"))) == ({"old"} if fault else {"old", batch})
    assert result_row["published"] is (fault is None)
    assert result_row["status"] == ("FAILED" if fault else "PARTIAL")
    assert ("publication" in result_row) is (fault is None)
