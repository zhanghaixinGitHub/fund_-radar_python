"""隔离准备的边界与证据回读。用小型构造数据，不访问外部接口或个人账户。"""

from datetime import timedelta
from types import SimpleNamespace
from uuid import uuid4

import pytest
from app.services import fund_008888_exposure as exposure
from app.services import fund_008888_sandbox_identity as identity
from app.services import fund_008888_sandbox_prepare as prep
from app.services import fund_008888_sandbox_prepare_deferred as late
from app.services import fund_008888_sandbox_prepare_nav as nav
from app.services import fund_008888_supplement_disclosures as notices
from app.services import fund_ready_index_precision as precision
from app.services.direction_1d_protocol import digest
from app.services.fund_daily_commander import identity as binding
from app.services.fund_exposure_common import read, save

DAY = "2026-12-21"
CUTOFF = prep.cutoff_for(DAY)
START = CUTOFF + timedelta(hours=12)
CODE = "008888"


@pytest.mark.parametrize("late_version", [False, True])
def test_read_only_nav_does_not_register_missing_or_backdate_late_versions(late_version):
    from app.repositories import direction_1d as repo

    date = CUTOFF.date() - timedelta(days=3)
    missing, seen = [], []
    version = dict(version_id="observed", received_at=CUTOFF, expires_at=CUTOFF + timedelta(days=1))
    rows = [dict(nav_date=date + timedelta(days=i), unit_nav="1.5042", ann_date=date,
                 content_hash=digest(i)) for i in (0, 1)]

    def execute(sql, params):
        assert str(sql).lstrip().startswith("SELECT") and params["code"] == CODE
        seen.append(params["day"])
        result = version if params["day"] == date else (
            dict(version, received_at=CUTOFF + timedelta(seconds=1)) if late_version else None)
        return SimpleNamespace(mappings=lambda: SimpleNamespace(one_or_none=lambda: result))

    args = SimpleNamespace(execute=execute), CODE, {"source_id": "source"}, rows, CUTOFF
    recorded = repo.observe(*args, existing_only=True, missing_versions=missing)
    assert seen == [r["nav_date"] for r in rows]
    assert missing == [str(rows[1]["nav_date"])]
    assert len(recorded) == 1 and recorded[0]["version_id"] == "observed"
    with pytest.raises(ValueError, match="NAV_VERSION_AFTER_CUTOFF" if late_version else "NAV_VERSION_MISSING"):
        repo.observe(*args, existing_only=True)
    version["expires_at"] = CUTOFF
    with pytest.raises(ValueError, match="EVIDENCE_EXPIRED"):
        repo.observe(*args, existing_only=True, missing_versions=[])


@pytest.fixture
def sandbox(tmp_path, monkeypatch):
    monkeypatch.setattr(identity, "BASE", tmp_path)
    monkeypatch.setattr(prep, "owner_id", lambda: "fixture-owner")
    monkeypatch.setattr(prep, "_holdings", lambda owner, code: {CODE: True})
    planning = dict(window_open_at=CUTOFF.replace(minute=0).isoformat(),
                    deadline_at=(CUTOFF.replace(minute=0) + timedelta(days=1)).isoformat(),
                    base_nav_date=DAY, target_nav_date="2026-12-22",
                    generation_policy="CN_NAV_NEXT_VALUATION_MIDNIGHT_V1")
    monkeypatch.setattr(prep, "window", lambda at: planning)
    return identity.folder(DAY, "fixture") / "batch"


def test_new_trial_reads_only_prior_index_and_retains_its_own_daily_queries(sandbox, tmp_path, monkeypatch):
    state, cutoff = prep._start(sandbox, DAY, str(uuid4()), START)
    assert state["announcement_history"] == "OWNER_ORIGINALS_V1"
    history = tmp_path / ".local-runs"
    monkeypatch.setattr(identity, "PROJECT", tmp_path)
    monkeypatch.setattr(notices.company, "ROOT", history / "originals")
    monkeypatch.setattr(precision, "owner_id", lambda: "fixture-owner")
    doc = dict(identity=binding(state), cutoff=cutoff.isoformat(),
               details={"summary": {"missing_company_channels": {}}})
    book = {"top10": [dict(code=f"10000{i}.SZ", combined_pct="2.50", name="模拟" + str(i)) for i in range(10)]}
    roots = []

    def queries(root, *args):
        roots.append(root)
        return {("100001", "a"): ("2026-12-18", "2026-12-18T15:00:00+08:00", "新产品发布")}, [], {}

    def prior(root, ctx, stocks, at, guard):
        roots.append(root)
        assert at == cutoff and ctx == doc["identity"]
        return {"pdf": dict(title="新产品发布")}, set(), [], []

    monkeypatch.setattr(notices, "_query_index", queries)
    monkeypatch.setattr(notices, "_history", prior)
    monkeypatch.setattr(notices, "_previous", lambda root, *args: roots.append(root))
    monkeypatch.setattr(notices, "_financials", lambda *args: None)
    monkeypatch.setattr(notices, "_leads", lambda root, doc, stocks, *args:
                        roots.append(root) or {s: {"count": 0} for s in stocks})
    monkeypatch.setattr(notices, "_read_original", lambda *a: ("100001", "", dict(listed="2026-12-18")))
    result = notices.companies(sandbox.parent, doc, book, cutoff, lambda: None)
    assert result["matched"] == 1 and roots == [sandbox.parent, history, history] + [sandbox.parent] * 6
    assert read(sandbox / "run.json") == state
    assert not history.exists()
    monkeypatch.setattr(precision, "owner_id", lambda: "wrong")
    with pytest.raises(ValueError, match="HISTORY_BINDING"):
        notices._history_root(sandbox.parent, doc, cutoff)
    with pytest.raises(ValueError, match="SAMPLE_BINDING"):
        notices._history_root(sandbox.parent, doc, cutoff + timedelta(minutes=1))
    del state["announcement_history"]
    save(sandbox / "run.json", state, replace=True, share_materials=False)
    assert notices._history_root(sandbox.parent, doc, cutoff) is None


def test_fresh_start_binds_date_owner_and_single_holding_once(sandbox):
    trial = str(uuid4())
    state, cutoff = prep._start(sandbox, DAY, trial, START)
    assert cutoff == CUTOFF and state["created_at"] == START.isoformat()
    assert state["sandbox_008888"] == "FRESH_V1" and not state["formal"] and not state["published"]
    assert state["scope_selection"]["ranked"] == [{"fund_code": CODE}]
    assert prep.scope_of(state).batch_id == trial
    with pytest.raises(ValueError, match="DIRECTORY_USED"):
        prep._start(sandbox, DAY, str(uuid4()), START)
    assert identity.bound(sandbox) == state
    with pytest.raises(ValueError, match="IDENTITY"):
        identity.bound(sandbox, dict(state, supplement_run_id=str(uuid4())))


def test_only_own_start_receipt_may_precede_batch(sandbox):
    job = str(uuid4())
    marker = dict(trial=sandbox.parent.name, day=DAY, job_id=job, fund_code=CODE, formal=False,
                  started_at=START.isoformat(), window=prep.window(CUTOFF))
    save(sandbox.parent / "start.json", marker, share_materials=False)
    with pytest.raises(ValueError, match="FRESH_START"):
        prep._start(sandbox, DAY, str(uuid4()), START)
    state, _ = prep._start(sandbox, DAY, job, START)
    assert state["supplement_run_id"] == job


def test_channel_checked_before_persist_and_after_readback(sandbox, monkeypatch):
    from app.services import fund_008888_sandbox_trade as trade

    state, _ = prep._start(sandbox, DAY, str(uuid4()), START)
    task = dict(field="advice_conditions", fund_code=CODE, required_date=DAY)
    key = prep.task_key(task)
    initial = {key: dict(task, status="NOT_ATTEMPTED")}
    calls = []
    monkeypatch.setattr(prep.discovery, "collect", lambda *a, **kw: dict(
        identity=binding(state), evidence_eligible=False, shared_cache_hits=0))
    monkeypatch.setattr(prep.auto, "stage", lambda *a, **kw: {key: dict(task, status="REVIEW_REQUIRED")})

    def stage(batch, current, rows, *, guard):
        assert not (batch / "supplement-funds/008888.json").exists()
        calls.append("stage")
        return rows

    def check(batch, current, rows):
        assert read(batch / "supplement-funds/008888.json")["items"] == rows
        calls.append("readback")

    monkeypatch.setattr(trade, "stage_if_available", stage)
    monkeypatch.setattr(trade, "readback_if_staged", check)
    rows, _ = prep._sign(sandbox, state, dict(tasks=[task]), initial, START + timedelta(minutes=15), lambda: None)
    assert rows == [dict(task, status="REVIEW_REQUIRED")] and calls == ["stage", "readback"]


def test_fresh_event_checks_do_not_scan_daily_batches(sandbox, monkeypatch):
    from app.services import fund_008888_operations_watch as ops

    prep._start(sandbox, DAY, str(uuid4()), START)
    monkeypatch.setattr(ops, "ROOT", SimpleNamespace(glob=lambda *_: pytest.fail("不应扫描历史日批")))
    gaps = []
    values, meta = ops._events({}, CUTOFF, {}, CUTOFF.date(), {}, gaps, fresh_batch=sandbox)
    assert not values and meta["events_checked_through"] is None and gaps


@pytest.mark.parametrize("problem", ["history", "unbound", "early", "expired", "other_scope"])
def test_start_rejects_nonfresh_inputs_before_creating_batch(sandbox, monkeypatch, problem):
    job, started = str(uuid4()), START
    if problem == "history":
        (sandbox.parent / "daily-directory-samples").mkdir(parents=True)
    elif problem == "unbound":
        job = "fixture"
    elif problem == "early":
        started = CUTOFF - timedelta(seconds=1)
    elif problem == "expired":
        started += timedelta(days=1)
    else:
        monkeypatch.setattr(prep, "_holdings", lambda *a: {"002112": True})
    with pytest.raises(ValueError):
        prep._start(sandbox, DAY, job, started)
    assert not sandbox.exists()


def test_fresh_nav_receipt_uses_own_root_and_rejects_corruption(sandbox):
    root = sandbox / "nav"
    pages = nav._Pages(root, CUTOFF, {}, None, lambda: None)
    raw = b'{"status":"fixture"}'
    version = pages._save_raw(raw)
    assert pages._read_raw(version) == raw
    (root / "raw" / (version + ".json")).write_bytes(b"mismatch")
    with pytest.raises(ValueError, match="NAV_RAW"):
        pages._save_raw(raw)


def test_portfolio_uses_registered_quarters_without_old_day_ledgers(tmp_path, monkeypatch):
    refs, checks, store = {}, [], {}
    for code, (field, section) in exposure.QUARTER.items():
        entry = dict(id="article-" + code)
        ref = refs[field] = dict(sha256=digest(code))
        report = dict(id=ref["sha256"], sourceArticleId=entry["id"], endDate="2026-09-30")
        item = dict(entry=entry, fingerprint=digest(entry), report_id=report["id"], status="PUBLISHED",
                    issues=[], source=ref)
        store[tmp_path / (code + ".json")] = dict(reports=[report], companies=[])
        catalog = {"fund_code" if code == CODE else "target_fund_code": code, "entries": {entry["id"]: item}}
        store[tmp_path / section / "funds" / (code + ".json")] = catalog
    monkeypatch.setattr(exposure, "get_settings", lambda: SimpleNamespace(fund_material_directory=tmp_path))
    monkeypatch.setattr(exposure, "REPORT_REFS", digest(refs))
    monkeypatch.setattr(exposure, "_local", lambda path: store[path])
    monkeypatch.setattr(exposure, "read", lambda *_: pytest.fail("旧批次不能作为披露原件索引"))
    monkeypatch.setattr(exposure, "_quarter", lambda c, d, r, t: checks.append((c, r["sha256"], t)))
    monkeypatch.setattr(exposure, "_combine", lambda *_: True)
    assert exposure._disclosed(CUTOFF) == (True, [])
    assert checks == [(code, digest(code), CUTOFF) for code in exposure.QUARTER]
    item["status"] = "UNVERIFIED"
    with pytest.raises(ValueError, match="REPORT_REGISTRATION"):
        exposure._disclosed(CUTOFF)
    item["status"] = "PUBLISHED"
    item["source"] = dict(sha256=digest("replacement"))
    with pytest.raises(ValueError, match="REPORT_REFERENCE"):
        exposure._disclosed(CUTOFF)


def test_explicit_identity_proof_does_not_accept_another_document():
    with pytest.raises(ValueError, match="IDENTITY_REFERENCE"):
        exposure.identity_report(dict(document_id="other"), CUTOFF)


def test_deferred_keeps_missing_official_dates_and_diagnosis_pending(sandbox, monkeypatch):
    from app.commands.verify_holding_advice import VERSION
    from app.services.fund_f03_preparation import scope_of

    state, _ = prep._start(sandbox, DAY, str(uuid4()), START)
    jobs = [dict(fund_code=CODE, field=k, status="NOT_ATTEMPTED") for k in sorted(late.account.DEFERRED)]
    path = sandbox / "supplement-funds/008888.json"
    ledger = dict(job_id=state["supplement_run_id"], window=state["window"], items=jobs)
    save(path, ledger, share_materials=False)
    original = dict(fundCode=CODE, status="SCORED")
    save(sandbox / "rating-public.json", original, share_materials=False)
    expiry = (START + timedelta(hours=2)).isoformat()
    rating = dict(original, ratingRef="fresh-rating", validUntil=expiry)
    item = dict(fund_code=CODE, report_id="same", decision="HOLD", advice_state="QUALIFIED",
                inputs_current=True, read_back=True, company_release_id="fresh",
                company_source_cutoff=CUTOFF.isoformat(),
                announcement_evidence_current=True, advice_body_current=True, checklist_current_predictions=False)
    periods = [dict(record_ids=[f"fresh:{CODE}:{k}"], direction_available=True, review_complete=True, horizon=k)
               for k in ("T1", "T5_V1", "T20_V1", "M6_V1")]
    execution = dict(status="PENDING", binding=digest(scope_of(state).keys()), code=CODE, missing=["POSITION_REVIEW"])
    business = dict(identity=binding(state), fund_code=CODE, periods=periods, ratings=dict(
        scope=[CODE], checklist_month_covered=[CODE], readback=[rating]),
        advice=dict(items=[item], f03_execution=dict(execution, receipt_hash=digest(execution))))
    save(sandbox / "fund-business/008888/business-status.json", business, share_materials=False)
    evidence = dict(fundCode=CODE, releaseId="fresh", sourceCutoff=CUTOFF.isoformat())
    view = dict(adoptedAt=START.isoformat(), periods=[dict(kind="ESTIMATED_OUTLOOK")] * 4)
    forecast = dict(fundCode=CODE, adviceEvidence=evidence, window={}, review=view)
    report = dict(reportId="same", fundCode=CODE, decision="HOLD", adviceState="QUALIFIED", validUntil=expiry,
                  strategyVersion=VERSION,
                  generatedAt=START.isoformat(), predictionSnapshot=dict(view, adviceEvidence=evidence,
                  currentForecastWindow={}), ratingSnapshot=rating, periodAssessments=view["periods"])
    page = dict(renderer="VUE_SSR", component="HoldingAdviceDetails.vue", renders=2, same_content=True,
                live_browser=False, companies=10, html_hash=digest("page"))
    html = sandbox / "isolated-advice.html"
    html.write_text("page", encoding="utf-8")
    monkeypatch.setattr(late, "rating_breakdown", lambda *a, **kw: {"kind": "估算分"})
    monkeypatch.setattr(late, "_complete_advice_body", lambda *a: True)
    monkeypatch.setattr(late, "now", lambda: START + timedelta(minutes=3))
    monkeypatch.setattr(late, "_due_inventory", lambda scope: dict(mode="DUE_INVENTORY_ONLY", due=75))
    args = dict(business=business, forecast=forecast, report=report, page=page)
    result = late.verify(sandbox, state, **args)
    assert result["checked"] == 4 and not result["verified"] and result["verified_count"] == 0
    assert result == late.verify(sandbox, state, **args)
    assert "HOLDING_DIAGNOSIS" in result["rows"][0]["pending"]
    assert "OFFICIAL_DATES" in result["rows"][1]["pending"]
    assert result["rows"][2]["proof"]["isolated_render_checked"]
    assert not result["rows"][2]["proof"]["page_reopened"]
    assert "PAGE_READBACK" in result["rows"][2]["pending"]
    assert result["rows"][3]["pending"] == ["DUE_OUTCOME_RECEIPTS"]
    assert result["rows"][3]["proof"]["inventory"]["due"] == 75
    assert not result["rows"][3]["proof"]["read_back"]
    assert read(path) == ledger
    with pytest.raises(ValueError, match="REPORT_BINDING"):
        late.verify(sandbox, state, **dict(args, report=dict(report, strategyVersion="old")))
    html.write_text("changed", encoding="utf-8")
    with pytest.raises(ValueError, match="LATE_PAGE"):
        late.verify(sandbox, state, **args)
