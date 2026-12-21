"""T09 仅用合成的历史请求与带时区的回执，不访问账户、网络或实际原件。"""

from datetime import timedelta
from hashlib import sha256

import pytest
from app.commands import fund_stage3_history as h
from app.integrations.fund_pilot_markets import FX, PRICE, REAL
from app.services.direction_1d_protocol import canonical, digest

AT = h.CUTOFF
LATE = AT + timedelta(hours=10)
RAW = b"sample"
HASH = sha256(RAW).hexdigest()
REQUEST = "a" * 64
PERIOD = "2026-12-14"


@pytest.mark.parametrize("change,expected", [
    ({}, "EARLY_RECEIPT_CANDIDATE"), ({"received_at": LATE.isoformat()}, "RECEIVED_LATE"),
    ({"request_hash": "b" * 64}, "OTHER_VERSION_KEY"), ({"received_at": None}, "NO_RECEIPT_TIME"),
])
def test_same_raw_still_needs_original_request_and_time(monkeypatch, change, expected):
    receipt = {"request_hash": REQUEST, "sha256": HASH, "byte_count": len(RAW), "received_at": AT.isoformat()}
    monkeypatch.setattr(h, "lookup_original", lambda *args: (RAW, {**receipt, **change}))
    assert h._shared(FX, "json", HASH, REQUEST)["result"] == expected


def test_no_automatic_fallback_or_content_equivalence(monkeypatch):
    monkeypatch.setattr(h, "lookup_original", lambda *args: None)
    assert h._shared(FX, "json", HASH, REQUEST)["result"] == "NO_SHARED_RECEIPT"

    def ambiguous(*args):
        raise ValueError("ORIGINAL_DOWNLOAD_VERSION_REQUIRED")

    monkeypatch.setattr(h, "lookup_original", ambiguous)
    assert h._shared(FX, "json", HASH, REQUEST)["result"] == "AMBIGUOUS_VERSION"
    receipt = {"request_hash": REQUEST, "sha256": HASH, "byte_count": len(RAW), "received_at": AT.isoformat()}
    monkeypatch.setattr(h, "lookup_original", lambda *args: (RAW, receipt))
    assert h._shared(FX, "json", "0" * 64, REQUEST)["result"] == "OTHER_RESPONSE"


@pytest.mark.parametrize("issue,expected", [
    (dict(byte_count=0), "BAD_ORIGINAL"), (dict(sha256="b" * 64), "BAD_ORIGINAL"),
    (dict(received_at="2026-12-15T10:00:00"), "TIMEZONE"),
    (dict(request_started_at=LATE.isoformat()), "RECEIPT_REVERSED"),
])
def test_changed_or_ambiguous_receipt_rejected(monkeypatch, issue, expected):
    receipt = {"request_hash": REQUEST, "sha256": HASH, "byte_count": len(RAW), "received_at": AT.isoformat()}
    monkeypatch.setattr(h, "lookup_original", lambda *a: (RAW, {**receipt, **issue}))
    with pytest.raises(ValueError, match=expected):
        h._shared(FX, "json", HASH, REQUEST)


def test_prior_cache_cannot_be_used_as_raw(tmp_path, monkeypatch):
    monkeypatch.setattr(h.overseas, "BATCH", tmp_path / "batch")
    row = {"trade_date": PERIOD, "usd_cny": 1}
    sample = dict(status="SAMPLE", url=FX, rows=[{**row, "timing": "SESSION_REVIEW"}], response_sha256=HASH)
    assert h._cache(sample, 1)["result"] == "NO_CACHE"
    instant = AT - timedelta(days=1)
    folder = tmp_path / "daily-directory-samples" / instant.date().isoformat()
    folder.mkdir(parents=True)
    name = digest([FX, [instant.isoformat(), ""], "pilot-v3"])[:32] + ".json"

    def put(**changes):
        body = {**sample, "rows": [row], "observed_at": instant.isoformat(), **changes}
        (folder / name).write_text(canonical({"hash": digest(body), "payload": body}), encoding="utf-8")

    put()
    checked = h._cache(sample, 1)
    assert checked["result"] == "SAME_PARSED_ROWS" and checked["observed_by_cutoff"]
    put(response_sha256="b" * 64)
    assert h._cache(sample, 1)["result"] == "DIFFERENT_RESPONSE"
    for change in (dict(rows=[row, row]), dict(rows=[]), dict(url="https://example.org/")):
        put(**change)
        with pytest.raises(ValueError, match="CACHE_"):
            h._cache(sample, 1)


def test_monitored_dates_same_request_are_grouped():
    source = {"url": PRICE + "us.NDX,day,2026-10-30,2026-12-14,26,"}
    first = h._request_id(source, "US_CLOSE", "close:NDX:2026-12-14", PERIOD)
    second = h._request_id(source, "US_CLOSE", "close:NDX:2026-12-07", "2026-12-07")
    assert first == second
    with pytest.raises(ValueError):
        h._request_id(source, "US_CLOSE", "close:QQQ:2026-12-14", PERIOD)
    with pytest.raises(ValueError, match="SYMBOL_DATE"):
        h._request_id(source, "US_CLOSE", "close:NDX:2026-12-07", PERIOD)
    with pytest.raises(ValueError):
        h._request_id({"url": REAL + "202611"}, "TIPS_10Y", "real-yield-dec14", PERIOD)


def test_no_date_or_share_replacement():
    with pytest.raises(ValueError, match="INVENTORY"):
        h.verify(dict(historical_cutoff="2026-12-16T07:00:00+08:00", rows=[], requests={}))
    with pytest.raises(ValueError, match="SCOPE"):
        h._bindings({"documents": []}, [], {"directory_only": [{"ref": "x"}] * 19}, {})
