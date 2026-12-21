"""披露口径与交易所实际状态。交易所样本只用于隔离验证，不能作真实行情依据。"""

from datetime import datetime

import pytest
from app.services import fund_daily_evidence as evidence
from app.services.direction_1d_protocol import canonical
from app.services.fund_f03_us import _report
from app.services.fund_f03_us_market import Review, sessions
from app.services.fund_ready_overseas import map_valuations, overseas_slots
from app.services.fund_ready_overseas_sources import _exchange
from app.services.fund_ready_overseas_sources import _report as parse_report

from test_fund_ready_overseas import CUTOFF, DAY, SCOPE, _task
from test_fund_ready_overseas import controlled as controlled
from test_fund_ready_overseas import sample as sample


def _status():
    return dict(market="US_CASH", timezone="America/New_York", basis="ACTUAL_SESSION_STATUS", complete=True,
                from_date="2026-12-14", through_date=DAY, as_of="2026-12-16T16:02:00-05:00", sessions=[
                    dict(trade_date="2026-12-14", status="REGULAR_CLOSE", closed_at="2026-12-14T16:00:00-05:00"),
                    dict(trade_date="2026-12-15", status="CLOSED"),
                    dict(trade_date=DAY, status="EARLY_CLOSE", closed_at="2026-12-16T13:00:00-05:00")])


def test_exchange_receipt_and_emergency_sessions(controlled):
    x = controlled
    x.add("US_EXCHANGE", canonical(_status()).encode())
    row = x.review.consume(_task("US_EXCHANGE"), scope=SCOPE)
    assert row["status"] == "REUSED_VERIFIED", row
    assert overseas_slots([row])[0][1] == ("exchange",)
    exchange = dict(row["observations"], source_ref=row["evidence_sha256"],
                    published_at=row["public_sources"][0]["published_at"])
    facts = map_valuations({"fund_code": "017437", "exchange": exchange})
    pair = sessions(Review(datetime.fromisoformat(CUTOFF)), facts)
    assert pair[0].day == 14 and pair[1].day == 16 and pair[1].hour == 13


@pytest.mark.parametrize("change", ["schedule", "gap", "wrong", "early", "time"])
def test_schedule_missing_day_or_wrong_zone_cannot_prove_actual_sessions(change):
    doc = _status()
    if change == "schedule":
        doc["basis"] = "SCHEDULE"
    if change == "gap":
        del doc["sessions"][1]
    if change == "wrong":
        doc["timezone"] = "Asia/Shanghai"
    if change == "early":
        doc["sessions"][-1]["closed_at"] = "2026-12-16T17:00:00-05:00"
    if change == "time":
        doc["as_of"] = "2026-12-16T12:30:00-05:00"
    with pytest.raises(ValueError):
        _exchange(canonical(doc).encode())


def test_offline_verified_holdings_preserve_unknown_industry():
    from app.services.fund_f04_history import _load

    try:
        data, _, _, _, _ = _load("017437")
    except FileNotFoundError:
        pytest.skip("该环境未挂载原轮报告")
    doc, = [s for s in data["documents"] if s["id"] == "report:017437"]
    raw = evidence._raw_bytes(*evidence._original_path(doc))
    report, = parse_report(raw).values()
    assert all(r["sector"] is None for r in report["companies"])
    report.update(source_ref=doc["raw_sha256"], published_at="2026-10-27T17:00:00+08:00")
    review = Review(datetime.fromisoformat(CUTOFF))
    weights, metrics = _report(review, {"report": report})
    assert len(weights) == 10 and str(weights["META.US"]) == "9.06"
    assert metrics["technology_pct"] is None and "US_SECTOR_UNVERIFIED" in review.gaps
    with pytest.raises(ValueError):
        parse_report(raw.replace(b"017437", b"017439"))
