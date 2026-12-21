"""全内存样本。日期、归属、原件混用时，估值不得沿用上一窗口或其余公司的数字。"""

import json
from copy import deepcopy
from datetime import date, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace

import pytest
from app.services import fund_008888_valuation_watch as watch

AT = datetime.fromisoformat("2026-12-20T00:30:00+08:00")
LATE = (AT + timedelta(seconds=1)).isoformat()
DAYS = [f"2026-12-{d}" for d in (11, 14, 15, 16, 17, 18)]
TARGET, *STOCKS = watch.source.chip.SYMBOLS
FY, Q3 = watch.valuation.FY, watch.Q3


def financial(code, period, rows):
    key = code + period
    published = "2026-04-15" if period == FY else "2026-10-30"
    public = datetime.fromisoformat(published + "T00:00:00+08:00")
    received = "2026-12-03T15:00:00+08:00"
    catalog = dict(url="https://www.cninfo.com.cn/new/hisAnnouncement/query", sha256="f" * 64,
                   file="raw/" + "f" * 64 + ".json", received_at=received)
    url = watch.company.CNINFO + key
    rows.append(dict(announcementId=key, announcementTime=int(public.timestamp() * 1000), secCode=code[:6],
                     secName=code, announcementTitle=key, adjunctUrl=key))
    return dict(id=key, title=key, url=url, published=published, catalog=catalog,
                original=dict(request_hash=watch.digest(key), received_at=received),
                values=dict(sourceUrl=url, endDate=period, publishedDate=published))


@pytest.fixture
def sample(monkeypatch):
    rows, prices, refs = [], {}, {}
    reports = {s: dict(version=watch.digest(s), published_on="2026-10-28", received_at="2026-10-29T12:00:00+08:00")
               for s in (watch.CODE, watch.ETF)}
    weights = dict.fromkeys(STOCKS, "5")
    book = dict(as_of=Q3, basis="DISCLOSED_ONLY", target=watch.ETF, full_portfolio=False, reports=reports,
                covered_pct="50", uncovered_pct="50",
                top10=[dict(code=s, name=s, combined_pct=w) for s, w in weights.items()])
    index = dict(fundCode=watch.CODE, fundReportId=reports[watch.CODE]["version"],
                 storage=dict(read_succeeded=True, checked_at="2026-12-04T10:00:00+08:00"),
                 sources={s: dict(financials=[financial(s, p, rows) for p in (FY, Q3)]) for s in STOCKS})
    companies = [dict(stockCode=s, stockName=s, history=[deepcopy(r["values"])
                 for r in index["sources"][s]["financials"]]) for s in STOCKS]
    ctx = dict(fund_code=watch.CODE, purpose="ROLLING_RESEARCH_ONLY", days=DAYS.copy(), calendar="v1",
               grant={"version": "grant"}, weights=weights,
               roster=dict(as_of=Q3, reports=deepcopy(reports), symbols=[TARGET, *STOCKS]))
    for code in [TARGET, *STOCKS]:
        for api in (["fund_daily", "fund_nav"] if code == TARGET else ["daily"]):
            key = f"{api}/{code}"
            prices[key] = {d: dict(ts_code=code, trade_date=d, nav_date=d, ann_date=d,
                                   pre_close=10, close=10, unit_nav=8) for d in DAYS}
            refs[key] = dict(receipt=watch.digest(key), sha256=watch.digest(prices[key]),
                             received_at="2026-12-19T12:00:00+08:00", checked_at="2026-12-19T12:01:00+08:00")
    window = dict(scope=watch.digest(ctx), days=DAYS.copy(), refs=deepcopy(refs), problems={},
                  available_at="2026-12-19T12:01:00+08:00")

    def load(scope, request, at):
        key = request["api"] + "/" + request["params"]["ts_code"]
        assert at == AT and scope["grant"]["version"] == "grant"
        return prices[key], refs[key]

    def facts(issuer, stock, at):
        assert issuer is index and at == AT
        n = Decimal(100)
        return (dict(annual_profit=n, ytd=n, prior_ytd=n / 2, equity=n * 2, cash=n, shares=(n, n), holders=[]),
                {FY: {}, Q3: {}})

    monkeypatch.setattr(watch.source, "calendar", lambda: (list(map(date.fromisoformat, DAYS)), "v1"))
    monkeypatch.setattr(watch.source, "required_session", lambda at: DAYS[-1])
    monkeypatch.setattr(watch.source, "load", load)
    monkeypatch.setattr(watch.source, "grant_at", lambda at, provider=None: ctx["grant"])
    monkeypatch.setattr(watch.exposure, "_disclosed", lambda at: (book, companies))
    monkeypatch.setattr(watch.exposure, "_local", lambda path: index)
    monkeypatch.setattr(watch.exposure, "ISSUER_REFS", watch.digest(index))
    monkeypatch.setattr(watch.exposure, "_raw", lambda *args: dict(announcements=rows))
    monkeypatch.setattr(watch.valuation, "_facts", facts)
    return SimpleNamespace(ctx=ctx, window=window, index=index, book=book, companies=companies,
                           prices=prices, refs=refs, catalog=rows)


def test_scenario_reprices_each_issuer_with_its_own_close_without_daily_signoff(sample):
    sample.prices["daily/" + STOCKS[0]][DAYS[-1]]["close"] = 12
    result = watch.analyze(sample.ctx, sample.window, AT)
    brief = result["brief"]
    assert brief["scenario"]["count"] == 10 and brief["scenario"]["coverage_pct"] == "50"
    assert brief["scenario"]["pe_ttm"] == ["6.77", "6.78"]
    assert brief["etf_premium_pct"] == "25.000000" and brief["trade_day"] == DAYS[-1]
    assert [row["close"] for row in result["details"]["stocks"]] == ["12"] + ["10"] * 9
    assert len(result["sources"]["issuers"]) == 10 and "假设" in brief["basis"]
    assert brief["latest_published_on"] == "2026-10-30" and brief["change_check_through"] is None
    assert brief["index_checked_at"] == sample.index["storage"]["checked_at"]
    assert any("历史分位" in gap for gap in result["gaps"])
    json.dumps(result, allow_nan=False)


@pytest.mark.parametrize("fault", ["new_period", "amended", "duplicate", "lost", "late", "wrong_name", "new_url"])
def test_local_history_change_isolates_only_one_stock_in_both_shared_book_and_valuation(sample, fault):
    first = sample.companies[0]
    history = first["history"]
    if fault == "new_period":
        history.append(dict(history[1], endDate="2026-11-30", publishedDate="2026-12-19"))
    elif fault == "amended":
        history[1]["netProfit"] = 314
    elif fault == "duplicate":
        history.append(dict(history[1], publishedDate="2026-12-19"))
    elif fault == "lost":
        history.pop(0)
    elif fault == "late":
        history[0]["publishedDate"] = "2026-12-21"
    elif fault == "wrong_name":
        first["stockName"] = "another issuer"
    else:
        history[0]["sourceUrl"] = "https://example.org/correction"
    book, index = watch.verified_book(sample.ctx, AT)
    status = book["history_check"]
    assert set(status["excluded"]) == {STOCKS[0]} and set(status["checked_codes"]) == set(STOCKS[1:])
    assert status["latest_published_on"] == "2026-10-30" and status["change_check_through"] is None
    assert watch.digest(index) == watch.exposure.ISSUER_REFS and "history_check" not in sample.book
    result = watch.analyze(sample.ctx, sample.window, AT)
    assert result["brief"]["scenario"]["coverage_pct"] == "45"
    assert result["details"]["missing"] == status["excluded"] and STOCKS[0] not in result["sources"]["issuers"]


def test_older_years_and_reordered_history_do_not_change_the_matched_version(sample):
    baseline = watch.verified_book(sample.ctx, AT)[0]["history_check"]
    history = sample.companies[0]["history"]
    history.reverse()
    history.append(dict(endDate="2024-12-31"))
    assert watch.verified_book(sample.ctx, AT)[0]["history_check"] == baseline


@pytest.mark.parametrize("fault", ["calendar", "weights", "holdings", "index", "late_index", "late_book",
                                  "late_window", "window_date", "scope", "quarter"])
def test_wrong_or_future_scope_cannot_borrow_any_valuation(sample, monkeypatch, fault):
    if fault == "calendar":
        monkeypatch.setattr(watch.source, "calendar", lambda: (list(map(date.fromisoformat, DAYS)), "v2"))
    elif fault == "weights":
        sample.ctx["weights"][STOCKS[0]] = "15"
        sample.window["scope"] = watch.digest(sample.ctx)
    elif fault == "holdings":
        sample.book["reports"][watch.ETF]["version"] = "another"
    elif fault == "index":
        sample.index["fundReportId"] = "another"
    elif fault == "late_index":
        sample.index["storage"]["checked_at"] = LATE
        monkeypatch.setattr(watch.exposure, "ISSUER_REFS", watch.digest(sample.index))
    elif fault == "late_book":
        sample.book["reports"][watch.CODE]["received_at"] = LATE
        sample.ctx["roster"]["reports"] = deepcopy(sample.book["reports"])
        sample.window["scope"] = watch.digest(sample.ctx)
    elif fault == "late_window":
        sample.window["available_at"] = LATE
    elif fault == "window_date":
        sample.window["days"][-1] = "2026-12-17"
    elif fault == "scope":
        sample.window["scope"] = "unrelated"
    else:
        sample.book["as_of"] = "2026-06-30"
    result = watch.analyze(sample.ctx, sample.window, AT)
    assert result["gaps"] and not result["brief"] and not result["details"]


@pytest.mark.parametrize("fault", ["prior_close", "split", "other_date", "other_code", "absent", "ref", "late",
                                  "conflict", "catalog", "late_pdf", "late_catalog", "missing_pdf"])
def test_bad_single_issuer_is_removed_from_both_coverage_and_earnings(sample, monkeypatch, fault):
    code = STOCKS[0]
    key = "daily/" + code
    rows = sample.prices[key]
    if fault == "prior_close":
        rows[DAYS[2]]["pre_close"] = 20
    elif fault == "split":
        rows[DAYS[0]]["split"] = True
    elif fault == "other_date":
        rows[DAYS[-1]]["trade_date"] = DAYS[1]
    elif fault == "other_code":
        rows[DAYS[-1]]["ts_code"] = STOCKS[1]
    elif fault == "absent":
        del sample.window["refs"][key]
    elif fault == "ref":
        sample.refs[key]["sha256"] = "0" * 64
    elif fault == "late":
        sample.refs[key]["checked_at"] = LATE
        sample.window["refs"][key] = sample.refs[key]
    elif fault == "conflict":
        sample.window["problems"][key] = "CONFLICT"
    elif fault == "catalog":
        sample.catalog[0]["secCode"] = STOCKS[1][:6]
    elif fault == "missing_pdf":
        facts = watch.valuation._facts

        def missing(index, stock, at):
            if stock["code"] == code:
                raise FileNotFoundError
            return facts(index, stock, at)

        monkeypatch.setattr(watch.valuation, "_facts", missing)
    else:
        kind = "original" if fault == "late_pdf" else "catalog"
        sample.index["sources"][code]["financials"][0][kind]["received_at"] = LATE
        monkeypatch.setattr(watch.exposure, "ISSUER_REFS", watch.digest(sample.index))
    result = watch.analyze(sample.ctx, sample.window, AT)
    aggregate = result["brief"]["scenario"]
    assert aggregate["count"] == 9 and aggregate["coverage_pct"] == "45"
    assert set(result["details"]["missing"]) == {code} and code not in result["sources"]["issuers"]


@pytest.mark.parametrize("fault", ["nav_date", "ann_date", "receipt", "grant"])
def test_etf_premium_needs_same_day_price_and_visible_nav(sample, monkeypatch, fault):
    key = "fund_nav/" + TARGET
    if fault == "grant":
        monkeypatch.setattr(watch.source, "grant_at", lambda at, provider: {"version": "other"})
    elif fault == "receipt":
        sample.refs[key]["received_at"] = LATE
        sample.window["refs"][key] = sample.refs[key]
    else:
        sample.prices[key][DAYS[-1]][fault] = "2026-12-21"
    result = watch.analyze(sample.ctx, sample.window, AT)
    assert "etf_premium_pct" not in result["brief"] and result["brief"]["scenario"]["count"] == 10
    assert any("折溢价" in gap for gap in result["gaps"])
