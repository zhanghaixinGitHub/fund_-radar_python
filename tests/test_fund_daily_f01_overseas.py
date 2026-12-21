"""离线时间、报价和美国财报边界。只读项目日历，样本均为小型夹具。"""

import json
from datetime import datetime
from decimal import Decimal
from hashlib import sha256

import pytest
from app.commands import fund_daily_f01_overseas as diag
from app.services.direction_1d_protocol import ZONE, canonical, digest


@pytest.mark.parametrize("at,close", [
    ("2026-06-10T07:00", "2026-06-10T04:00"),  # 夏令时
    ("2026-12-17T07:00", "2026-12-17T05:00"),  # 冬令时
    ("2026-12-16T00:30", "2026-12-15T05:00"),  # 旧批次仍在美股盘中
    ("2026-11-27T07:00", "2026-11-26T05:00"),  # 感恩节
    ("2026-11-28T07:00", "2026-11-28T02:00"),  # 提前收盘
    ("2026-11-30T07:00", "2026-11-28T02:00"),  # 周末
])
def test_session_clock(at, close):
    instant = datetime.fromisoformat(at + "+08:00")
    assert diag.latest_us_close(instant).astimezone(ZONE) == datetime.fromisoformat(close + "+08:00")


@pytest.mark.parametrize("day,time,status", [
    ("2026-12-16", "2026-12-17T06:59:59+08:00", "TIME_ONLY_MATCH"),
    ("2026-12-16", "2026-12-17T07:00:01+08:00", "LATE"),
    ("2026-12-16", "2026-12-17T04:59:59+08:00", "BEFORE_CLOSE"),
    ("2026-12-16", None, "NO_EXACT_PUBLICATION"),
    ("2026-12-15", "2026-12-17T05:59:00+08:00", "NOT_LATEST_COMPLETED_SESSION"),
])
def test_partial_and_delayed_prices(day, time, status):
    cutoff = diag.scheduled_information_cutoff({"window_open_at": "2026-12-17T00:00:00+08:00"}, "017437")
    assert diag._session(cutoff, day, time) == status
    with pytest.raises(ValueError, match="ZONE_REQUIRED"):
        diag._session(cutoff, "2026-12-16", "2026-12-17")


@pytest.mark.parametrize("symbol", ["us.NDX", "usNVDA.OQ"])
def test_quotes_cannot_use_qqq_or_other_day(symbol):
    days = ["2026-12-14"]
    row = {"symbol": symbol, "trade_date": days[0], "currency": "USD", "close": 1.1, "timing": "SESSION_REVIEW"}
    assert diag._price_rows([row], symbol, days)["symbol"] == symbol
    with pytest.raises(ValueError, match="SECURITY_OR_UNIT"):
        diag._price_rows([{**row, "symbol": "usQQQ.OQ"}], symbol, days)
    with pytest.raises(ValueError, match="SESSION_SEQUENCE"):
        diag._price_rows([row, row], symbol, days)
    with pytest.raises(ValueError, match="NONPOSITIVE"):
        diag._price_rows([{**row, "close": float("nan")}], symbol, days)


def test_rate_direction_and_unit():
    assert diag._fx_value("USD/CNY", "6.6789", 1) == diag._fx_value("USD/CNY", "667.89", 100) == Decimal("6.6789")
    for pair, units in (("CNY/USD", 1), ("USD/CNY", True), ("USD/CNY", 0)):
        with pytest.raises(ValueError, match="FX_UNIT"):
            diag._fx_value(pair, 6.7, units)


def test_observation_has_no_original_or_exact_publication():
    at = "2026-12-16T10:52:00+08:00"
    cutoff = datetime.fromisoformat("2026-12-16T00:30:00+08:00")
    sample = {"status": "SAMPLE", "observed_at": at, "response_sha256": "a" * 64, "url": diag.FX}
    doc = {"raw_path": str(diag.DISCOVERY), "raw_sha256": diag.INPUTS[diag.DISCOVERY], "source_hash": "a" * 64,
           "body": "test", "body_hash": digest("test"), "available_at": at, "url": diag.FX}
    assert diag._observation(sample, doc, diag.FX, cutoff)["original"] == "DISCOVERY_ONLY"
    for change in ({"raw_sha256": "b" * 64}, {"source_hash": "b" * 64}, {"published_at": at}):
        with pytest.raises(ValueError, match="INPUT_CHANGED"):
            diag._observation(sample, {**doc, **change}, diag.FX, cutoff)


def test_sec_filing_identity_and_revision():
    fields = {"DocumentType": "10-Q", "DocumentPeriodEndDate": "October&#160;25, 2026",
              "EntityCentralIndexKey": "0001045810", "TradingSymbol": "NVDA", "AmendmentFlag": "FALSE",
              "DocumentFiscalPeriodFocus": "Q3", "DocumentFiscalYearFocus": "2027"}
    raw = "".join(f'<ix:nonNumeric name="dei:{k}">{v}</ix:nonNumeric>' for k, v in fields.items()).encode()
    assert diag._filing_fields(raw)["TradingSymbol"] == "NVDA"
    for changed in (raw * 2, raw.replace(b"FALSE", b"TRUE"), raw.replace(b"NVDA", b"TEST"),
                    raw.replace(b"25,", b"26,")):
        with pytest.raises(ValueError, match="FILING_IDENTITY"):
            diag._filing_fields(changed)


def test_hash_pinning_and_immutable_report(tmp_path, monkeypatch):
    p = tmp_path / "sample.json"
    p.write_text(canonical({"hash": digest({}), "payload": {}}), encoding="utf-8")
    h = sha256(p.read_bytes()).hexdigest()
    assert diag._load(p, h) == {}
    p.write_bytes(b"{}")
    with pytest.raises(ValueError, match="INPUT_CHANGED"):
        diag._load(p, h)
    monkeypatch.setattr(diag, "BASE", tmp_path)
    monkeypatch.setattr(diag, "storage_check", lambda since: None)
    monkeypatch.setattr(diag, "review", lambda: {"production_accepted": 0})
    diag.main()
    diag.main()
    report = tmp_path / "f01-overseas.json"
    assert json.loads(report.read_bytes())["production_accepted"] == 0
    report.write_bytes(b"old")
    with pytest.raises(ValueError, match="REPORT_CHANGED"):
        diag.main()
    assert report.read_bytes() == b"old"
