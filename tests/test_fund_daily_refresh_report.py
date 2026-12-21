"""执行报告按同一批回执区分净值、空分红及同步故障，不改原业务验收。"""

from copy import deepcopy

import pytest
from app.services import fund_daily_execution as execution
from app.services.direction_1d_protocol import digest
from app.services.fund_daily_execution_view import markdown

CODE = "008888"
AT = "2026-12-19T00:30:00+08:00"


def _fixture(**changes):
    item = dict(fund_code=CODE, status="FAILED", message="DIVIDEND_EMPTY_UNRESOLVED",
                latest_nav_date="2026-12-18", nav_dates=["2026-12-17", "2026-12-18"], nav_attempts=[],
                nav_missing=[], nav_conflicts=[], dividends_verified_at=None, dividend=dict(status="EMPTY_UNRESOLVED"),
                receipts=[dict(http=200, api="fund_div", params=dict(ts_code="008888.OF"))])
    item.update(changes)
    market = dict(status="PARTIAL_SUCCESS", items=[item], information_cutoff=AT, scope=[CODE])
    maintenance = dict(market=digest(market), approved=False)
    market["maintenance"] = dict(maintenance, receipt=digest(maintenance))
    summary = dict(status="FAILED", latest_nav_date="2026-12-18", dividend_check="PENDING",
                   dividends_verified_at=None, maintenance=dict(receipt=digest(maintenance)))
    return summary, market


@pytest.mark.parametrize("downloaded", [True, False])
def test_same_batch_empty_distribution_is_still_unverified(tmp_path, downloaded):
    summary, market = _fixture(nav_attempts=[{"status": "AVAILABLE"}] if downloaded else [])
    quality = dict(fund_code=CODE, information_cutoff=AT, refresh=summary, passed=False,
                   issues=["DAILY_RELEASE_PERIOD_NOT_VERIFIED"])
    original = deepcopy((market, quality))
    report = dict(fund_code=CODE, day=AT[:10], planned_at=AT, armed_at=AT, checked_at=AT, warnings=[],
                  elapsed_seconds=0, independent_rerun=False, stop_status="PAUSED_TIME_LIMIT",
                  dispatch_audit=dict(current={}, config_now={}, checked_at=AT))
    snapshot = dict(identity={"job_id": "same"}, funds=[{"fund_code": CODE}],
                    live_verified=False, daily_quality=quality)
    execution._read_result(report, tmp_path, snapshot["identity"], snapshot, {}, market=market)
    body = markdown(report)
    assert (market, quality) == original
    assert report["refresh"]["status"] == "FAILED" and report["refresh"]["batch_status"] == "PARTIAL_SUCCESS"
    assert report["refresh"]["dividend_check"] == "PENDING" and report["refresh"]["dividends_verified_at"] is None
    assert "同步回执　部分完成" in body and "空表" in body and "无法据此认定没有分红" in body
    assert ("已读回 2 个净值日" if downloaded else "沿用库内 2 个净值日") in body
    assert "最新净值日期 2026-12-18" in body and "专项验收未通过" in body
    assert "DAILY_RELEASE_PERIOD_NOT_VERIFIED" in body and report["stop_status"] == "PAUSED_TIME_LIMIT"


@pytest.mark.parametrize("patch", [
    {"nav_dates": []}, {"nav_missing": ["2026-12-16"]}, {"nav_conflicts": ["2026-12-18"]},
    {"message": "NAV_GAP_UNKNOWN,DIVIDEND_EMPTY_UNRESOLVED"}, {"dividend": {"status": "TRANSPORT_FAILED"}},
    {"dividends_verified_at": AT}, {"receipts": []}, {"fund_code": "002112"},
    {"receipts": [{"http": 200, "api": "fund_div", "params": {"ts_code": "002112.OF"}}]},
    {"receipts": [{"http": 403, "api": "fund_div", "params": {"ts_code": "008888.OF"}}]},
])
def test_incomplete_conflicting_or_denied_receipt_cannot_be_relabelled(patch):
    summary, market = _fixture(**patch)
    assert execution._refresh_summary(summary, market, CODE, AT) is summary


def test_no_legacy_cross_batch_or_changed_receipt():
    summary, market = _fixture()
    assert execution._refresh_summary(summary, None, CODE, AT) is summary
    assert execution._refresh_summary(summary, market, "002112", AT) is summary
    assert execution._refresh_summary(summary, market, CODE, "2026-12-18T00:30:00+08:00") is summary
    assert execution._refresh_summary(None, market, CODE, AT) is None
    market["items"][0]["nav_dates"].insert(0, "2026-12-16")
    assert execution._refresh_summary(summary, market, CODE, AT) is summary
