"""仅运行内存样例，区分公开日期、交易日、实际收到时间与跨市场收盘。"""

import json
from datetime import datetime
from types import SimpleNamespace

import httpx
import pytest
from app.services import fund_daily_evidence as proof
from app.services import fund_daily_quality as quality
from app.services import fund_daily_supplements as supplements

CUTOFF = datetime.fromisoformat("2026-12-17T00:30:00+08:00")
US_CUTOFF = datetime.fromisoformat("2026-12-17T07:00:00+08:00")
ROW = {"ts_code": "000988.SZ", "trade_date": "20261216", "close": 10.5}
RAW = {"code": 0, "data": {"fields": list(ROW), "items": [list(ROW.values())]}}
EARLY = "2026-12-16T16:15:00+08:00"
LATE = "2026-12-17T00:30:01+08:00"


def verify(doc, *, raw=RAW, body=ROW):
    quote = {"kind": "MARKET_DATA", "published_date": "2026-12-16", "body": json.dumps(body)} | doc
    return proof._price_matches(quote, json.dumps(raw).encode(), CUTOFF, "api.tushare.pro", "002112")


@pytest.mark.parametrize(("times", "result"), [
    ({}, False), ({"available_at": LATE}, False), ({"published_at": LATE}, False),
    ({"available_at": EARLY}, True), ({"available_at": CUTOFF.isoformat()}, True),
    ({"published_at": EARLY, "available_at": LATE}, True),
    ({"published_at": "2026-12-16T14:59:59+08:00"}, False),
    ({"published_at": "2026-12-16T16:20:00+08:00", "available_at": EARLY}, False),
    ({"published_at": "2026-12-16T16:15:00"}, False),
])
def test_date_is_not_an_observation(times, result):
    assert verify(times) is result


def test_truncation_duplicates_and_invalid_prices():
    early = {"available_at": EARLY}
    assert not verify(early, raw=RAW | {"data": RAW["data"] | {"has_more": True}})
    assert not verify(early, body=[ROW, ROW])
    for value in ["NaN", -1, True, 0]:
        row = ROW | {"close": value}
        assert not verify(early, raw={"code": 0, "data": {"fields": list(row), "items": [list(row.values())]}},
                          body=row)


def test_worker_close_needs_its_own_time(tmp_path):
    row = {"field": "CLOSE:000988.SZ",
           "public_sources": [{"url": "https://api.tushare.pro", "published_date": "2026-12-16"}]}
    with pytest.raises(ValueError, match="QUOTE_NOT_VISIBLE"):
        proof.validate_supplement_sources(row, "002112", CUTOFF, tmp_path / "a", json.dumps(RAW).encode())


@pytest.mark.parametrize("changes", [
    {"closed_at": "2026-12-16T15:59:00-05:00"}, {"closed_at": "2026-12-16T16:00:00"},
    {"session": "EXTENDED_HOURS"},
])
def test_us_doc_does_not_override_market_calendar(changes):
    row = {"trade_date": "2026-12-16", "currency": "USD", "symbol": "us.NDX", "close": 200} | changes
    doc = {"body": json.dumps(row), "kind": "MARKET_DATA", "published_at": "2026-12-17T06:40:00+08:00"}
    with pytest.raises(ValueError):
        quality._us_price(doc, US_CUTOFF)
    assert not proof._price_matches(doc, doc["body"].encode(), US_CUTOFF, "example.org", "017437")


@pytest.mark.parametrize("stamps", [
    {}, {"available_at": "2026-12-17T07:00:01+08:00"}, {"published_date": "2026-12-15"},
    {"published_at": "2026-12-15T09:20:00+08:00"}, {"available_at": "2026-12-16T08:50:00+08:00",
                                                    "published_at": "2026-12-16T09:10:00+08:00"},
])
def test_fx_missing_or_inconsistent_evidence(stamps):
    doc = {"body": json.dumps({"date": "2026-12-16", "USD_CNY": 7.1}), "url": "https://www.chinamoney.com.cn"}
    with pytest.raises(ValueError):
        quality._fx(doc | stamps, US_CUTOFF)


def test_request_json_uses_completion_time_and_reuses_receipt(monkeypatch):
    stamps = iter([datetime.fromisoformat(EARLY), datetime.fromisoformat(LATE)])
    client = httpx.Client(transport=httpx.MockTransport(lambda req: httpx.Response(200, json={"success": True})))
    monkeypatch.setattr(supplements.httpx, "Client", lambda **kw: client)
    monkeypatch.setattr(supplements, "now", lambda: next(stamps))
    monkeypatch.setattr(supplements, "blob", lambda *_: ("a" * 64, "fixture.json"))
    runner = SimpleNamespace(requests={})
    fetch = supplements.DailySupplements.request_json
    sample, receipt = fetch(runner, "https://example.org", {})
    assert fetch(runner, "https://example.org", {}) == (sample, receipt)
    assert receipt["at"] == LATE and receipt["request_started_at"] == EARLY
