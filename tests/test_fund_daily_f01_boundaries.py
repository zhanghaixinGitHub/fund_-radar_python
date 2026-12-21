"""接口级正常和边界样本。全部使用隔离数据。"""

import json
from collections import Counter
from types import SimpleNamespace

import httpx
import pytest
from app.commands import fund_daily_source_probe as probe
from pydantic import SecretStr

DATA = {"trade_date": "20261215", "nav_date": "20261215", "ann_date": "20261215",
        "unit_nav": 1.1, "accum_nav": 1.2, "close": 100, "pre_close": 101, "pct_chg": -0.99,
        "turnover_rate": 0, "fd_share": 23.4, "weight": 0.23, "name": "测试",
        "begin_date": "20240912", "end_date": None, "ex_date": "20190717", "div_cash": 0.04,
        "market": "E", "index_code": "801010.SI", "level": "L1", "src": "SW2021", "con_code": "000988.SZ"}


def response(case, **changes):
    row = DATA | {"ts_code": case.code}
    if case.api == "index_weight":
        row.update(index_code=case.code, trade_date=case.start)
    if case.api == "fund_div":
        row.update(ann_date="20190716")
    if case.api == "fund_nav":
        row.update(ann_date=case.end, nav_date=case.end)
    row.update(changes)
    fields = case.fields.split(",")
    return {"code": 0, "data": {"fields": fields, "items": [[row[k] for k in fields]]}}


@pytest.mark.parametrize("case", probe.CASES, ids=lambda c: c.api + "-" + c.code)
def test_each_query_valid_and_missing_each_requested_column(case):
    assert probe.assess(case, response(case))["status"] == "SAMPLE"
    for n in range(len(case.fields.split(","))):
        doc = response(case)
        doc["data"]["fields"].pop(n)
        doc["data"]["items"][0].pop(n)
        assert probe.assess(case, doc)["status"] == "FORMAT_CHANGED"
    doc = response(case)
    doc["data"]["has_more"] = True
    assert probe.assess(case, doc)["status"] == "TRUNCATED"


def test_boundary_scope_and_no_extrapolation(monkeypatch):
    monkeypatch.setattr(probe, "wait_for_tushare_slot", lambda rate: None)
    calls = []

    def handler(req):
        api = json.loads(req.content)["api_name"]
        calls.append(api)
        case = next(c for c in probe.BOUNDARIES if c.api == api)
        data = response(case)
        if api == "daily":
            data["data"]["items"] = []
        return httpx.Response(200, json=data)

    registry = {"enabled": True, "verified": "2026-12-16", "apis": [c.api for c in probe.CASES], "rate": 100}
    settings = SimpleNamespace(tushare_api_url=probe.API, tushare_token=SecretStr("fake"))
    result = probe.run(registry, settings, live=True, boundary=True, transport=httpx.MockTransport(handler))
    assert Counter(calls) == {"fund_div": 1, "fund_nav": 1, "daily": 1}
    assert result["counts"] == {"SAMPLE": 2, "EMPTY": 1}
    assert result["checks"][0]["cash_per_ten_match"] == {"2019-07-17": True, "2019-05-31": None}
    assert all(len(t["response_sha256"]) == 64 for t in result["checks"])


@pytest.mark.parametrize(("api", "values", "status"), [
    ("fund_manager", {"end_date": "20200101"}, "WRONG_DATE"),
    ("fund_div", {"ex_date": "20190229"}, "FORMAT_CHANGED"),
    ("fund_share", {"fd_share": -3}, "FIELD_MISSING"),
    ("index_classify", {"level": "L2"}, "WRONG_SCOPE"),
    ("daily_basic", {"turnover_rate": -1}, "FIELD_MISSING"),
    ("fund_basic", {"name": ""}, "FIELD_MISSING"),
    ("index_weight", {"index_code": "000905.SH"}, "WRONG_CODE"),
])
def test_source_specific_boundaries(api, values, status):
    case = next(c for c in probe.CASES if c.api == api)
    assert probe.assess(case, response(case, **values))["status"] == status


def test_dividend_repeats_and_revisions():
    case = probe.DIVIDEND_DETAIL
    doc = response(case, div_proc="实施", imp_anndate="20190716", base_date="20190712",
                   record_date="20190717", pay_date="20190718")
    rows = doc["data"]["items"]
    rows.append(list(rows[0]))
    result = probe.assess(case, doc)
    assert result["implemented_events"] == result["repeated_rows"] == 1
    rows[-1][-1] = 0.05
    assert probe.assess(case, doc)["status"] == "EVENT_CONFLICT"
    rows[0][4] = "预案"
    assert probe.assess(case, doc)["status"] == "PROCESS_REVIEW"
