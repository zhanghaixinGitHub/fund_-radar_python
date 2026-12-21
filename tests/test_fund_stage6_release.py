"""T18 正反例共享上游 F03 隔离评分与四期依据。任何演练结果均不作为生产回执。"""

from contextlib import nullcontext
from copy import deepcopy
from datetime import datetime
from types import SimpleNamespace

import pytest
from app.services import fund_f04_release as check
from app.services import fund_stage6_release as stage
from app.services.direction_1d_protocol import digest
from app.services.fund_daily_commander import business_result
from app.services.fund_daily_quality import CROSS_MARKET_FIELDS
from app.services.fund_daily_quality_readback import _published_periods, _read_release, _release_id, quality_passed
from app.services.prediction_review_v2_publication import _public_period, public_view
from app.services.prediction_window_v2 import window as planning_window

from test_fund_f04_release import NOW, compare, observe
from test_fund_f04_release import sample as original
from test_fund_stage6_pipeline import case as case
from test_fund_stage6_pipeline import collect
from test_fund_stage6_pipeline import controlled as controlled
from test_fund_stage6_pipeline import linked as linked
from test_fund_stage6_pipeline import sample as sample


def test_full_three_part_handoff_is_bound_to_the_upstream_approved_sample(linked):
    source = collect(linked)["positive"]
    args = {k: source[k] for k in ("owner_hash", "batch_id", "cutoff")}
    code = linked.code
    result = stage.handoff(code, **args, inputs=source)
    summary = result["summary"]
    assert summary == stage.run(code, **args, inputs=source)
    assert summary["passed"] and not summary["evidence_eligible"] and summary["production_accepted"] == 0
    assert summary["binding"] == source["binding"] and summary["periods"] == summary["dated"] == 4
    assert summary["cross_market_checks"] == (24 if code == "017437" else 0)
    assert summary["views"] == 2 and quality_passed(result["state"], result["quality"])
    assert summary["release_hash"] == digest({k: result[k] for k in ("report", "forecast", "quality")})
    assert business_result(result["business"], result["state"], code)["advice_delivered"]
    assert result["state"]["window"] == planning_window(datetime.fromisoformat(source["cutoff"]))
    assert result["report"]["personalSnapshot"]["position"]["navDate"] == "2026-12-16"
    assert result["forecast"]["window"]["baseNavDate"] == "2026-12-17"
    assert result["forecast"]["window"]["targetNavDate"] == "2026-12-18"
    assert result["forecast"]["window"]["nextWindowOpenAt"] == "2026-12-18T00:00:00+08:00"
    assert result["report"]["ratingSnapshot"]["validUntil"] == source["rating"]["valid_until"]

    def qualified(report, forecast):
        assert report["predictionSnapshot"]["periods"] == forecast["review"]["periods"]
        report.update(adviceState="QUALIFIED", dailyReferenceAdvice=True, missingOptionalFactors=["未来净值暂未公布"])
        return report

    qualified_result = stage.handoff(code, **args, inputs=source, decide=qualified)
    assert qualified_result["summary"]["advice_delivered"] and not qualified_result["summary"]["advice_complete"]
    assert qualified_result["summary"]["daily_reference_advice"]
    assert qualified_result["business"]["advice"]["items"][0]["status"] == "QUALIFIED"

    for failure in ("public", "calendar", "deadline", "owner", "binding", "analysis", "period", "expired"):
        different = deepcopy(result)
        report, forecast = different["report"], different["forecast"]
        quality = different["quality"]
        if failure == "public":
            # Python 当前接口、Java 快照和展示都被一起调换，必须由当轮读回的发布内容捕获。
            for rows in (forecast["review"]["periods"], report["periodAssessments"],
                         report["predictionSnapshot"]["periods"]):
                rows[1]["primaryReason"] = "来自别的批次"
        elif failure in {"calendar", "deadline"}:
            field = "calendarVersion" if failure == "calendar" else "nextWindowOpenAt"
            forecast["window"][field] = report["predictionSnapshot"]["currentForecastWindow"][field] = "other"
        elif failure == "owner":
            different["state"]["owner_user_id"] = "other"
        elif failure == "binding":
            del quality["release"]["binding"]
        elif failure == "analysis":
            quality["release"]["analysis"]["basis_hash"] = digest("foreign")
        elif failure == "period":
            different["business"]["periods"][1]["status"] = "FAILED"
        else:
            report["ratingSnapshot"]["validUntil"] = source["cutoff"]
            different["business"]["ratings"]["readback"][0]["validUntil"] = source["cutoff"]
        with pytest.raises(ValueError):
            check._compare(different["state"], different["business"], report, forecast, quality,
                           checked_at=datetime.fromisoformat(different["state"]["checked_at"]))

    for key, value in (("owner_hash", digest("foreign")), ("batch_id", "other"),
                       ("formal_count", 0), ("fixture_only", False), ("periods", {})):
        wrong = deepcopy(source)
        wrong[key] = value
        wrong["packet_hash"] = digest({k: v for k, v in wrong.items() if k != "packet_hash"})
        with pytest.raises(ValueError):
            stage.handoff(code, **args, inputs=wrong)


@pytest.mark.parametrize("failure", ["empty", "nested", "wrong_fund", "extra", "unchecked", "string_flag"])
def test_records_must_name_a_single_unambiguous_release(failure):
    code = "002112"
    rows = original(code).business["periods"]
    if failure in {"empty", "nested", "wrong_fund"}:
        prefix = {"empty": "", "nested": "other:release", "wrong_fund": "release"}[failure]
        for row in rows:
            fund = "008888" if failure == "wrong_fund" else code
            row["record_ids"] = [f"{prefix}:{fund}:{row['horizon']}"]
    elif failure == "extra":
        rows[2]["record_ids"] *= 2
    elif failure == "unchecked":
        rows[1]["direction_available"] = False
    else:
        rows[1]["review_complete"] = "false"
    with pytest.raises(ValueError):
        _release_id(rows, code)


@pytest.mark.parametrize("failure", ["owner", "fund", "rating", "version", "adoption", "cutoff", "period_id",
                                     "period_owner", "status", "receipt", "conditions", "limitation", "report"])
def test_simultaneous_wrong_versions_cannot_validate_each_other(failure):
    s = original("002112")
    report = s.report
    if failure == "owner":
        report["personalSnapshot"]["ownerHash"] = digest("other")
    elif failure == "fund":
        report["adviceBrief"]["fundCode"] = "008888"
    elif failure == "rating":
        report["ratingSnapshot"]["fundCode"] = s.business["ratings"]["readback"][0]["fundCode"] = "008888"
    elif failure == "version":
        s.forecast["review"]["releaseId"] = report["predictionSnapshot"]["releaseId"] = "previous"
    elif failure == "adoption":
        s.forecast["review"]["adoptedAt"] = report["predictionSnapshot"]["adoptedAt"] = "2026-12-16T23:59:59+08:00"
    elif failure == "status":
        report["generationStatus"] = "FAILED"
    elif failure == "receipt":
        s.business["identity"]["owner_hash"] = digest("foreign")
    elif failure == "report":
        s.business["advice"]["items"][0]["report_id"] = report["reportId"] = "  "
    else:
        key, wrong = {
            "cutoff": ("analysisAt", "2026-12-17T07:21:00+08:00"),
            "period_id": ("releaseId", "prior"),
            "period_owner": ("fundCode", "017437"),
            "conditions": ("conditions", ["   "]),
            "limitation": ("limitations", [" "]),
        }[failure]
        for group in (s.forecast["review"]["periods"], report["predictionSnapshot"]["periods"],
                      report["periodAssessments"]):
            group[0][key] = wrong
    with pytest.raises(ValueError):
        compare(s)


@pytest.mark.parametrize("code", ["002112", "008888"])
@pytest.mark.parametrize("failure", ["holdings", "company", "event", "duplicate", "order", "restrictions", "report"])
def test_both_domestic_views_can_be_consistently_wrong(code, failure):
    s = original(code)
    if failure in {"holdings", "company", "event", "duplicate"}:
        evidence = (s.report["adviceBrief"], s.report["predictionSnapshot"]["adviceEvidence"],
                    s.forecast["adviceEvidence"])
        for item in evidence:
            if failure == "holdings":
                item["holdingAsOf"] = "2026-12-18"
            elif failure == "company":
                item["companies"][2]["publishedAt"] = "2026-12-17T00:30:01+08:00"
            elif failure == "event":
                item["recentEvents"] = [dict(publishedAt="2026-12-17T00:30:01+08:00", title="晚到公告",
                                             url="https://example.invalid/notice", impact="无法采信")]
            else:
                item["companies"][1]["stockCode"] = item["companies"][0]["stockCode"]
        with pytest.raises(ValueError):
            compare(s)
    else:
        for page in s.pages:
            if failure == "order":
                company = "\n".join(page["companies"])
                page["panel"] = company + "\n" + page["panel"].replace(company, "")
            elif failure == "restrictions":
                page["panel"] += "操作限制"
            else:
                page["report_id"] = "prior"
        with pytest.raises(ValueError):
            observe(s)


@pytest.mark.parametrize("period", check.PERIODS)
@pytest.mark.parametrize("field", sorted(CROSS_MARKET_FIELDS))
def test_each_period_requires_all_six_execution_records_even_if_hashes_recomputed(period, field):
    s = original("017437")
    execution = s.business["advice"]["f03_execution"]
    del execution["cross_market"][period][field]
    execution.pop("receipt_hash")
    execution["receipt_hash"] = digest(execution)
    s.quality["release"]["analysis"]["f03"]["execution_hash"] = execution["receipt_hash"]
    with pytest.raises(ValueError, match="CROSS_MARKET_READBACK"):
        compare(s)


@pytest.mark.parametrize("with_brief", [False, True])
def test_us_vue_renders_missing_before_constraints_with_and_without_brief(with_brief):
    s = original("017437")
    if with_brief:
        s.report["adviceBrief"] = dict(action="继续持有", reasons=["原依据有效"], reconsider="条件改变后再看")
        for page in s.pages:
            page["limits"] = page["panel"].split("暂时维持原判断")[-1]
            page["panel"] = "继续持有 原依据有效 条件改变后再看 操作限制与复查条件"
    assert observe(s)["views"] == 2
    key = "limits" if with_brief else "panel"
    for page in s.pages:
        missing = "本次缺少什么 受限资料仍待核实"
        page[key] = page[key].replace(missing, "") + missing
    with pytest.raises(ValueError):
        observe(s)


def test_repeated_reason_in_summary_still_requires_its_own_line():
    s = original("017437")
    row = s.report["periodAssessments"][0]
    row["summary"] = "当日判断，主要依据T1仍有效"
    for page in s.pages:
        page["periods"][0] = page["periods"][0].replace("当日判断T1", row["summary"])
    assert observe(s)["views"] == 2
    for page in s.pages:
        page["periods"][0] = page["periods"][0].replace(" 主要依据T1 ", " ")
    with pytest.raises(ValueError):
        observe(s)


def test_official_view_fields_are_reconstructed_from_each_archived_review():
    cases, published = [], []
    cutoff = datetime.fromisoformat("2026-12-17T07:00:00+08:00")
    for period in check.PERIODS:
        dates = dict(base_date="2026-12-17", start_date="2026-12-18", end_date="2026-12-18")
        row = dict(horizon=period, period=dates, decision="UP", source=dict(kind="ORIGINAL_RESULT"))
        record = dict(period=dates, decision="UP", information_cutoff=cutoff.isoformat(), evaluated_at=NOW.isoformat(),
                      primary_driver="当期主要判断", counter_tradeoff="反对因素", summary="当期判断，LOW",
                      reversal_conditions=["条件改变"], limitations=["样例限定"])
        cases.append(dict(case=row, analysis=record, workflow_identity=dict(ex_ante_eligible=True)))
        published.append(_public_period(row, record, record, record, NOW.isoformat()))
    view = public_view(dict(periods=published, marketAsOf="2026-12-17"), NOW, clock=NOW)
    _published_periods(view, cases, cutoff)
    for field, value in (("analysisAt", "2026-12-17T09:00:00+08:00"), ("decision", "DOWN"),
                         ("counterReason", "错版"), ("conditions", []), ("limitations", []),
                         ("startDate", "2026-12-19")):
        wrong = deepcopy(view)
        wrong["periods"][0][field] = value
        with pytest.raises(ValueError):
            _published_periods(wrong, cases, cutoff)


def test_python_readback_takes_published_view_and_frozen_data_from_one_row(monkeypatch):
    from app.db import session

    code = "017437"
    stored = dict(
        release_id="one", adopted_at=NOW,
        published_view=dict(fundCode=code, periods=[dict(horizonId="M6_V1", summary="LOW")]),
        archive=dict(publication_type="STRICT_V2_TRIAL",
                     cases=[dict(case=dict(fund_code=code)), dict(case=dict(fund_code="008888"))],
                     source_packets={code: {"canonical_json": '{"packet":{},"data":{"fund_code":"017437"}}'}}),
    )

    def select(query, parameters):
        assert "views -> CAST(:code AS text) AS published_view" in str(query)
        assert parameters == {"code": code}
        return SimpleNamespace(mappings=lambda: SimpleNamespace(first=lambda: stored))

    connection = SimpleNamespace(execute=select)
    monkeypatch.setattr(session, "get_engine", lambda: SimpleNamespace(connect=lambda: nullcontext(connection)))
    frozen, cases, adopted_at = _read_release(code, "one")
    assert len(cases) == 1 and adopted_at == NOW
    assert frozen["data"]["fund_code"] == frozen["published_view"]["fundCode"] == code
    assert frozen["published_view"]["periods"][0]["summary"] == "低把握"
    assert stored["published_view"]["periods"][0]["summary"] == "LOW"
    with pytest.raises(ValueError, match="SUPERSEDED"):
        _read_release(code, "two")
