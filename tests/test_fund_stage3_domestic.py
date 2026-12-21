"""阶段 3 境内诊断的授权、边界和最小保存。全部使用内存传输。"""

import json
from datetime import datetime, timedelta
from types import SimpleNamespace

import httpx
import pytest
from app.commands import fund_stage3_domestic as d

AT = datetime.fromisoformat("2026-12-17T16:00:00+08:00")


def registered(code=d.TS, **changes):
    row = dict(source_code=code, enabled=True, license_scope=d.SCOPE if code == d.TS else d.DB_SCOPE,
               authorization_verified_at=AT - timedelta(days=1), retention_days=365,
               rate_limit_per_minute=200, authorized_api_names=list(d.APIS))
    return d.grant({**row, **changes}, code, AT)


@pytest.mark.parametrize("changes", [
    {"enabled": False}, {"authorization_verified_at": AT + timedelta(seconds=1)}, {"license_scope": "unknown"},
    {"rate_limit_per_minute": 0}, {"retention_days": 0}, {"authorized_api_names": ["news"]},
])
def test_registration_required(changes):
    assert registered(**changes)["apis"] == []


def test_plan_and_cases():
    assert registered(d.DB)["apis"] == ["fund_nav"]
    assert set(registered()["apis"]) == set(d.APIS)
    assert len(d.cases()) == len({d.sample_id(c) for c in d.cases()}) == 21
    assert {c.code for c in d.cases() if c.api == "index_daily"} == set(d.INDEXES)
    assert {c.code for c in d.cases() if c.api == "fund_div"} == {"002112.OF", "012630.OF", "012970.OF"}


def sample(monkeypatch, *, code=429, live=True, url=d.probe.API):
    granted = {k: registered(k) for k in (d.TS, d.DB)}
    monkeypatch.setattr(d, "registry", lambda at: granted)
    monkeypatch.setattr(d, "now", lambda: AT)
    monkeypatch.setattr(d, "calendar", lambda: ([d.date(2026, 12, 14), d.PREVIOUS, d.TARGET], "sample"))
    monkeypatch.setattr(d, "wait_for_tushare_slot", lambda n: n)
    monkeypatch.setattr(d, "get_settings", lambda: SimpleNamespace(
        tushare_api_url=url, tushare_token=SimpleNamespace(get_secret_value=lambda: "token-not-for-output")))
    requests = []

    def serve(request):
        requests.append(request)
        if request.method == "POST":
            assert str(request.url) == d.probe.API
            return httpx.Response(code, json={"msg": "token-not-for-output"})
        assert b"token-not-for-output" not in request.content
        return httpx.Response(403)

    report = d.run(live, transport=httpx.MockTransport(serve))
    assert "token-not-for-output" not in json.dumps(report)
    return requests, report


@pytest.mark.parametrize("code,expected", [(429, 1), (401, 1), (403, 1), (503, 2)])
def test_stop_before_repeated_requests(monkeypatch, code, expected):
    requests, report = sample(monkeypatch, code=code)
    assert sum(r.method == "POST" for r in requests) == expected
    assert len(requests) == report["network_requests"] == expected + 5
    assert report["production_accepted"] == report["apis_with_sample"] == 0
    assert not any(x["zero_inferred"] for x in report["peer_dividends"].values())


def test_offline_and_url_rejection(monkeypatch):
    assert not sample(monkeypatch, live=False)[0]
    assert all(r.method != "POST" for r in sample(monkeypatch, url="https://invalid.example")[0])


def vendor(key, items, **extra):
    case, = [c for c in d.cases() if d.sample_id(c) == key]
    data = {"items": items, "fields": case.fields.split(","), **extra}
    return d.vendor_sample(case, json.dumps({"code": 0, "data": data}).encode())


def test_empty_peer_dividend_and_truncation():
    assert vendor("fund_div/012630.OF", [])[0]["status"] == "EMPTY"
    assert vendor("fund_div/012970.OF", [], has_more=True)[0]["status"] == "TRUNCATED"


def test_index_wrong_change_date_code():
    row = ["000300.SH", "20261216", 101, 100, 1]
    assert vendor("index_daily/000300.SH", [row])[0]["status"] == "SAMPLE"
    for k, v, expected in [(0, "000905.SH", "WRONG_CODE"), (1, "20261215", "WRONG_DATE"),
                           (4, -1, "INCONSISTENT_CHANGE")]:
        changed = row.copy()
        changed[k] = v
        assert vendor("index_daily/000300.SH", [changed])[0]["status"] == expected


def test_nav_exact_date_conflict_and_incomplete_page():
    record = {"date": "2026-12-16", "fundcode": "002112", "netvalue": "1.0", "totalnetvalue": "2.1"}
    body = {"currentPage": 1, "totalPage": 1, "totalCount": 1, "dataList": [record]}
    good, primary = d.publisher_sample("002112", json.dumps(body).encode())
    assert good["status"] == "SAMPLE"
    key = "fund_nav/002112.OF"
    _, other = vendor(key, [["002112.OF", "20261216", "20261217", 1, 2]])
    samples = {d.sample_id(c): {"api": c.api, "status": "NOT_TESTED"} for c in d.cases()}
    checks = d.summarize(samples, {"official/002112": primary, key: other})
    assert checks["nav_checks"]["002112"]["status"] == "CONFLICT"
    body.update(totalPage=2, totalCount=2)
    assert d.publisher_sample("002112", json.dumps(body).encode())[0]["status"] == "TRUNCATED"
    record.update(fundcode="008888")
    assert not d.publisher_sample("002112", json.dumps(body).encode())[1]


def test_manager_bad_field_is_diagnosed_without_exporting_it():
    items = [["002112.OF", "20200101", None], ["002112.OF", None, "20231001"]]
    data = {"items": items, "fields": d.MANAGER.fields.split(","), "has_more": False}
    out = d.detail(d.MANAGER, json.dumps({"code": 0, "data": data}).encode())
    assert out["status"] == "FORMAT_CHANGED" and out["field_checks"]["begin_date_missing"] == 1
    assert "20231001" not in json.dumps(out)


@pytest.mark.parametrize("outside", [True, False])
def test_history_recheck_never_accepts_extra_days(outside):
    days = ["20261125", "20261126", "20261127", "20261130"]
    old = {d.date.fromisoformat(day).isoformat(): (1, 2, 3, "2026-11-30") for day in days}
    if outside:
        days.append("20261124")
    rows = [["002112.OF", "20261130", day, 1, 2, 3] for day in days]
    data = {"items": rows, "fields": d.HISTORY.fields.split(","), "has_more": False}
    out = d.detail(d.HISTORY, json.dumps({"code": 0, "data": data}).encode(), old)
    assert out["outside_count"] == int(outside)
    assert out["status"] == ("QUARANTINE_RANGE_OR_VALUE" if outside else "SAME_FOUR_IN_RANGE")


@pytest.mark.parametrize("name,market", [(d.INDEX_NAME, "SSE"), ("其他指数", "CSI"), (d.INDEX_NAME, "CSI")])
def test_index_identity_before_alias_query(name, market):
    case = d.probe.Case("index_basic", "000171.CSI", "ts_code,name,fullname,market")
    data = {"items": [[case.code, "index", name, market]], "fields": case.fields.split(","), "has_more": False}
    out = d.detail(case, json.dumps({"code": 0, "data": data}).encode(), market="CSI")
    assert (out["status"] == "IDENTITY_MATCH") == (name == d.INDEX_NAME and market == "CSI")


@pytest.mark.parametrize("symbol,close,verdict", [
    ("000171.CSI", "101.0", "MATCH"), ("000171.SH", "101", "WRONG_IDENTITY"),
    ("000171.CSI", "102.00", "CONFLICT"), ("000171.CSI", "101.001", "ROUNDING_REVIEW"),
])
def test_alias_same_day_typed_comparison(symbol, close, verdict):
    from app.services.fund_evidence_quotes import FIELDS

    raw = {"code": 0, "data": {"fields": list(FIELDS), "has_more": False,
                               "items": [[symbol, "20261216", float(close), 100, float(close) - 100, 5]]}}
    for_day = {"indexNameCnAll": d.INDEX_NAME, "indexCode": "000171"}
    official = {"code": "200", "success": True, "data": [
        dict(for_day, tradeDate="20261215", close=100),
        dict(for_day, tradeDate="20261216", close="101.00", change=1, changePct="1.00"),
    ]}
    assert d.compare_prices(json.dumps(raw).encode(), json.dumps(official).encode())["status"] == verdict


def test_manager_status_not_missing_or_date():
    columns = "ts_code,ann_date,begin_date,end_date"
    items = [["002112.OF", "20200101", "20200101", key] for key in (None, "--", "20250101", "20260230", "在任")]
    data = {"items": items, "fields": columns.split(","), "has_more": False}
    out = d.manager_format(json.dumps({"code": 0, "data": data}).encode(), columns)
    assert out["status"] == "MANUAL_REVIEW" and set(out["end_date_types"]) == {
        "null", "text_placeholder", "date", "invalid_day", "status_text"}


def receipt():
    stamp = AT.isoformat()
    return {"checked_at": stamp, "finished_at": stamp, "production_writes": False, "production_accepted": 0,
            "samples": {"one": {"started_at": stamp, "received_at": stamp}}}


@pytest.mark.parametrize("condition", ["changed", "scope", "clock", "oversize", "ok"])
def test_receipt_readback_is_bounded_and_fail_closed(tmp_path, condition):
    evidence = receipt()
    if condition == "scope":
        evidence["production_accepted"] = 1
    if condition == "clock":
        evidence["samples"]["one"]["received_at"] = (AT - timedelta(seconds=1)).isoformat()
    raw = d.canonical(evidence).encode() if condition != "oversize" else b"x" * 32769
    path = tmp_path / "receipt.json"
    path.write_bytes(raw)
    identity = d.sha256(raw).hexdigest()
    if condition == "ok":
        assert d._saved(path, identity) == evidence
    else:
        with pytest.raises(ValueError, match="STAGE3_RECEIPT"):
            d._saved(path, "0" * 64 if condition == "changed" else identity)
