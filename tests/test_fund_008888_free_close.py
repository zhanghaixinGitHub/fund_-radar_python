"""008888 晚更新与混合重试。隔离目录、时钟和网络，沿用真实取件、读回及查变。"""

from datetime import date, timedelta

import httpx
import pytest
from app.services import fund_008888_free_close as free
from app.services import fund_close_recovery as close
from app.services.direction_1d_protocol import digest

from test_fund_008888_free_evidence import CHECK, CUTOFF, DAY, OWNER, _samples, _sign
from test_fund_008888_free_evidence import site as site
from test_fund_008888_public_quotes import CNI, ETF, HS, ZZ, _cn, _cs, _raw, _sz

OPEN = close.bounds(date.fromisoformat(DAY))[0]
LATE = CUTOFF - timedelta(minutes=45)


@pytest.mark.parametrize("symbol", [HS, ZZ, CNI, ETF])
@pytest.mark.parametrize("single", [True, False])
def test_only_prior_prices_defer_without_signing(site, symbol, single):
    doc = {HS: _cs(HS), ZZ: _cs(ZZ), CNI: _cn(), ETF: _sz()}[symbol]
    if single:
        if symbol == ETF:
            doc[0]["data"].pop()
        elif symbol == CNI:
            doc["data"]["data"].pop(0)
        else:
            doc["data"].pop(0)
    with pytest.raises(free.public.AwaitingClose):
        free.public.parse(free.request(symbol, DAY), _raw(doc))
    site.docs[symbol] = doc
    site.at = OPEN
    first = free.prefetch(DAY)
    assert first["retry_at"] == LATE.isoformat() and first["rows"][symbol]["status"] == "MISSING"
    assert first["rows"][symbol]["reason"] == "NOT_PUBLISHED"
    site.at = LATE - timedelta(seconds=1)
    assert free.prefetch(DAY) == first and len(site.calls) == 4
    site.at = LATE
    assert free.prefetch(DAY)["retry_at"] is None
    # 第二次仍旧，之后即使网站补齐也不允许第三次请求。
    site.docs = _samples()
    site.at = CUTOFF - timedelta(seconds=1)
    assert free.prefetch(DAY)["rows"][symbol]["status"] == "MISSING"
    assert len(site.calls) == 5 and site.calls[-1] == (symbol, LATE)
    site.at = CUTOFF
    with pytest.raises(ValueError, match="LATE"):
        free.prefetch(DAY)


def test_mixed_download_recovery_reopens_original_and_certifies_current_checks(site, tmp_path, monkeypatch):
    site.at = OPEN
    site.docs.update({HS: _cs(HS), ETF: _sz()})
    root = tmp_path / "daily"
    fetch, grant = free.public.fetch, free.grant
    stocks = {s: dict(status="OBSERVED", received_at=OPEN.isoformat(), receipt=digest(s)) for s in close.EXPECTED[3:]}
    monkeypatch.setattr(close, "now", lambda: site.at)
    monkeypatch.setattr(close, "_position", lambda: (OWNER, True))
    monkeypatch.setattr(close, "review", lambda *a: dict(pending=[], inputs_hash="rating"))
    monkeypatch.setattr(close, "check_storage", lambda: None)
    monkeypatch.setattr(close.sources, "prefetch_exchange", lambda *a, **kw: {})
    monkeypatch.setattr(close.exchange, "symbols_at", lambda at: close.EXPECTED[3:])
    monkeypatch.setattr(close.exchange, "run", lambda day: dict(
        period=day, cutoff=CUTOFF.isoformat(), network_requests=0, rows=stocks))
    monkeypatch.setattr(free, "grant", lambda s, at: dict(grant(s, at), personal=True))

    def network(q, *, before_send):
        raw, received = fetch(q, before_send=before_send)
        if q["symbol"] == CNI and site.at == OPEN:
            raise httpx.ReadTimeout("offline")
        return raw, received

    monkeypatch.setattr(free.public, "fetch", network)
    first = close.cycle(root)
    assert first["observed"] == 11 and first["next_check_at"] == (OPEN + timedelta(minutes=10)).isoformat()
    assert len(site.calls) == 4
    site.at += timedelta(minutes=10)
    again = close.cycle(root)
    assert again["observed"] == 12 and again["next_check_at"] == LATE.isoformat()
    assert site.calls[4:] == [(CNI, site.at)]
    path = close._day_path(root, date.fromisoformat(DAY))
    prior = close.read(path)
    assert prior["missing"] == {HS: "NOT_PUBLISHED", ETF: "NOT_PUBLISHED"}
    close._store(path, dict(prior, missing={HS: "CONFLICT", ETF: "CONFLICT"}))
    site.docs = _samples()
    site.at = OPEN + timedelta(hours=1)
    assert close.cycle(root)["observed"] == 12 and len(site.calls) == 5
    assert close.read(path) == prior
    assert (root / "summary.md").read_text("utf8").count("官网尚未更新") == 2
    site.at = LATE
    final = close.cycle(root)
    assert final["status"] == "COMPLETE" and final["observed"] == 14
    assert site.calls[5:] == [(HS, LATE), (ETF, LATE)]
    site.at = CHECK
    assert set(_sign(site, site.docs)) == set(site.docs)
    assert len(site.calls) == 11


def test_absent_first_pointer_never_falls_back_to_historical_storage(site, monkeypatch):
    real = free.read

    def read(path):
        if not path.is_file():
            raise ValueError("MATERIAL_HISTORICAL_CONTENT_UNAVAILABLE")
        return real(path)

    monkeypatch.setattr(free, "read", read)
    site.at = OPEN
    assert {v["status"] for v in free.audit(DAY, at=OPEN).values()} == {"MISSING"}
    site.docs[ETF] = _sz()
    result = free.prefetch(DAY)
    assert result["rows"][ETF]["reason"] == "NOT_PUBLISHED"
    assert len(site.calls) == 4


@pytest.mark.parametrize(("first", "expected"), [
    (LATE, LATE + timedelta(minutes=10)),
    (CUTOFF - timedelta(minutes=10), None),
])
def test_restart_near_midnight_never_spends_second_attempt_immediately(site, first, expected):
    site.at = first
    site.docs[ETF] = _sz()
    report = free.prefetch(DAY)
    assert report["retry_at"] == (expected.isoformat() if expected else None)
    site.at += timedelta(minutes=1)
    free.prefetch(DAY)
    assert len(site.calls) == 4


@pytest.mark.parametrize("issue", [dict(reason="WINDOW_OR_BUDGET"), dict(stopped="RATE_LIMITED")])
def test_late_public_slot_keeps_stock_recovery_earlier(issue):
    combined = dict(public=dict(retry_at=LATE.isoformat()), exchange=issue)
    assert close._retry(combined, OPEN, CUTOFF) == OPEN + timedelta(minutes=5)
    issue["retry_at"] = (OPEN + timedelta(minutes=18)).isoformat()
    assert close._retry(combined, OPEN, CUTOFF) == OPEN + timedelta(minutes=18)


@pytest.mark.parametrize(("bad", "error"), [
    (lambda rows: rows[1].update(indexCode="000905"), "IDENTITY"),
    (lambda rows: rows[1].update(tradeDate="20261222"), "DATES"),
    (lambda rows: rows[0].update(close=0), "NUMBER"),
    (lambda rows: rows[0].update(tradeDate="20261218"), "DATES"),
])
def test_inconsistent_old_pages_are_not_classified_as_delayed_close(bad, error):
    doc = _cs(HS)
    bad(doc["data"])
    with pytest.raises(ValueError, match=error) as result:
        free.public.parse(free.request(HS, DAY), _raw(doc))
    assert not isinstance(result.value, free.public.AwaitingClose)
