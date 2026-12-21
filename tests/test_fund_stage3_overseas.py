"""阶段三境外资格核查。离线样本，不连生产库或真实市场。"""

from copy import deepcopy
from hashlib import sha256

import httpx
import pytest
from app.commands import fund_stage3_overseas as review
from app.services import fund_stage3_overseas_treasury as usd


def feed():
    xml = (
        '<feed xmlns="http://www.w3.org/2005/Atom">'
        f"<title>DailyTreasuryRealYieldCurveRateData</title><id>{usd.FEED_ID}</id>"
    )
    for number, (day, amount) in enumerate(((usd.NORMAL, "2.73"), (usd.EARLY, "2.79"))):
        xml += (
            f"<entry><id>{usd.FEED_ID}&amp;id={number}</id><updated>{day}T20:00:00Z</updated>"
            f"<NEW_DATE>{day}T00:00:00</NEW_DATE><TC_10YEAR>{amount}</TC_10YEAR></entry>"
        )
    return (xml + "</feed>").encode()


def prime(monkeypatch, raw, original=True):
    checksum = sha256(raw).hexdigest()
    receipt = dict(sha256=checksum, received_at="2026-12-17T16:03:32+08:00", request_hash="a" * 64, byte_count=len(raw))
    if original:
        monkeypatch.setattr(usd, "OBSERVED", checksum)
    monkeypatch.setattr(usd, "lookup_original", lambda *args: (raw, receipt))
    monkeypatch.setattr(usd, "read_original_receipt", lambda *args: (raw, receipt.copy()))
    monkeypatch.setattr(usd, "_download", lambda: pytest.fail("同版不得重新下载"))
    return receipt


@pytest.mark.parametrize(
    ("old", "new"),
    [
        (b"daily_treasury_real_yield_curve", b"daily_treasury_yield_curve"),
        (b"daily_treasury_real_yield_curve", b"daily_treasury_real_yield_curve_OTHER"),
        (b"2026-11-25", b"2026-12-25"),
        (b"2026-11-25", b"2026-11-27"),
        (b"TC_10YEAR", b"TC_5YEAR"),
        (b"2.73", b"nan"),
        (b"id=1", b"id=0"),
        (b"<entry>", b'<link rel="next"/><entry>'),
        (b"<feed", b"<!DOCTYPE x><feed"),
        (b"T20:00:00Z", b"T20:00:00"),
        (b"</feed>", b""),
    ],
)
def test_reject_changed_source_or_page(old, new):
    with pytest.raises(ValueError):
        usd.validate_xml(feed().replace(old, new))


def test_same_source_holiday_normal_and_early_are_diagnostics_only(monkeypatch):
    prime(monkeypatch, feed())
    item = usd.review_treasury(probe=True)
    assert item["status"] == "SAMPLE_VERIFIED" and item["market_requests"] == 0
    assert item["examples"][usd.HOLIDAY] is None
    assert item["examples"][usd.EARLY]["value"] == "2.79"
    assert item["control"]["matches"] and not item["control"]["independent_price_source"]
    assert item["publication_at"] is None and not item["production_accepted"] and not item["before_cutoff_proven"]


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (feed().replace(b"2.73", b"2.71"), "VALUE_CONFLICT"),
        (feed().replace(b"2026-11-25", b"2026-11-26"), "DATE_COVERAGE_MISMATCH"),
        (feed(), "REVISION_REVIEW_REQUIRED"),
    ],
)
def test_revision_or_control_conflict_not_approved(monkeypatch, raw, expected):
    prime(monkeypatch, raw, original=False)
    result = usd.review_treasury()
    assert result["status"] == expected and not result["production_accepted"]


def test_changed_receipt_stops_reuse(monkeypatch):
    receipt = prime(monkeypatch, feed())
    monkeypatch.setattr(usd, "read_original_receipt", lambda *args: (feed(), dict(receipt, received_at="other")))
    assert usd.review_treasury()["reason"] == "TREASURY_READBACK_CHANGED"


@pytest.mark.parametrize(("code", "expected"), [(403, "ACCESS_DENIED"), (429, "RATE_LIMITED"), (503, "HTTP_FAILURE")])
def test_default_no_network_and_refusal_classified(monkeypatch, code, expected):
    monkeypatch.setattr(usd, "lookup_original", lambda *args: None)
    monkeypatch.setattr(usd, "fetch_original", lambda url, kind, size, download, **kwargs: download())

    def refused():
        httpx.Response(code, request=httpx.Request("GET", usd.URL)).raise_for_status()

    monkeypatch.setattr(usd, "_download", refused)
    assert usd.review_treasury()["status"] == "SAMPLE_NOT_REQUESTED"
    assert usd.review_treasury(probe=True)["status"] == expected


def test_quarter_end_prior_market_days_are_not_contract_valuation_maps():
    rows = review.quarters(["2023-12-31", "2024-03-31", "2024-06-30"])["rows"]
    assert [item["previous_us_plan"] for item in rows] == ["2023-12-29", "2024-03-28", "2024-06-28"]
    assert [item["previous_cn_plan"] for item in rows] == ["2023-12-29", "2024-03-29", "2024-06-28"]
    assert all(
        not item["automatic_fill"] and not item["valuation_mapping"] and not item["fixing_date"] for item in rows
    )
    with pytest.raises(ValueError, match="QUARTER_SCOPE"):
        review.quarters(["2026-12-17"])


def snapshot():
    fields = ["CLOSE:NDX.US", *["CLOSE:" + letter + ".US" for letter in "ABCDEFGHIJ"], "FX", "VALUATION_CALENDAR"]
    by_day = {
        "2026-12-02": ["US_VALUATION_RULE"],
        "2026-09-30": ["US_DISCLOSED_REPORT"],
        "2026-12-15": fields,
        "2026-12-16": [*fields, "US_EXCHANGE", "CLOSE:QQQ.US", "US_REAL_YIELD"],
    }
    return dict(
        by_grant={"NO_MATCH": by_day},
        tasks=31,
        disclosed=10,
        api_screen={("CLOSE:NDX.US" if k == "CLOSE" else k): False for k in review.TERMS},
    )


def test_key_mapping_conserves_31_tasks_and_qqq_role():
    before = snapshot()
    current = deepcopy(before)
    current["by_grant"]["NO_MATCH"]["2026-12-16"].remove("US_REAL_YIELD")
    current["by_grant"]["GRANT_ONLY"] = {"2026-12-16": ["US_REAL_YIELD"]}
    report = review.permissions(current, before)
    assert report["grants"] == {"NO_MATCH": 30, "GRANT_ONLY": 1}
    assert all(not task["accepted"] for task in report["tasks"])
    assert [task["field"] for task in report["tasks"] if task["usage"] == "CONTROL_ONLY"] == ["CLOSE:QQQ.US"]
    assert len(report["sources"]) == 8


@pytest.mark.parametrize(
    ("replacement", "error"), [("US_EXCHANGE", "DUPLICATE_TASK"), ("CLOSE:XYZ.US", "OVERSEAS_KEYS_CHANGED")]
)
def test_no_duplicate_or_substituted_field(replacement, error):
    current = snapshot()
    current["by_grant"]["NO_MATCH"]["2026-12-16"][-1] = replacement
    with pytest.raises(ValueError, match=error):
        review.permissions(current, snapshot())
