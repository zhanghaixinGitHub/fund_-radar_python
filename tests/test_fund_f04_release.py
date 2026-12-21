"""三端只读核对。假数据只在进程内传递，禁止将样例作为现场发布。"""

import json
from copy import deepcopy
from datetime import datetime
from types import SimpleNamespace

import pytest
from app.services import fund_f04_release as check
from app.services.direction_1d_protocol import digest
from app.services.fund_daily_analysis import VERSION as ANALYSIS
from app.services.fund_daily_commander import identity
from app.services.fund_daily_quality import CROSS_MARKET_FIELDS, rating_breakdown
from app.services.fund_f03_impact import impacts, verify_rating
from app.services.fund_f03_preparation import scope_of
from app.services.fund_rating_chip_composite import WEIGHTS
from app.services.fund_rating_reviewed_snapshot import KEYS

NOW = datetime.fromisoformat("2026-12-17T08:01:00+08:00")


def sample(code):
    us = code == "017437"
    window = dict(window_open_at="2026-12-17T00:00:00+08:00", deadline_at="2026-12-18T00:00:00+08:00",
                  base_nav_date="2026-12-17", target_nav_date="2026-12-18")
    state = dict(scope=[code], owner_user_id="sample", scope_hash=digest([code]), supplement_run_id="run",
                 checked_at="2026-12-17T07:01:00+08:00", window=window,
                 scope_selection=dict(policy="SINGLE_HOLDING", fund_code=code, ranked=[dict(fund_code=code)]))
    cutoff = check.scheduled_information_cutoff(window, code)
    rating = dict(fundCode=code, ratingRef="rating", status="SCORED", asOfDate="2026-11-30", score="60",
                  scoreCoverage=dict(pointWeight="100", missingWeight="0"),
                  dimensions=[dict(key=KEYS[k], score="60", explanation="取值状态：当期") for k in WEIGHTS])
    periods = [dict(horizonId=h, kind="DATED_ANALYSIS", decision="UP", sourceCutoff=cutoff.isoformat(),
                    startDate="2026-12-18", endDate="2026-12-18", summary="当日判断" + h,
                    primaryReason="主要依据" + h, counterReason="相反依据" + h,
                    conditions=["改变条件" + h], limitations=["可能变化" + h]) for h in check.PERIODS]
    periods[2].update(kind="ESTIMATED_OUTLOOK", endDate=None, estimatedEndDate="2027-01-14",
                      estimatedEndDateBasis="原规则", excludedFromAccuracy=True)
    review = dict(fundCode=code, adoptedAt="2026-12-17T07:20:00+08:00", periods=periods)
    forecast = dict(fundCode=code, review=review,
                    window=dict(targetNavDate=window["target_nav_date"], baseNavDate=window["base_nav_date"]))
    prediction = dict(review, currentForecastWindow=forecast["window"])
    position = dict(fundCode=code, shares="1")
    report = dict(reportId="example", fundCode=code, strategyVersion=check.VERSION, decision="HOLD",
                  applicability="CURRENT", adviceState="QUALIFIED",
                  generatedAt="2026-12-17T07:30:00+08:00", validUntil="2026-12-17T11:00:00+08:00",
                  summary="暂时维持原判断", executionConstraints=["核申赎和确认、到账、费用、重叠"],
                  missingOptionalFactors=["受限资料仍待核实"], reassessmentConditions=["新条件生效后再看"],
                  personalSnapshot=dict(position=position), positionSnapshot=position,
                  ratingSnapshot=rating, predictionSnapshot=prediction, periodAssessments=periods)
    page = dict(url="http://127.0.0.1:5173/portfolio/advice?fund=" + code,
                captured_at="2026-12-17T07:40:00+08:00", companies=[], periods=[], limits="")
    if us:
        page["panel"] = ("继续持有 暂时维持原判断 本次缺少什么 受限资料仍待核实 "
                         "操作前需要留意 核申赎和确认、到账、费用、重叠 什么变化后需要再看 新条件生效后再看")
        for p in periods:
            kind = "参考" if p["kind"] == "ESTIMATED_OUTLOOK" else ""
            header = check.LABELS[p["horizonId"]] + " · " + kind + "偏上"
            end = p["endDate"] or "预计 2027-01-14（待确认）"
            page["periods"].append(" ".join([header, "2026-12-18 →", end, p["summary"], p["primaryReason"],
                                             "反对因素与取舍：" + p["counterReason"], *p["limitations"],
                                             "资料截至 2026/12/17 07:00:00"]))
    else:
        companies = [dict(stockCode=str(n), name="公司" + str(n), weightPct="5.00", impact="影响" + str(n),
                          reason="原因" + str(n)) for n in range(10)]
        companies[2]["publishedAt"] = "2026-12-16T15:30:00+08:00"
        evidence = dict(fundCode=code, releaseId="release", sourceCutoff=cutoff.isoformat(),
                        holdingAsOf="2026-09-30", coveragePct="50", companies=companies)
        forecast["adviceEvidence"] = prediction["adviceEvidence"] = evidence
        report["adviceBrief"] = dict(evidence, action="继续持有，暂缓加仓", reasons=["原依据仍有效"],
                                     reconsider="新条件生效后再看")
        report["diagnosisSnapshot"] = dict(disclosedOverlap=dict(checked=True, additionalAmount="12.00",
                                                               reportDate="2026-09-30"))
        overlap = "按当时已披露的持仓估算，你持有的其他基金约有12.00元也投向同一批股票。"
        panel = ["继续持有，暂缓加仓", "为什么先持有", "原依据仍有效"]
        if code == "008888":
            panel.append(overlap)
        panel.extend(["什么时候考虑减仓", "新条件生效后再看", "依据截至 2026/12/17 00:30:00"])
        if code == "002112":
            panel.extend(["持仓重叠", overlap, "近期公告与前十大公司影响", "按 2026-09-30 季报披露的前十大股票"])
        else:
            panel.extend(["前十家公司对基金的影响", "按 2026-09-30 季报合并基金直接持股与底层ETF间接持股"])
        panel.append("约占基金净资产 50%。")
        page["companies"] = [f"公司{n} 5.00% " + ("12月16日 15:30 " if n == 2 else "")
                             + f"影响{n} 原因{n}" for n in range(10)]
        page["panel"] = "\n".join(panel + page["companies"])
    receipt = dict(fund_code=code, read_back=True, report_id="example", decision="HOLD", advice_state="QUALIFIED",
                   reassessment_conditions=report["reassessmentConditions"], missing=report["missingOptionalFactors"],
                   execution_constraints=report["executionConstraints"])
    business = dict(fund_code=code, identity=identity(state), advice={"items": [receipt]},
                    ratings=dict(scope=[code], readback=[rating], checklist_month_covered=[code]),
                    periods=[dict(horizon=h, record_ids=[f"release:{code}:{h}"], direction_available=True,
                                  review_complete=True, status="SAVED_AND_READ_BACK") for h in check.PERIODS])
    analysis = dict(version=ANALYSIS, fund_code=code, basis_hash="fixture", metrics={"one": 1},
                    cutoff=cutoff.isoformat(), periods={h: {"decision": "UP"} for h in check.PERIODS})
    quality = dict(fund_code=code, issues=[], passed=True, information_cutoff=cutoff.isoformat(),
                   rating=rating_breakdown(code, rating, day=cutoff.date()), refresh={"fixture": True},
                   ledger=dict(cross_market={k: "VERIFIED" for k in CROSS_MARKET_FIELDS}),
                   release=dict(release_id="release", periods=sorted(check.PERIODS), analysis=analysis,
                                market={"ok": 1}))
    if us:
        cross = {h: {field: digest([h, field]) for field in CROSS_MARKET_FIELDS} for h in check.PERIODS}
        receipt = dict(binding=digest(scope_of(state).keys()), status="VERIFIED", code=code, cross_market=cross,
                       version=digest("account-version"), checked_at="2026-12-17T07:31:00+08:00")
        business["advice"]["f03_execution"] = dict(receipt, receipt_hash=digest(receipt))
        analysis["f03"] = dict(execution_hash=digest(receipt), outputs=impacts([], cutoff))
        verify_rating(quality["rating"], analysis["f03"])
    pages = [page, dict(deepcopy(page), captured_at="2026-12-17T07:55:00+08:00")]
    return SimpleNamespace(state=state, business=business, report=deepcopy(report), forecast=forecast, quality=quality,
                           pages=pages, code=code, cutoff=cutoff)


def compare(s):
    return check._compare(s.state, s.business, s.report, s.forecast, s.quality, checked_at=NOW)


def observe(s):
    return check.check_pages(s.report, s.pages, cutoff=s.cutoff, checked_at=NOW)


@pytest.mark.parametrize("code", sorted(check.CODES))
def test_vue_detail_redirect_must_target_this_fund_and_current_advice(code):
    s = sample(code)
    for page in s.pages:
        page["url"] = f"http://127.0.0.1:5173/portfolio/{code}?tab=advice"
    assert observe(s)["views"] == 2
    for path in ("000000?tab=advice", code + "?tab=advice&reportId=old", code + "?tab=holding"):
        s.pages[1]["url"] = "http://127.0.0.1:5173/portfolio/" + path
        with pytest.raises(ValueError, match="PAGE_SCOPE"):
            observe(s)


@pytest.mark.parametrize("code", sorted(check.CODES))
def test_reopened_exact_report_with_estimate_separate(code):
    s = sample(code)
    assert compare(s)["estimated"] == 1 and compare(s)["dated"] == 3
    assert observe(s)["views"] == 2
    assert check.self_check()["production_accepted"] == 0
    if code == "002112":
        s.report["diagnosisSnapshot"]["disclosedOverlap"] = {"checked": False}
        for page in s.pages:
            page["panel"] = page["panel"].replace(
                "按当时已披露的持仓估算，你持有的其他基金约有12.00元也投向同一批股票。", "当时的持仓重叠仍待核实。")
        assert observe(s)["views"] == 2
    if code == "017437":
        del s.business["advice"]["f03_execution"]["cross_market"]["M6_V1"]["fees"]
        with pytest.raises(ValueError, match="EXECUTION"):
            compare(s)


@pytest.mark.parametrize("failure", [
    "decision", "owner", "scope", "window", "adopted", "version", "position", "advice",
    "stale", "rating", "release", "batch", "change", "restriction", "wrong_day", "missing",
])
def test_java_must_bind_current_rating_advice_and_four_actual_periods(failure):
    s = sample("017437")
    row = s.report
    if failure == "decision":
        row["periodAssessments"][0]["decision"] = "DOWN"
    elif failure == "owner":
        row["personalSnapshot"]["position"]["fundCode"] = "002112"
    elif failure == "scope":
        row["fundCode"] = "002112"
    elif failure == "window":
        s.forecast["window"]["baseNavDate"] = "2026-12-14"
    elif failure == "adopted":
        s.forecast["review"]["adoptedAt"] = "2026-12-17T02:30:00+08:00"
    elif failure == "version":
        row["strategyVersion"] = "LEGACY"
    elif failure == "position":
        row["personalSnapshot"]["position"]["shares"] = "0"
    elif failure == "advice":
        row["reportId"] = "another"
    elif failure == "stale":
        row["applicability"] = "CHANGED"
    elif failure == "rating":
        row["ratingSnapshot"]["ratingRef"] = "changed"
    elif failure == "release":
        s.business["periods"][1]["record_ids"] = ["different:017437:T5_V1"]
    elif failure == "batch":
        s.quality["release"]["release_id"] = "different"
    elif failure == "change":
        s.quality["release"]["analysis"]["periods"]["T1"]["decision"] = "DOWN"
    elif failure == "restriction":
        s.quality["ledger"]["cross_market"]["fees"] = "PENDING"
        row["adviceState"] = s.business["advice"]["items"][0]["advice_state"] = "READY"
    elif failure == "wrong_day":
        for periods in [s.forecast["review"]["periods"], row["periodAssessments"]]:
            periods[2]["sourceCutoff"] = "2026-12-17T07:02:00+08:00"
    elif failure == "missing":
        del s.quality["ledger"]["cross_market"]["overlap"]
    with pytest.raises(ValueError):
        compare(s)


@pytest.mark.parametrize("code", ["002112", "008888"])
@pytest.mark.parametrize("failure", ["url", "repeat", "stale", "weight", "notice", "heading", "order", "reopen",
                                     "restrictions", "amount", "count", "extra", "action", "date", "time"])
def test_domestic_screen_layout_and_reopen(code, failure):
    s = sample(code)
    page = s.pages[-1]
    if failure == "url":
        page["url"] += "&fund=017437"
    elif failure == "repeat":
        page["panel"] += "\n原依据仍有效"
    elif failure == "stale":
        page["panel"] += "\n已有建议需重新评估"
    elif failure == "weight":
        page["companies"][0] = page["companies"][0].replace("5.00", "5.01")
    elif failure == "notice":
        page["companies"][2] = page["companies"][2].replace("12月16日 15:30", "")
    elif failure == "heading":
        page["panel"] = page["panel"].replace("为什么先持有", "")
    elif failure == "order":
        page["companies"].reverse()
    elif failure == "reopen":
        s.pages.pop()
    elif failure == "restrictions":
        page["panel"] += "操作限制与复查条件"
    elif failure == "amount":
        page["panel"] = page["panel"].replace("12.00", "13.00")
    elif failure == "count":
        page["companies"].pop()
    elif failure == "extra":
        page["panel"] += "不一致的文字"
    elif failure == "action":
        page["panel"] = page["panel"].replace("继续持有", "考虑减仓")
    elif failure == "date":
        page["panel"] = page["panel"].replace("2026/12/17", "2026/12/16")
    elif failure == "time":
        page["captured_at"] = s.pages[0]["captured_at"]
    with pytest.raises(ValueError):
        observe(s)


@pytest.mark.parametrize("failure", ["reasons", "missing", "period", "direction", "estimate", "order", "limits"])
def test_us_actual_per_period_evidence_and_constraints(failure):
    s = sample("017437")
    page = s.pages[-1]
    if failure == "period":
        page["periods"].pop()
    elif failure == "direction":
        page["periods"][0] = page["periods"][0].replace("偏上", "偏下")
    elif failure == "estimate":
        page["periods"][2] = page["periods"][2].replace("预计", "")
    elif failure == "order":
        page["periods"].reverse()
    else:
        field = dict(reasons="相反依据T1", missing="受限资料仍待核实", limits="核申赎和确认、到账、费用、重叠")[failure]
        page["panel"] = page["panel"].replace(field, "")
        page["periods"] = [p.replace(field, "") for p in page["periods"]]
    with pytest.raises(ValueError):
        observe(s)


def _store(path, data):
    path.write_text(json.dumps({"hash": digest(data), "payload": data}), encoding="utf-8")


@pytest.fixture
def directory(tmp_path, monkeypatch):
    monkeypatch.setattr(check, "ROOT", tmp_path)
    folder = tmp_path / "daily-prediction-20261217-fund-002112"
    (tmp_path / "automation-owner").mkdir()
    (tmp_path / "automation-owner" / "account.json").write_text('{"owner_user_id":"sample"}')
    folder.mkdir()
    return folder


def test_wrong_account_rejected_before_any_business_or_network(directory):
    s = sample("002112")
    s.state["owner_user_id"] = "other"
    _store(directory / "run.json", s.state)
    with pytest.raises(ValueError, match="OWNER_SCOPE"):
        check.inspect_live(directory)


def test_empty_scope_does_not_construct_service_or_query_other_account(directory):
    s = sample("002112")
    s.state.update(scope=[], scope_hash=digest([]))
    s.state["scope_selection"]["ranked"] = []
    _store(directory / "run.json", s.state)
    assert check.inspect_live(directory)["status"] == "SKIPPED"


def test_comparable_readback_requires_actual_reopen_and_no_write(directory, monkeypatch):
    s = sample("002112")
    _store(directory / "run.json", s.state)
    business_file = directory / "fund-business" / s.code / "business-status.json"
    business_file.parent.mkdir(parents=True)
    _store(business_file, s.business)
    assert check.replay_history(directory)["evidence_eligible"] is False
    monkeypatch.setattr(check, "now", lambda: NOW)
    monkeypatch.setattr(check, "read_saved_advice", lambda *a, **k: [dict(read_back=True, inputs_current=True)])
    monkeypatch.setattr(check, "verify_quality", lambda *a: s.quality)
    calls = []

    def get(url):
        calls.append(url)
        if url.endswith("/current"):
            return s.report
        if url.endswith("/rating"):
            return s.business["ratings"]["readback"][0]
        assert url.endswith("/current-window?include_advice=true")
        return s.forecast

    backend = SimpleNamespace(get=get, settings=SimpleNamespace(core_service_base_url="http://127.0.0.1:8080"))
    args = directory, s.state, s.code, s.cutoff
    pending = check._inspect(*args, [], backend, [s.code])
    assert pending["issues"] == ["REOPEN_REQUIRED"] and not pending["passed"]
    matched = check._inspect(*args, s.pages, backend, [s.code])
    assert matched["passed"] and matched["vue"] == "REOPEN_VERIFIED" and matched["evidence_eligible"] is False
    assert "owner_user_id" not in json.dumps(matched)
    assert len(calls) == 9 and all("/generate" not in url for url in calls)
    s.business["identity"]["owner_hash"] = "foreign"
    _store(business_file, s.business)
    with pytest.raises(ValueError, match="RECEIPT"):
        check._inspect(*args, s.pages, backend, [s.code])
    assert len(calls) == 9
