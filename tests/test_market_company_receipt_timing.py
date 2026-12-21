"""隔离请求时钟和原件，不访问网络或真实数据库。"""

from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest
from app.services import market_company_materials as market

START = datetime.fromisoformat("2026-12-16T00:29:59+08:00")
END = START + timedelta(seconds=3)
PARAMS = {"trade_date": "20261215"}
SECURITY = "000001.SZ"
DATA = {"code": 0, "data": {"fields": market._FIELDS["daily"], "items": [[SECURITY, "20261215", 11, 10, 10, 1]]}}


@pytest.fixture
def sample(monkeypatch, tmp_path):
    t = SimpleNamespace(at=START, end=END, calls=0, stored={})

    class Response:
        def raise_for_status(self):
            pass

        @property
        def content(self):
            t.at = t.end
            return b"sample"

        def json(self):
            return DATA

    class Client:
        def post(self, *args, **kwargs):
            t.calls += 1
            return Response()

    monkeypatch.setattr(market, "now", lambda: t.at)
    monkeypatch.setattr(market.time, "sleep", lambda seconds: None)
    monkeypatch.setattr(market, "get_settings", lambda: SimpleNamespace(
        tushare_token=SimpleNamespace(get_secret_value=lambda: "sample"), tushare_api_url="https://test.invalid"))
    monkeypatch.setattr(market, "location_exists", lambda path: path in t.stored)
    monkeypatch.setattr(market, "read", t.stored.__getitem__)
    monkeypatch.setattr(market, "source_bytes", t.stored.__getitem__)
    monkeypatch.setattr(market._sources, "write_source", t.stored.__setitem__)
    monkeypatch.setattr(market, "versioned_save", t.stored.__setitem__)

    def make():
        collector = market.MarketCompanyCollector(tmp_path)
        collector.source = {"authorized_api_names": ["daily"], "authorization_verified_at": START, "retention_days": 1}
        collector.client = Client()
        return collector

    t.make = make
    return t


def test_response_crossing_cutoff_keeps_actual_receipt_on_reuse(sample):
    _, first = sample.make().query("daily", PARAMS)
    assert first["request_started_at"] == START.isoformat() and first["received_at"] == END.isoformat()
    sample.at += timedelta(minutes=2)
    _, second = sample.make().query("daily", PARAMS)
    assert sample.calls == 1 and second == first
    assert "cache_verified_at" not in first and "published_at" not in second


def test_legacy_cache_never_backfills_receipt(sample):
    _, first = sample.make().query("daily", PARAMS)
    first.pop("request_started_at")
    first["received_at"] = START.isoformat()
    before = first.copy()
    sample.at += timedelta(minutes=1)
    company = sample.make().company(SECURITY, quote_date=START.date() - timedelta(days=1))
    source = company["sources"][0]
    assert sample.calls == 1 and first == before
    assert source["received_at"] is None and source["legacy_pre_request_at"] == START.isoformat()
    assert source["cache_verified_at"] == sample.at.isoformat()
    assert company["attempts"][0]["receipt"]["received_at"] is None


def test_reversed_clock_never_writes_success(sample):
    sample.end = START - timedelta(seconds=1)
    with pytest.raises(ValueError, match="CLOCK_REVERSED"):
        sample.make().query("daily", PARAMS)
    assert not sample.stored
