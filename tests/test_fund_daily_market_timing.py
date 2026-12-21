"""仅用隔离小样本验证旧行情时间追溯。"""

import pytest
from app.commands import fund_daily_market_timing as timing
from app.services.direction_1d_protocol import canonical, digest

EARLY = "2026-12-15T16:20:00+00:00"
LATE = "2026-12-16T00:31:00+08:00"


def test_legacy_stock_stamp_is_never_receipt_or_publication():
    assert timing._timing({"api": "daily", "received_at": EARLY}) == {
        "pre_request_recorded_at": EARLY, "received_at": None}
    assert timing._timing({"api": "index_daily", "received_at": EARLY}) == {"received_at": EARLY}
    assert timing._stamp(EARLY) < timing.CUTOFF < timing._stamp(LATE)


def test_response_must_follow_request_with_timezone():
    assert timing._timing({"api": "daily", "request_started_at": EARLY, "received_at": LATE}) == {"received_at": LATE}
    with pytest.raises(ValueError, match="REVERSED"):
        timing._timing({"api": "daily", "request_started_at": LATE, "received_at": EARLY})
    with pytest.raises(ValueError, match="ZONE_REQUIRED"):
        timing._stamp("2026-12-15")


@pytest.mark.parametrize("change", ["sha256", "file", "params", "received_at", "fields", "version"])
def test_current_receipt_must_match_archived_version_and_request(tmp_path, monkeypatch, change):
    monkeypatch.setattr(timing, "ROOT", tmp_path)
    checksum = "a" * 64
    request = {"api": "fund_daily", "params": {"ts_code": "159995.SZ", "trade_date": "20261215"},
               "fields": timing.FIELDS}
    receipt = {**request, "received_at": LATE, "file": f"raw/{checksum}.json", "sha256": checksum}

    def store(current, archived):
        for folder, key, item in (("quote-receipts", digest(request), current),
                                  ("quote-receipt-versions", digest(current), archived)):
            path = tmp_path / folder / (key + ".json")
            path.parent.mkdir(exist_ok=True)
            path.write_text(canonical({"payload": item, "hash": digest(item)}), encoding="utf-8")

    store(receipt, receipt)
    assert timing._receipt(request, checksum, LATE) == (digest(receipt), {"received_at": LATE})
    altered = {**receipt, change: "other"}
    store(receipt if change == "version" else altered, altered)
    with pytest.raises(ValueError, match="RECEIPT_CHANGED"):
        timing._receipt(request, checksum, LATE)


def test_no_sequential_or_unrelated_index_scan():
    plan = {"Node Type": "Limit", "Plans": [{"Node Type": "Index Scan", "Index Cond": "source_hash = ?"}]}
    assert timing._indexed(plan)
    assert not timing._indexed({"Node Type": "Seq Scan"})
    assert not timing._indexed({"Node Type": "Index Scan", "Index Cond": "location = ?"})
