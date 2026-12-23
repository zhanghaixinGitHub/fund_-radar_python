"""原批联合审阅适配。所有写入限于临时目录，正式持仓、发布库、钩子及行情接口不调用。"""

from contextlib import nullcontext
from datetime import datetime
from types import SimpleNamespace

import pytest
from app.services import fund_008888_auto_receipts as auto
from app.services import fund_008888_daily_business as business
from app.services import fund_008888_sandbox_release_advice as evidence
from app.services import fund_daily_advice as advice
from app.services import fund_daily_prediction_v2 as prediction
from app.services import fund_f03_preparation as preparation
from app.services import prediction_review_v2 as rules
from app.services import prediction_review_v2_publication as publication
from app.services import prediction_trial_v2 as trial
from app.services.direction_1d_protocol import digest
from app.services.fund_daily_analysis import PERIODS
from app.services.fund_exposure_common import read, save

CODE = "008888"
CUTOFF = "2026-12-24T00:30:00+08:00"
AT = datetime.fromisoformat(CUTOFF)


def _state():
    selection = dict(policy="SINGLE_HOLDING", fund_code=CODE, ranked=[dict(fund_code=CODE)])
    return dict(scope=[CODE], scope_selection=selection,
                scope_hash=digest([CODE]), checked_at=CUTOFF, owner_user_id="fixture", supplement_run_id="isolated",
                window=dict(base_nav_date=CUTOFF[:10], target_nav_date="2026-12-25", status="OPEN",
                            window_open_at="2026-12-24T00:00:00+08:00", deadline_at="2026-12-25T00:00:00+08:00",
                            generation_policy="CN_NAV_NEXT_VALUATION_MIDNIGHT_V1"),
                scheduled_market_refresh=dict(maintenance={}), research_runtime={"version": "fixture"})


@pytest.fixture
def directory(tmp_path, monkeypatch):
    monkeypatch.setattr(business, "now", lambda: AT)
    monkeypatch.setattr(business, "PROJECT", tmp_path)
    monkeypatch.setattr(publication, "PROJECT", tmp_path)
    monkeypatch.setattr(trial, "PROJECT", tmp_path)
    path = tmp_path / ".local-runs" / business.single_run_name(AT, CODE)
    path.mkdir(parents=True)
    save(path / "run.json", _state(), share_materials=False)
    return path


def _never(*args, **kwargs):
    pytest.fail("不得访问正式服务或继续下一步")


@pytest.mark.parametrize("stop", [False, {"stop_new_work": True}, {"before_new_work": "STOP"},
                                  {"business_allowed": False}, {"status": "PAUSED_TOKEN_RESERVE"}])
def test_guard_precedes_any_access(directory, monkeypatch, stop):
    monkeypatch.setattr(business, "_original", _never)
    with pytest.raises(ValueError, match="STOP|PAUSED"):
        business.prepare(directory, lambda: stop)
    result = business.submit(directory, {}, {}, lambda: stop)
    assert not result["passed"] and not result["read_back"] and result["blockers"]


def test_only_today_original_single_fund(directory, monkeypatch):
    monkeypatch.setattr(business, "_locked", _never)
    for name in ("batch", "daily-prediction-20261223-fund-008888", "daily-prediction-20261224-fund-002112"):
        with pytest.raises(ValueError, match="BUSINESS_DIRECTORY"):
            business.prepare(directory.with_name(name), lambda: None)
    assert business._state(directory) == _state()
    for change in ({"independent_rerun": True}, {"sandbox_008888": "FRESH_V1"},
                   {"status": "CLOSED"}, {"scheduled_market_refresh": {"formal": False}}):
        save(directory / "run.json", dict(_state(), **change), replace=True, share_materials=False)
        with pytest.raises(ValueError, match="BUSINESS_SCOPE"):
            business._state(directory)


def test_local_quotes_cannot_replace_prediction_receipts(directory, monkeypatch):
    state = _state()
    ledger = dict(items=[dict(field="CLOSE:980017.SZ", status="MISMATCH")], job_id="isolated",
                  window=state["window"], fund_code=CODE)
    save(directory / "supplement-funds/008888.json", ledger, share_materials=False)
    monkeypatch.setattr(auto, "audit", lambda *args: {"total": 1})
    monkeypatch.setattr(business, "_packet", _never)
    with pytest.raises(ValueError, match="UNVERIFIED_CLOSE_980017_SZ"):
        business._freeze(directory, None, state, digest(ledger), lambda: None)


def _frozen(directory, monkeypatch):
    state = _state()
    folder = directory / "analysis" / CODE / ("f" * 64) / "trial"
    data = dict(fund_code=CODE, batch_id="isolated", information_cutoff=CUTOFF, window=state["window"])
    source = dict(format="CODEX_FUND_INPUT_V1", input=data, input_hash=digest(data))
    path = directory / "sources/input.json"
    packet = dict(fund_code=CODE, periods={h: {} for h in PERIODS}, source_ready=True, source_path=str(path),
                  source_kind="FROZEN", source_hash=digest(source))
    manifest = dict(inventory={"owner_hash": digest("fixture")},
                    selection=[dict(fund_code=CODE, packet_hash=digest(packet))])
    save(folder / "manifest.json", manifest, share_materials=False)
    save(folder / "inputs/008888.json", packet, share_materials=False)
    save(path, source, share_materials=False)
    request = dict(trial_directory=str(folder), reviews_file=str(folder / "reviews.json"),
                   prepared_input=str(folder / "inputs/008888.json"), preparation_status="READ_AND_JUDGE")
    periods = [dict(horizon=h, status="READY") for h in PERIODS]
    monkeypatch.setattr(prediction, "adoption", lambda: {"status": "ADOPTED"})
    backend = SimpleNamespace(freeze=lambda *args: request, periods=lambda *args: periods)
    return backend, folder, packet, data, request, periods


def test_reads_original_trial_and_rejects_changed_source(directory, monkeypatch):
    backend, folder, packet, data, request, periods = _frozen(directory, monkeypatch)
    assert business._packet(directory, backend, _state(), lambda: None) == (folder, packet, data)
    save(directory / "sources/input.json", dict(format="CHANGED"), replace=True, share_materials=False)
    with pytest.raises(ValueError, match="ORIGINAL_PACKET_INVALID"):
        business._packet(directory, backend, _state(), lambda: None)
    request.update(reviews_file=str(directory / "elsewhere.json"))
    with pytest.raises(ValueError, match="BUSINESS_TRIAL"):
        business._packet(directory, backend, _state(), lambda: None)
    periods[0].update(generationStatus="WAITING_MATERIALS")
    with pytest.raises(ValueError, match="CURRENT_MATERIALS_REQUIRED"):
        business._packet(directory, backend, _state(), lambda: None)
    periods[0].update(generationStatus="SUCCEEDED", record_ids=["previous"])
    with pytest.raises(ValueError, match="ALREADY_REVIEWED"):
        business._packet(directory, backend, _state(), lambda: None)


def test_submit_recomputes_and_never_accepts_stale_context(directory, monkeypatch):
    monkeypatch.setattr(business, "_locked", lambda *a: nullcontext((_state(), SimpleNamespace(), "input")))
    monkeypatch.setattr(business, "_freeze", lambda *a: (None, None, None, dict(batch="current", evidence=["new"])))
    monkeypatch.setattr(business, "_review_file", _never)
    monkeypatch.setattr(business, "_commander", _never)
    result = business.submit(directory, {"batch": "current", "evidence": ["old"]}, {"batch": "current"}, lambda: None)
    assert result["blockers"] == ["DAILY_BUSINESS_CONTEXT_CHANGED"] and not result["passed"]


def test_all_four_review_checks_before_single_immutable_file(directory, monkeypatch):
    topics = {"breadth": dict(status="VERIFIED"), "operations": dict(status="LIMITED")}
    reviews = [dict(horizon=h, fund_analysis={"topics": topics}) for h in PERIODS]
    monkeypatch.setattr(business, "assemble", lambda *args: reviews)
    seen = []
    monkeypatch.setattr(rules, "validate_review_v2", lambda p, d, r, at: seen.append(r["horizon"]))
    signal = dict(status="CONFIRMED", assessment="本批样本整体下跌但无法推断未披露公司的表现。")
    answer = dict(advice=dict(market=signal, operations=signal))
    with pytest.raises(ValueError, match="ADVICE_UNVERIFIED_TOPIC"):
        business._review_file(directory, {}, {}, {}, answer, lambda: None)
    assert not (directory / "reviews.json").exists() and tuple(seen) == PERIODS
    answer["advice"]["operations"] = dict(signal, status="NOT_CONFIRMED")
    checksum, signals = business._review_file(directory, {}, {}, {}, answer, lambda: None)
    assert checksum == digest(reviews) and signals == answer["advice"]
    with pytest.raises(FileExistsError):
        business._review_file(directory, {}, {}, {}, answer, lambda: None)


def test_release_bound_evidence_and_public_readback(directory, monkeypatch):
    periods = [dict(horizon=h, record_ids=[f"new:{CODE}:{h}"], review_complete=True) for h in PERIODS]
    view = dict(adoptedAt=CUTOFF, periods=[dict(horizonId=h, sourceCutoff=CUTOFF) for h in PERIODS])
    release = dict(releaseId="new", adoptedAt=CUTOFF, status="ADOPTED")
    monkeypatch.setattr(evidence, "_companies", lambda *args: dict(companies=["checked"]))
    seen = []

    def forecast(code, include_advice=False):
        seen.append(include_advice)
        return {"review": view, "adviceEvidence": publication._advice_evidence(code, "new", CUTOFF)
                if include_advice else None}

    monkeypatch.setattr(publication, "current_forecast", forecast)
    with pytest.raises(ValueError, match="RELEASE_READBACK"):
        business._advice_evidence(directory, _state(), periods, dict(release, releaseId="previous"), {}, lambda: None)
    assert not seen
    business._advice_evidence(directory, _state(), periods, release, {}, lambda: None)
    assert seen == [False, True]
    assert read(publication.advice_evidence_path("new"))["companies"] == ["checked"]
    assert publication._advice_evidence(CODE, "new", CUTOFF.replace("24T", "23T")) is None
    with pytest.raises(ValueError, match="IMMUTABLE_ARTIFACT"):
        business._advice_evidence(directory, _state(), periods, release, {"market": "changed"}, lambda: None)


@pytest.mark.parametrize("stop", [None, "evaluation", "freeze", "publish"])
def test_original_fund_command_publishes_one_bound_trial_then_reads_advice(directory, monkeypatch, stop):
    # 原逐基金命令、四期循环和摘要落盘均照常执行。只替换对正式服务的访问。
    base = business.LocalDailyBackend
    service = object.__new__(business._Backend)
    state, steps = _state(), []
    service.directory = directory
    service.original = "this-batch"
    service.trial = directory / "trial"
    service.trial.mkdir()
    (service.trial / "reviews.json").write_text("[]", encoding="utf-8")
    service.review_hash = digest([])
    service.signals = {}
    service.release = None
    service.check = lambda: None
    service.context = lambda: (CUTOFF, "fixture", [CODE], state["window"])
    service.read_back = lambda *a: service.release is not None
    service.periods = lambda *a: [dict(horizon=h, status="READY" if not service.release else "SAVED_AND_READ_BACK")
                                  for h in PERIODS]
    monkeypatch.setattr(preparation, "bind", lambda *a: None)
    monkeypatch.setattr(business.fund, "assert_daily_budget", lambda *a: None)
    monkeypatch.setattr(business.fund, "supplement_input", lambda *a: "this-batch")
    monkeypatch.setattr(base, "prepare_monthly", lambda *a: steps.append("monthly") or {"status": "SUCCEEDED"})
    monkeypatch.setattr(base, "ratings", lambda *a: steps.append("rating") or {"readback": []})

    def freeze(self, code, horizon, folder):
        steps.append("freeze")
        if stop == "freeze":
            raise ValueError("SOURCE_CHANGED")
        path = folder / "reviewed-trial-ref.json"
        save(path, dict(trial_directory=str(service.trial)), share_materials=False)
        return dict(directory=str(folder), review_path=str(path), trial_directory=str(service.trial),
                    evaluation=dict(owner_scope_read_back=True, all_result_hashes_read_back=stop != "evaluation",
                                    results=[dict(horizon=h) for h in PERIODS]))

    def publish(self, code, horizon, folder, *args):
        steps.append("publish")
        if stop == "publish":
            raise ValueError("PUBLISH_FAILED")
        value = {"status": "ADOPTED", "releaseId": "fixture"}
        save(folder / "v2-import-receipt.json", value, share_materials=False)
        return value

    monkeypatch.setattr(base, "freeze", freeze)
    monkeypatch.setattr(base, "import_and_archive", publish)
    monkeypatch.setattr(business, "_advice_evidence", lambda *a: steps.append("evidence"))
    monkeypatch.setattr(base, "advice", lambda *a: steps.append("advice") or {"items": [{"fund_code": CODE}]})
    monkeypatch.setattr(advice, "read_saved_advice", lambda *a, **kw: steps.append("readback") or [
        dict(fund_code=CODE, read_back=True, inputs_current=True)])
    if stop:
        with pytest.raises(business._Halt, match="EVALUATION_CHANGED|SOURCE_CHANGED|PUBLISH_FAILED"):
            business.fund.advance_fund(directory, state, CODE, service, publish=True)
        assert steps == ["monthly", "rating", "freeze"] + (["publish"] if stop == "publish" else [])
    else:
        result = business.fund.advance_fund(directory, state, CODE, service, publish=True)
        assert steps == ["monthly", "rating", "freeze", "publish", "evidence", "advice", "readback"]
        assert result["advice"]["items"][0]["inputs_current"]
        assert read(directory / "fund-business" / CODE / "business-status.json") == result


@pytest.mark.parametrize("outcome", ["passed", "missing", "mismatch", "guard"])
def test_submit_needs_independent_verify_and_matching_finish(directory, monkeypatch, outcome):
    steps = []
    monkeypatch.setattr(business, "_publish", lambda *args: {"identity": business.identity(_state())})
    monkeypatch.setattr(business, "_summary", lambda *args: dict(read_back=True, blockers=[]))

    def commander(path, action, guard):
        guard()
        steps.append(action)
        ok = outcome != "missing"
        fingerprint = "other" if outcome == "mismatch" and action == "finish" else "same"
        return dict(can_finish=ok, live_verified=ok, status="SUCCEEDED" if ok else "INCOMPLETE",
                    verification_fingerprint=fingerprint)

    monkeypatch.setattr(business, "_commander", commander)
    reply = business.submit(directory, {}, {}, lambda: not (outcome == "guard" and "verify" in steps))
    assert reply["passed"] is (outcome == "passed")
    assert bool(reply["blockers"]) is not reply["passed"]
    assert steps == ["accept", "verify"] + (["finish"] if outcome in ("passed", "mismatch") else [])
