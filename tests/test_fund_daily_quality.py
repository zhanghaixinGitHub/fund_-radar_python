"""只写 pytest 临时目录。不启动任务，不访问真实账户或外网。"""

import json
from datetime import date, datetime
from hashlib import sha256
from types import SimpleNamespace

import pytest
from app.services import fund_daily_evidence as evidence
from app.services import fund_daily_quality as quality
from app.services import fund_daily_quality_readback as verify
from app.services.direction_1d_protocol import digest
from app.services.fund_daily_analysis import VERSION
from app.services.fund_daily_commander import business_result, identity
from app.services.fund_daily_scope import select_single_holding, single_run_name
from app.services.fund_daily_stop_gate import armed_ticket, evaluate_stop
from app.services.fund_materials_store import versioned_save
from app.services.prediction_daily_guidance import scheduled_information_cutoff
from app.services.prediction_window_v2 import POLICY

CODE = "017437"
AT = datetime.fromisoformat("2026-12-17T07:00:00+08:00")
CLOSE = "2026-12-16T16:00:00-05:00"
DAY = "2026-12-16"


def state_for(code=CODE):
    window = {"window_open_at": "2026-12-17T00:00:00+08:00", "deadline_at": "2026-12-18T00:00:00+08:00",
              "generation_policy": POLICY, "base_nav_date": "2026-12-17", "target_nav_date": "2026-12-18"}
    refresh = {"checked_at": AT.isoformat(), "scope": [code], "items": [{"fund_code": code, "status": "SUCCEEDED"}]}
    return {"scope": [code], "scope_selection": select_single_holding(code, [code]), "status": "RUNNING",
            "window": window, "checked_at": AT.isoformat(), "scheduled_market_refresh": refresh,
            "owner_user_id": "tester", "supplement_run_id": "only-job"}


def rating():
    return {"status": "PARTIAL", "asOfDate": "2026-11-30", "fundCode": CODE,
            "dimensions": [{"key": "cost", "score": "54"}],
            "scoreCoverage": {"pointWeight": "10", "intervalWeight": "15", "missingWeight": "75"}}


def cross_checks():
    return {field: {"status": "VERIFIED", "source": "适用公告及本人账本", "result": "已核实本项"}
            for field in quality.CROSS_MARKET_FIELDS}


@pytest.fixture
def market(tmp_path, monkeypatch):
    monkeypatch.setattr(evidence, "SOURCE_ROOT", tmp_path)
    docs = []

    def document(key, kind, body, published="2026-12-16T16:05:00-05:00"):
        content = json.dumps(body)
        raw = content.encode()
        path = tmp_path / (key + ".json")
        path.write_bytes(raw)
        host = "www.chinamoney.com.cn" if kind == "FX_REFERENCE_DATA" else "example.org"
        doc = {"id": key, "kind": kind, "body": content, "body_hash": digest(content), "codes": [CODE],
               "source_hash": digest(content), "published_at": published, "url": "https://" + host + "/" + key,
               "raw_path": str(path), "raw_sha256": sha256(raw).hexdigest()}
        docs.append(doc)
        return doc

    for key, symbol in (("ndx", "us.NDX"), ("holding", "usMETA.OQ"), ("qqq", "usQQQ.OQ")):
        document(key, "MARKET_DATA", {"trade_date": DAY, "symbol": symbol, "currency": "USD", "close": 125})
    document("fx", "FX_REFERENCE_DATA", {"date": DAY, "USD_CNY": "7.15"}, "2026-12-16T09:15:00+08:00")
    document("holding-report", "REPORT", {"holding": "META"}, "2026-10-27T10:10:00+08:00")
    document("contract", "PROSPECTUS", {"currency": "CNY", "session": "valuation day regular close"},
             "2026-02-02T10:10:00+08:00")
    document("NYSE", "EXCHANGE_CALENDAR", {"year": 2026}, "2026-02-02T10:10:00+08:00")
    quote = {"source_ref": "holding", "currency": "USD", "session": "REGULAR_CLOSE",
             "date": DAY, "closed_at": CLOSE, "close": "125.00"}
    report = {"endDate": "2026-09-30", "publishedDate": "2026-10-27"}
    data = {"fund_code": CODE, "window": state_for()["window"], "information_cutoff": AT.isoformat(),
            "forecast_calendar_verified": True, "report": report, "documents": docs,
            "calendar_evidence": {"base_date": "2026-12-17", "target_date": "2026-12-18",
                                  "policy": "QDII_CNY_VERIFIED_SESSION_V1", "calendar_refs": {"US": "NYSE"},
                                  "valuation_quotes": {"day": "valuation day", "close": "regular close", "fx": "CNY"},
                                  "report_ref": "holding-report", "prospectus_ref": "contract"},
            "companies": [{"code": "META.US", "weight_pct": "8.52", "quote": quote}],
            "market": {"QQQ.US": {**quote, "source_ref": "qqq"}}}
    checks = {"market_clock": SimpleNamespace(status="SUPPORTED", refs=["ndx"]),
              "fx_hedge": SimpleNamespace(status="LIMITED", refs=["fx"])}
    reading = [SimpleNamespace(kind="DOCUMENT", ref=k) for k in ("ndx", "fx")]
    return data, SimpleNamespace(checks=checks, reading=reading, decision="UP")


def test_winter_close_and_real_evidence(market):
    data, review = market
    evidence.validate_reading_evidence(data, review.reading, AT)
    result = quality.check_forecast_inputs(data, review, AT)
    assert result["session_close"] == CLOSE and result["fx_date"] == DAY
    assert result["disclosed_pct"] == result["priced_pct"] == "8.52"
    assert result["symbols"] == ["META"]


def test_disclosed_holdings_match_source_and_weight(tmp_path, market):
    data, _ = market
    watch = [{"security": "META.US", "direct_pct": 8.52}]
    frozen = {"market_cutoff": AT.isoformat(), "market_portfolio": {
        "reports": {CODE: data["report"]}, "watch": watch}}
    versioned_save(tmp_path / "fund-profiles.json", {CODE: frozen})
    quality.check_disclosed_portfolio(tmp_path, data, AT)
    data["companies"][0]["weight_pct"] = "9.52"
    with pytest.raises(ValueError, match="DISCLOSED_HOLDINGS_MISMATCH"):
        quality.check_disclosed_portfolio(tmp_path, data, AT)
    data["companies"].clear()
    with pytest.raises(ValueError, match="DISCLOSED_HOLDINGS_MISMATCH"):
        quality.check_disclosed_portfolio(tmp_path, data, AT)


@pytest.mark.parametrize("problem,reason", [
    ("late", "NOT_PUBLIC"), ("before_close", "NOT_PUBLIC"), ("stale", "WRONG_SECURITY_OR_SESSION"),
    ("fx_old", "PREVIOUS_PUBLICATION"), ("fx_host", "SOURCE_NOT_OFFICIAL"), ("wrong_day", "CUTOFF"),
    ("intraday", "QUOTE_MISMATCH"), ("wrong_company", "WRONG_SECURITY_OR_SESSION"),
    ("estimate", "VALUATION_WINDOW"), ("calendar", "VALUATION_WINDOW"), ("weight", "WEIGHT_INVALID"),
    ("no_ndx", "NDX_AND_OFFICIAL"), ("unpriced", "HOLDINGS_UNVERIFIED"), ("no_report", "HOLDING_OR_CONTRACT"),
    ("wrong_clause", "CONTRACT_CLAUSES"), ("no_calendar", "CALENDAR_SOURCE"),
    ("raw_intraday", "INTRADAY_AUXILIARY_ONLY"),
])
def test_overseas_failure(market, problem, reason):
    data, review = market
    docs, item = data["documents"], data["companies"][0]
    if problem == "late":
        docs[0]["published_at"] = "2026-12-17T07:00:01+08:00"
    elif problem == "before_close":
        docs[0]["published_at"] = "2026-12-16T15:59:50-05:00"
    elif problem == "stale":
        docs[1]["body"] = docs[1]["body"].replace(DAY, "2026-12-15")
    elif problem == "fx_old":
        docs[3]["body"] = docs[3]["body"].replace(DAY, "2026-12-15")
    elif problem == "fx_host":
        docs[3]["url"] = "https://www.chinamoney.com.cn.example.org/other"
    elif problem == "wrong_day":
        data["information_cutoff"] = "2026-12-17T00:30:00+08:00"
    elif problem == "intraday":
        item["quote"]["session"] = "INTRADAY"
    elif problem == "raw_intraday":
        docs[1]["body"] = json.dumps({**json.loads(docs[1]["body"]), "session": "REGULAR_INTRADAY"})
    elif problem == "wrong_company":
        item["code"] = "AAPL.US"
    elif problem == "estimate":
        data["forecast_calendar_verified"] = False
    elif problem == "calendar":
        data["calendar_evidence"]["target_date"] = DAY
    elif problem == "weight":
        item["weight_pct"] = "0"
    elif problem == "no_ndx":
        review.checks["market_clock"].refs = ["qqq"]
    elif problem == "unpriced":
        item.pop("quote")
    elif problem == "no_report":
        docs[4]["codes"] = ["002112"]
    elif problem == "wrong_clause":
        data["calendar_evidence"]["valuation_quotes"]["fx"] = "wrong rate"
    elif problem == "no_calendar":
        data["calendar_evidence"]["calendar_refs"]["US"] = "not-found"
    with pytest.raises(ValueError, match=reason):
        quality.check_forecast_inputs(data, review, AT)


def test_chip_score_sources_and_expiry():
    dims = [{"key": k, "explanation": f"取值状态：{s}。", "score": "50.00"}
            for k, s in zip(("efficiency", "return", "risk", "holdings", "cost"),
                            ("沿用 2026-08-31 实测", "当期", "当期", "默认分", "当期"), strict=True)]
    score = {**rating(), "dimensions": dims, "scoreCoverage": {"pointWeight": 60, "missingWeight": 40}}
    result = quality.rating_breakdown("008888", score)
    assert (result["measured_pct"], result["carried_pct"], result["default_pct"]) == ("60", "25", "15")
    dims[0]["explanation"] = "取值状态：沿用 2026-07-31 实测。"
    with pytest.raises(ValueError, match="TOO_OLD"):
        quality.rating_breakdown("008888", score)


def test_partial_intervals_and_no_real_score():
    state = state_for()
    row = rating()
    receipt = {"identity": identity(state), "fund_code": CODE, "ratings": {
        "readback": [row], "checklist_month_covered": [CODE], "newRule": {"items": [row]}}}
    result = business_result(receipt, state, CODE)
    assert result["rating_delivered"] and not result["rating_complete"]
    assert result["rating_coverage"]["interval_pct"] == "15"
    row["asOfDate"] = "2026-11-27"
    assert business_result(receipt, state, CODE)["rating_delivered"]
    receipt["ratings"]["checklist_month_covered"] = []
    assert not business_result(receipt, state, CODE)["rating_delivered"]
    receipt["ratings"]["checklist_month_covered"] = [CODE]
    row["scoreCoverage"].update(pointWeight="0", missingWeight="85")
    row["partialScore"] = "55"
    assert not business_result(receipt, state, CODE)["rating_delivered"]
    with pytest.raises(ValueError, match="WRONG_MONTH"):
        quality.rating_breakdown(CODE, row, day=date(2026, 11, 21))


def test_cross_market_pending_cannot_support_execution():
    cross = cross_checks()
    item = {"observations": {"cross_market": cross}}
    cross["settlement"].update(status="PENDING", next_check="查最新到账日")
    advice = {"decision": "HOLD", "execution_constraints": ["到账日待核"]}
    assert quality._cross_market(item, advice)["settlement"] == "PENDING"
    for invalid in ({"decision": "SELL"}, {"decision": "BUY"}, {"execution_constraints": []}):
        with pytest.raises(ValueError, match="UNRESOLVED"):
            quality._cross_market(item, {**advice, **invalid})
    del cross["fees"]
    with pytest.raises(ValueError, match="CHECK_REQUIRED:fees"):
        quality._cross_market(item, advice)


def test_readback_four_horizons_and_resolved_sources(market, monkeypatch):
    from app.services import prediction_review_v2 as review_api

    data, review = market
    packet = {"periods": {h: {"horizon": h} for h in quality.HORIZONS}}
    cases = []
    for h, period in packet["periods"].items():
        row = {"fund_code": CODE, "horizon": h, "decision": "UP"}
        record = {**row, "review": row, "packet_hash": digest(packet), "review_hash": digest(row),
                  "information_cutoff": AT.isoformat(), "period": period, "evaluated_at": AT.isoformat()}
        cases.append({"case": row, "analysis": record,
                      "workflow_identity": {"owner_hash": digest("tester"), "snapshot_verified": True}})
    checks = []
    monkeypatch.setattr(review_api, "validate_review_v2",
                        lambda *args, **kw: checks.append(args[2]["horizon"]) or review)
    monkeypatch.setattr(review_api, "validate_cross_horizons", lambda rs: len(rs) == 4)
    frozen = {"data": data, "packet": packet}
    assert verify._check_release(state_for(), CODE, AT, frozen, cases)["session_close"] == CLOSE
    assert set(checks) == quality.HORIZONS
    cases[2]["workflow_identity"]["owner_hash"] = digest("another")
    with pytest.raises(ValueError, match="REVIEW_CHANGED"):
        verify._check_release(state_for(), CODE, AT, frozen, cases)


@pytest.mark.parametrize("code", ["002112", "008888", "017437"])
def test_stop_requires_same_batch_quality(tmp_path, code):
    state = state_for(code)
    at = scheduled_information_cutoff(state["window"], code)
    directory = tmp_path / single_run_name(at, code)
    ticket = armed_ticket(directory, state, "thread", at, fund_code=code)
    control = {"status": "SUCCEEDED", "identity": identity(state)}
    snapshot = {"status": "SUCCEEDED", "can_finish": True, "live_verified": True}
    payload = {"session_id": "thread", "hook_event_name": "Stop"}

    def evaluate():
        return evaluate_stop(payload, ticket, at, state=state, snapshot=snapshot, control=control)[1]

    assert not evaluate()["accepted"]
    snapshot["daily_quality"] = {"fund_code": code, "information_cutoff": at.isoformat(), "passed": True, "issues": [],
                                 "rating": rating(), "refresh": {"status": "SUCCEEDED"},
                                 "release": {"release_id": "one", "periods": sorted(quality.HORIZONS),
                                             "market": {"fx_date": DAY}},
                                 "ledger": {"cross_market": cross_checks()}}
    assert not evaluate()["accepted"]
    snapshot["daily_quality"]["release"]["analysis"] = {
        "version": VERSION, "cutoff": at.isoformat(), "fund_code": code, "basis_hash": digest(code),
        "metrics": {"disclosed_pct": "60"}, "periods": dict.fromkeys(quality.HORIZONS, {"decision": "UP"})}
    assert evaluate()["accepted"]
    snapshot["daily_quality"]["information_cutoff"] = CLOSE
    assert not evaluate()["accepted"]


def test_same_release_without_directions_is_distinct_from_incomplete_or_mixed_reviews():
    periods = [{"record_ids": [f"r:{CODE}:{h}"], "horizon": h, "review_complete": True,
                "direction_available": h not in {"T1", "M6_V1"}} for h in reversed(verify.PERIODS)]
    with pytest.raises(verify.DirectionUnavailable, match="DAILY_RELEASE_DIRECTION_UNAVAILABLE:T1,M6_V1") as exc:
        verify._release_id(periods, CODE)
    assert exc.value.release_id == "r" and exc.value.horizons == ["T1", "M6_V1"]
    periods[0]["record_ids"][0] = "other" + periods[0]["record_ids"][0]
    with pytest.raises(ValueError, match="DAILY_RELEASE_MIXED"):
        verify._release_id(periods, CODE)
    periods[0]["review_complete"] = False
    with pytest.raises(ValueError, match="DAILY_RELEASE_PERIOD_NOT_VERIFIED"):
        verify._release_id(periods, CODE)
    periods[0].update(review_complete=True, direction_available=0)
    with pytest.raises(ValueError, match="DAILY_RELEASE_PERIOD_NOT_VERIFIED"):
        verify._release_id(periods, CODE)


def test_mixed_release_and_changed_refresh(tmp_path):
    periods = [{"record_ids": ["r:" + CODE + ":" + h], "horizon": h,
                "review_complete": True, "direction_available": True} for h in quality.HORIZONS]
    assert verify._release_id(periods, CODE) == "r"
    periods[1]["record_ids"][0] = "other" + periods[1]["record_ids"][0]
    with pytest.raises(ValueError, match="MIXED"):
        verify._release_id(periods, CODE)
    state = state_for()
    versioned_save(tmp_path / "simulation-market-refresh.json", state["scheduled_market_refresh"])
    assert verify._check_market_refresh(tmp_path, state, CODE)["status"] == "SUCCEEDED"
    state["scheduled_market_refresh"]["scope"] = ["002112"]
    with pytest.raises(ValueError, match="MISMATCH"):
        verify._check_market_refresh(tmp_path, state, CODE)


def test_ledger_unattempted_core_and_auxiliary(tmp_path, monkeypatch):
    from app.services import fund_exposure_common

    monkeypatch.setattr(fund_exposure_common, "PROJECT", tmp_path)
    code = "002112"
    state = state_for(code)
    proof = tmp_path / "attempt.json"
    proof.write_bytes(b'{"checked": true}')
    fields = ("advice_conditions", "advice_ledger", "prediction_exposure", "discovery_discussion")
    tasks = [{"field": name, "fund_code": code} for name in fields]
    rows = [{**task, "status": "REVIEW_REQUIRED", "observations": {"gap_effect": "QUALIFY"},
             "attempted_at": AT.isoformat(), "attempted_source": "original", "summary": "review",
             "next_source": "check", "evidence_ref": str(proof),
             "evidence_sha256": sha256(proof.read_bytes()).hexdigest()}
            for task in tasks]
    rows[-1]["status"] = "NOT_ATTEMPTED"
    header = {"job_id": "only-job", "window": state["window"]}
    versioned_save(tmp_path / "supplement-catalog.json", {**header, "tasks": tasks})
    ledger = tmp_path / "supplement-funds" / (code + ".json")
    versioned_save(ledger, {**header, "items": rows})
    cutoff = scheduled_information_cutoff(state["window"], code)
    assert quality.check_ledger(tmp_path, state, code, cutoff, {})["not_attempted"] == ["discovery_discussion"]
    rows[1]["status"] = "NOT_ATTEMPTED"
    versioned_save(ledger, {**header, "items": rows})
    with pytest.raises(ValueError, match="CORE_EVIDENCE_REQUIRED"):
        quality.check_ledger(tmp_path, state, code, cutoff, {})
    rows[1]["status"] = "REVIEW_REQUIRED"
    versioned_save(ledger, {**header, "items": rows})
    proof.write_bytes(b'{"checked": false}')
    with pytest.raises(ValueError, match="PROOF_CHANGED"):
        quality.check_ledger(tmp_path, state, code, cutoff, {})


@pytest.mark.parametrize("code", ["002112", "008888", "017437"])
def test_live_quality_binds_advice_to_four_saved_results(tmp_path, monkeypatch, code):
    state = state_for(code)
    instant = scheduled_information_cutoff(state["window"], code).isoformat()
    versioned_save(tmp_path / "simulation-market-refresh.json", state["scheduled_market_refresh"])
    current = {**rating(), "fundCode": code}
    if code == "008888":
        current["dimensions"] = [{"key": key, "score": 63, "explanation": "取值状态：当期。"}
                                 for key in ("efficiency", "return", "risk", "holdings", "cost")]
        current["scoreCoverage"] = {"pointWeight": 100, "missingWeight": 0}
    business = {"ratings": {"readback": [current]}, "periods": [
        {"horizon": h, "record_ids": [f"one:{code}:{h}"], "direction_available": True, "review_complete": True}
        for h in quality.HORIZONS]}
    advice = [{"fund_code": code, "company_release_id": "one", "company_source_cutoff": instant,
               "advice_body_current": True, "announcement_evidence_current": True, "constraints_current": True,
               "forecast_adopted_at": AT.isoformat(), "forecast_cutoffs": dict.fromkeys(quality.HORIZONS, instant)}]
    monkeypatch.setattr(verify, "_read_release", lambda *_: ({"data": {}}, [], AT))
    monkeypatch.setattr(verify, "_check_release", lambda *_: {"session_close": CLOSE})
    monkeypatch.setattr(verify, "check_disclosed_portfolio", lambda *_: None)
    monkeypatch.setattr(verify, "check_ledger", lambda *a, **kw: {"cross_market": cross_checks()})
    monkeypatch.setattr(verify, "readback_analysis", lambda *_: {
        "version": VERSION, "cutoff": instant, "fund_code": code, "basis_hash": digest(code),
        "metrics": {"disclosed_pct": "60"}, "periods": dict.fromkeys(quality.HORIZONS, {"decision": "UP"})})
    result = verify.verify_quality(tmp_path, state, business, advice)
    assert verify.quality_passed(state, result)
    advice[0].update(company_release_id="another", forecast_adopted_at=CLOSE)
    result = verify.verify_quality(tmp_path, state, business, advice)
    assert not verify.quality_passed(state, result)
    assert "DAILY_ADVICE_RELEASE_MISMATCH" in result["issues"]
