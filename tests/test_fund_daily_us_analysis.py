"""017437 的离线收盘贡献与独立盘中快照验证。所有原件均为 D 盘临时样本。"""

import json
from datetime import datetime, timedelta
from hashlib import sha256

import pytest
from app.services import fund_daily_evidence as evidence
from app.services.direction_1d_protocol import digest
from app.services.fund_daily_market_clock import latest_us_close
from app.services.fund_daily_us_analysis import analyze

AT = datetime.fromisoformat("2026-12-17T07:00:00+08:00")
STAMP = "2026-12-16T14:00:00-05:00"
PUBLIC = "2026-12-16T14:01:00-05:00"


def source(path, body):
    raw = json.dumps(body).encode()
    path.write_bytes(raw)
    return {"raw_path": str(path), "raw_sha256": sha256(raw).hexdigest()}


@pytest.fixture
def make(tmp_path, monkeypatch):
    monkeypatch.setattr(evidence, "SOURCE_ROOT", tmp_path)

    def snapshot(at=AT):
        latest = latest_us_close(at)
        prior = latest_us_close(latest - timedelta(seconds=1))
        data = {"fund_code": "017437", "information_cutoff": at.isoformat(), "documents": [], "companies": [],
                "report": {"endDate": "2026-09-30", "publishedDate": "2026-10-30"}}
        for name, weight, close in (("META", 8, 110), ("NVDA", 6, 95)):
            for key, day, price in (("last", latest, close), ("prior", prior, 100)):
                ref = name + "-" + key
                row = {"trade_date": str(day.date()), "symbol": "us" + name + ".OQ", "currency": "USD", "close": price}
                body = json.dumps(row)
                data["documents"].append({
                    "id": ref, "kind": "MARKET_DATA", "body": body, "body_hash": digest(body),
                    "source_hash": digest(body), "url": "https://example.org/stock",
                    "published_at": (day + timedelta(minutes=3)).isoformat(),
                    **source(tmp_path / (ref + ".json"), row),
                })
            data["companies"].append({
                "code": name + ".US", "weight_pct": weight,
                "quote": {"date": str(latest.date()), "currency": "USD", "closed_at": latest.isoformat(),
                          "session": "REGULAR_CLOSE", "close": close, "previous_close": 100,
                          "source_ref": name + "-last"},
            })
        return data

    return snapshot


def intraday(tmp_path, **changes):
    raw = {"symbol": "META.US", "price": 100, "currency": "USD", "session": "REGULAR_INTRADAY",
           "quote_at": STAMP, "published_at": PUBLIC, **changes}
    return {"url": "https://example.org/intraday", "symbol": raw["symbol"], "quote_at": raw["quote_at"],
            "published_at": raw["published_at"], **source(tmp_path / "snapshot.json", raw)}


def test_contribution_without_rescaling_or_intraday(make):
    result = analyze(make(), AT)
    assert result["gaps"] == [] and result["report_age_days"] == 78
    assert result["price_contribution_pp"] == "0.5"
    assert [r["price_contribution_pp"] for r in result["holdings"]] == ["0.8", "-0.3"]
    assert result["disclosed_pct"] == result["priced_pct"] == result["contribution_coverage_pct"] == "14"
    assert result["uncovered_pct"] == "86" and result["top_three_pct"] == "14"
    assert result["intraday"]["status"] == "NOT_PROVIDED"
    json.dumps(result, allow_nan=False)


@pytest.mark.parametrize("problem", ["previous", "current", "previous_day", "previous_proof", "wrong_time",
                                     "directory", "change", "previous_value", "split", "quote_absent"])
def test_bad_or_missing_price_is_never_a_zero_move(make, tmp_path, problem):
    data = make()
    item = data["companies"][0]
    current, prior = data["documents"][:2]
    if problem == "previous":
        data["documents"].remove(prior)
    elif problem == "current":
        current["raw_sha256"] = "8" * 64
    elif problem == "previous_day":
        prior["body"] = prior["body"].replace("2026-12-15", "2026-12-14")
    elif problem == "previous_proof":
        (tmp_path / "META-prior.json").write_bytes(b'{"changed":true}')
    elif problem == "wrong_time":
        prior["published_at"] = "2026-12-15T15:55:00-05:00"
    elif problem == "directory":
        current.update(source(tmp_path / "discovery.json", json.loads(current["body"])))
    elif problem == "change":
        item["quote"]["change_pct"] = "2.6"
    elif problem == "previous_value":
        item["quote"]["previous_close"] = 95
    elif problem == "split":
        item["quote"]["split_factor"] = 3
    elif problem == "quote_absent":
        del item["quote"]
    result = analyze(data, AT)
    assert result["gaps"] and result["holdings"][0]["status"] == "LIMITED"
    assert result["holdings"][0]["price_contribution_pp"] is None
    assert result["contribution_coverage_pct"] == "6" and result["price_contribution_pp"] == "-0.3"


def test_no_price_no_total(make):
    data = make()
    for company in data["companies"]:
        company.pop("quote")
    result = analyze(data, AT)
    assert result["price_contribution_pp"] is None and result["priced_pct"] == "0"


def test_tencent_both_sessions_in_one_verified_response(make, tmp_path):
    data = make()
    data["documents"].pop(1)
    raw = {"code": 0, "data": {"usMETA.OQ": {"day": [
        ["2026-12-15", "95", "100", "102", "93", "20"], ["2026-12-16", "95", "110", "111", "93", "25"],
    ]}}}
    data["documents"][0].update(url="https://web.ifzq.gtimg.cn/quotes", **source(tmp_path / "tencent.json", raw))
    result = analyze(data, AT)
    assert result["holdings"][0]["previous_source_ref"] == "META-last"
    assert result["price_contribution_pp"] == "0.5"


def test_duplicate_conflicting_close_is_excluded(make, tmp_path):
    data = make()
    doc = data["documents"][0]
    conflict = {**json.loads(doc["body"]), "close": 107}
    body = json.dumps(conflict)
    data["documents"].append({**doc, "id": "conflict", "body": body, "body_hash": digest(body),
                              "source_hash": digest(body), **source(tmp_path / "different.json", conflict)})
    result = analyze(data, AT)
    assert "US_CLOSE_CONFLICT" in result["gaps"] and result["priced_pct"] == "6"


@pytest.mark.parametrize("kind", ["DIVIDEND", "SPLIT", "OTHER"])
def test_issuer_notice_is_not_an_automatic_total_return(make, tmp_path, kind):
    data = make()
    event = {"kind": kind, "ex_date": "2026-12-16", "source_ref": "event"}
    reported = {**event, "symbol": "META.US"}
    body = json.dumps(reported)
    data["documents"].append({
        "id": "event", "kind": "CORPORATE_ACTION", "body": body, "body_hash": digest(body),
        "source_hash": digest(body), "codes": ["META.US"], "url": "https://example.org/issuer",
        "published_at": "2026-12-11T12:00:00-05:00", **source(tmp_path / "event.json", reported),
    })
    result = analyze(data, AT, analysis={"corporate_actions": {"META.US": event}})
    assert result["holdings"][0]["corporate_action"] == event
    assert result["contribution_coverage_pct"] == ("14" if kind == "DIVIDEND" else "6")
    event["kind"] = "DIVIDEND" if kind != "DIVIDEND" else "SPLIT"
    mismatch = analyze(data, AT, analysis={"corporate_actions": {"META.US": event}})
    assert mismatch["gaps"] == ["US_ACTION_UNVERIFIED"]


def test_historical_snapshot_is_only_auxiliary(make, tmp_path):
    data = make()
    expected = analyze(data, AT)
    data["daily_analysis_inputs"] = {"intraday": [intraday(tmp_path)]}
    result = analyze(data, AT)
    snapshot = result.pop("intraday")
    expected.pop("intraday")
    assert result == expected
    assert snapshot["eligible_for_official_close"] is False
    assert snapshot["points"][0]["close_vs_snapshot_pct"] == "10"
    assert snapshot["status"] == "AUXILIARY_ONLY"


@pytest.mark.parametrize("fields", [
    {"quote_at": "2026-12-16T09:29:00-05:00"}, {"quote_at": "2026-12-16T16:00:00-05:00"},
    {"quote_at": "2026-12-16T17:00:00-05:00", "published_at": "2026-12-16T17:04:00-05:00"},
    {"quote_at": "2026-12-15T12:00:00-05:00"}, {"quote_at": "2026-12-16T14:00:00"},
    {"published_at": "2026-12-17T07:00:01+08:00"}, {"session": "POST_MARKET"},
    {"currency": "CNY"}, {"symbol": "NQ=F"}, {"instrumentType": "FUTURE"}, {"evidence_eligible": False},
    {"marketState": "POST"}, {"metadata": {"kind": "DISCOVERY"}},
    {"copied": {"url": "https://example.org", "observed_at": STAMP, "rows": [], "response_sha256": "f" * 64}},
    {"details": {"samples": {"stock": {"rows": []}}}},
])
def test_auxiliary_wrong_time_or_unoriginal_excluded(make, tmp_path, fields):
    result = analyze(make(), AT, analysis={"intraday": [intraday(tmp_path, **fields)]})
    assert result["intraday"]["status"] == "EXCLUDED" and not result["intraday"]["points"]
    assert result["price_contribution_pp"] == "0.5"


def test_early_close_after_holiday(make, tmp_path):
    at = datetime.fromisoformat("2026-11-28T07:00:00+08:00")
    snapshot = intraday(tmp_path, quote_at="2026-11-27T13:01:00-05:00", published_at="2026-11-27T13:01:01-05:00")
    result = analyze(make(at), at, analysis={"intraday": [snapshot]})
    assert result["session_close"] == "2026-11-27T13:00:00-05:00"
    assert result["previous_session_close"].startswith("2026-11-25")
    assert result["intraday"]["status"] == "EXCLUDED"


def test_minute_bar_must_have_ended_by_public_time(make, tmp_path):
    raw = {"chart": {"error": None, "result": [{
        "meta": {"currency": "USD", "symbol": "META", "instrumentType": "EQUITY", "dataGranularity": "1m"},
        "timestamp": [int(datetime.fromisoformat(STAMP).timestamp())],
        "indicators": {"quote": [{"close": [102]}]},
    }]}}
    bar = {"url": "https://query1.finance.yahoo.com/v8/finance/chart/META", "quote_at": STAMP,
           "symbol": "META.US", "available_at": PUBLIC, **source(tmp_path / "bar.json", raw)}
    result = analyze(make(), AT, analysis={"intraday": [bar]})
    assert result["intraday"]["points"][0]["price"] == "102"
    bar["available_at"] = STAMP
    assert not analyze(make(), AT, analysis={"intraday": [bar]})["intraday"]["points"]
    bar.update(available_at="2026-12-17T07:00:10+08:00", published_at=PUBLIC)
    assert not analyze(make(), AT, analysis={"intraday": [bar]})["intraday"]["points"]


@pytest.mark.parametrize("problem", [
    "symbol", "currency", "query", "minute", "duplicate", "future", "close", "directory", "wrong_session", "price",
])
def test_minute_original_mismatch_cannot_be_accepted(make, tmp_path, problem):
    stamp = int(datetime.fromisoformat(STAMP).timestamp())
    meta = {"currency": "USD", "symbol": "META", "instrumentType": "EQUITY", "dataGranularity": "1m"}
    chart = {"meta": meta, "timestamp": [stamp], "indicators": {"quote": [{"close": [102]}]}}
    bar = {"url": "https://query2.finance.yahoo.com/v8/finance/chart/META", "quote_at": STAMP,
           "symbol": "META.US", "available_at": PUBLIC}
    if problem == "symbol":
        meta["symbol"] = "NVDA"
    elif problem == "currency":
        meta["currency"] = "CAD"
    elif problem == "query":
        bar["url"] = "https://query2.finance.yahoo.com/v8/finance/chart/NVDA"
    elif problem == "minute":
        chart["timestamp"][0] += 60
    elif problem == "duplicate":
        chart["timestamp"].append(stamp)
        chart["indicators"]["quote"][0]["close"].append(100)
    elif problem == "future":
        meta["instrumentType"] = "FUTURE"
    elif problem == "close":
        bar.update(quote_at="2026-12-16T15:59:00-05:00", available_at="2026-12-16T16:01:00-05:00")
        chart["timestamp"][0] = int(datetime.fromisoformat(bar["quote_at"]).timestamp())
    elif problem == "directory":
        chart["copied"] = {"source_path": "d:/temp/discovery.json"}
    elif problem == "wrong_session":
        bar["session"] = "POST_MARKET"
    elif problem == "price":
        bar["price"] = 321
    bar.update(source(tmp_path / "chart.json", {"chart": {"error": None, "result": [chart]}}))
    result = analyze(make(), AT, analysis={"intraday": [bar]})
    assert result["intraday"]["status"] == "EXCLUDED"
    assert result["price_contribution_pp"] == "0.5"


def test_index_snapshot_cannot_change_stock_contribution(make, tmp_path):
    data = make()
    ndx = {"trade_date": "2026-12-16", "symbol": "us.NDX", "currency": "USD", "close": 101}
    body = json.dumps(ndx)
    data["documents"].append({
        "id": "ndx", "kind": "MARKET_DATA", "body": body, "body_hash": digest(body), "source_hash": digest(body),
        "url": "https://example.org/ndx", "published_at": "2026-12-16T16:01:00-05:00",
        **source(tmp_path / "ndx.json", ndx),
    })
    result = analyze(data, AT, analysis={"intraday": [intraday(tmp_path, symbol="NDX.US")]})
    assert result["intraday"]["points"][0]["close_vs_snapshot_pct"] == "1"
    assert result["price_contribution_pp"] == "0.5"


@pytest.mark.parametrize("problem", ["code", "cutoff", "weight", "duplicate", "future_report"])
def test_fund_and_weights_bound(make, problem):
    data = make()
    if problem == "code":
        data["fund_code"] = "008888"
    elif problem == "cutoff":
        data["information_cutoff"] = "2026-12-17T00:30:00+08:00"
    elif problem == "weight":
        data["companies"][0]["weight_pct"] = 99
    elif problem == "duplicate":
        data["companies"].append(data["companies"][0])
    else:
        data["report"]["publishedDate"] = "2026-12-18"
    with pytest.raises(ValueError):
        analyze(data, AT)
