"""新交易日只复用同份额、同授权、已实收的深交所原件。所有收件均在临时目录。"""

from datetime import datetime

import pytest
from app.services import fund_008888_free_close as free
from app.services import fund_008888_quote_projection as projection
from app.services import fund_008888_rolling as rolling
from app.services import fund_008888_supplement_market as supplement
from app.services.direction_1d_protocol import calendar, digest
from app.services.fund_f03_sources import Unavailable
from app.services.fund_ready_sources_receipts import Proofs

from test_fund_008888_free_evidence import OWNER
from test_fund_008888_free_evidence import site as site
from test_fund_008888_public_quotes import ETF, _raw, _sz

DAYS = ["2026-12-" + d for d in ("24", "25", "28", "29", "30", "31")]
AT = datetime.fromisoformat("2026-12-31T23:50:00+08:00")


@pytest.fixture
def captured(site, monkeypatch):
    def send(q, *, before_send):
        before_send()
        site.calls.append(q["day"])
        doc = _sz()
        price = DAYS.index(q["day"]) + 100
        row = doc[0]["data"][0]
        row.update(jyrq=q["day"], ss=str(price), qss=str(price - 1), sdf=f"{100 / (price - 1):.2f}")
        doc[0]["data"] = [row]
        return _raw(doc), site.at

    monkeypatch.setattr(free.public, "fetch", send)
    monkeypatch.setattr(rolling, "now", lambda: site.at)
    grant = free.grant
    monkeypatch.setattr(free, "grant", lambda *args: dict(grant(*args), retention=14))
    for day in DAYS:
        site.at = datetime.fromisoformat(day + "T17:30:00+08:00")
        free._capture(free.request(ETF, day), OWNER, lambda: None)
    assert site.calls == DAYS
    site.at = AT
    monkeypatch.setattr(free.public, "fetch", lambda *a, **kw: pytest.fail("禁止补签"))
    monkeypatch.setattr(rolling.source, "grant_at", lambda *a: dict(version="test"))
    monkeypatch.setattr(rolling, "roster", lambda *a: dict(current_matches=[], sources={}, gaps=[]))
    return dict(fund_code="008888", purpose="ROLLING_RESEARCH_ONLY", owner_hash=OWNER,
                grant=dict(version="test"), weights={}, days=DAYS, calendar=calendar()[1])


def test_six_prices_do_not_verify_shares_nav_or_create_a_combined_receipt(captured, tmp_path):
    result = rolling.review(captured, AT, home=tmp_path)
    assert result["status"] == "REVIEW" and not result["refs"] and not result["formal"]
    assert list(result["szse_receipts"]) == DAYS
    assert result["brief"]["etf"]["return_pct"] == 5
    assert result["brief"]["etf"]["turnover_cny"] == 5 * 494002000
    assert result["details"]["estimated"] is None and not result["brief"]["verified_each_day"]
    assert result["problems"]["fund_daily/" + ETF] == "PAID_API_DISABLED"
    assert result["problems"]["fund_nav/" + ETF] == "PAID_API_DISABLED"
    assert result["details"]["shares"]["sample_aggregate"] is None
    assert rolling.review(captured, AT, home=tmp_path) == result


@pytest.mark.parametrize("change", ["earlier", "grant", "owner", "first", "gap", "calendar", "conflict", "expired"])
def test_ineligible_or_conflicting_price_keeps_window_incomplete(captured, change, tmp_path, site, monkeypatch):
    at = AT
    if change == "earlier":
        at = datetime.fromisoformat(DAYS[-1] + "T17:29:00+08:00")
    elif change == "expired":
        site.at = datetime.fromisoformat("2027-01-15T12:00:00+08:00")
    elif change == "grant":
        site.allowed.remove(ETF)
    elif change == "owner":
        captured["owner_hash"] = digest("different")
    elif change in ("first", "gap"):
        q = free.request(ETF, DAYS[0 if change == "first" else 3])
        path = Proofs(free.HOME).path("first", free._key(q, OWNER))
        path.rename(path.with_suffix(".missing"))
    elif change == "calendar":
        captured["calendar"] = "stale"
        with pytest.raises(Unavailable, match="WRONG_BASIS"):
            rolling.review(captured, at, home=tmp_path)
        return
    else:
        parser = free.public.parse

        def changed(q, raw):
            row = parser(q, raw)
            return dict(row, pre_close=99) if q["day"] == DAYS[2] else row

        monkeypatch.setattr(free.public, "parse", changed)
    result = rolling.review(captured, at, home=tmp_path)
    assert result["brief"]["etf"] is None and "szse_receipts" not in result
    assert "SZSE/" + ETF in result["problems"]


def test_paid_cache_not_touched_for_new_dates(monkeypatch):
    monkeypatch.setattr(rolling.source, "Proofs", lambda *a: pytest.fail("禁止读旧付费缓存"))
    monkeypatch.setattr(free.chip, "_latest", lambda *a: pytest.fail("禁止查旧付费单日"))
    for api in ("fund_daily", "fund_nav", "fund_share", "fund_basic"):
        assert rolling.source.load(dict(days=DAYS), rolling.query(api, ETF, DAYS), AT) is None
    for field in ("fd_share", "unit_nav", "adj_nav"):
        with pytest.raises(Unavailable, match="PAID_API_DISABLED"):
            supplement._daily_original(field, DAYS[-2:], {}, AT)
    assert not rolling.source.disabled("daily", DAYS)
    assert not rolling.source.disabled("fund_nav", ["2026-12-23"])


def test_official_rolling_output_only_exposes_bands():
    original = dict(etf_source="SZSE", etf_daily_pct=[1.56789] * 5, return_pct=4.21234, drawdown_pct=-0.3182)
    view = projection.rolling_summary(original)
    assert view["return_pct"] == "上涨至少3%" and view["drawdown_pct"] == "下跌不足1%"
    assert view["etf_daily_pct"] == ["上涨1%至不足3%"] * 5 and original["return_pct"] == 4.21234
    public = dict(comparisons=dict(five_day=dict(daily=[[day] for day in DAYS[1:]],
                                                 etf_daily_pct=original["etf_daily_pct"])))
    projection._etf(public, {(DAYS[-1], ETF): ("key", {}, DAYS[-2])})
    assert public["comparisons"]["five_day"]["etf_daily_pct"] == view["etf_daily_pct"]
