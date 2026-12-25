"""分红复核输入隔离试验。只调用样例传输，不连接数据库或供应商。"""

import json
from dataclasses import replace
from datetime import date, datetime, timedelta
from decimal import Decimal

import pytest
from app.models.fund import NavDaily
from app.services import fund_exposure_common as common
from app.services import fund_f03_nav_source as source
from app.services import simulation_dividend_inputs as inputs
from app.services.fund_f03_nav_source import FIELDS, TS, Grant, SourceIssue

CODE = "008888"
AT = datetime.fromisoformat("2026-12-18T10:30:00+08:00")
END = date(2026, 12, 17)
START = date(2026, 12, 15)
GRANT = Grant(TS, frozenset(("fund_nav", "fund_div")), AT - timedelta(days=2), 200, 365, "fixture")
NAV = dict(ts_code=CODE + ".OF", nav_date="20261217", ann_date="20261218", unit_nav="1.50",
           accum_nav="1.50", adj_nav="1.50", accum_div=None)
DIV = dict(ts_code=CODE + ".OF", ann_date="20261208", record_date="20261215", ex_date="20261215",
           div_proc="实施", pay_date="20261216", div_cash="0.02")


def stored(day, value=None):
    return NavDaily(fund_code=CODE, nav_date=day, ann_date=day + timedelta(days=1), unit_nav=Decimal("1.5"),
                    accumulated_nav=Decimal("1.5"), adjusted_nav=Decimal("1.5"), accumulated_dividend=value)


def sample_nav(day):
    return {**NAV, "nav_date": day.strftime("%Y%m%d"), "ann_date": (day + timedelta(days=1)).strftime("%Y%m%d")}


@pytest.fixture
def example(monkeypatch, tmp_path, historical_tushare):
    monkeypatch.setattr(common, "ROOT", tmp_path)
    monkeypatch.setattr(source, "ROOT", tmp_path)
    monkeypatch.setattr(inputs, "RECEIPTS", tmp_path / "requests")
    monkeypatch.setattr(inputs, "now", lambda: AT + timedelta(minutes=6))
    monkeypatch.setattr(source, "now", inputs.now)
    calls, requests = [], {}
    rows = dict(fund_nav=[NAV.copy(), {**sample_nav(START), "accum_div": "0"}], fund_div=[])
    changes = dict(fund_nav={}, fund_div={})

    def download(grant, api, params):
        calls.append((api, params))
        offset, limit = int(params["offset"]), int(params["limit"])
        fields = FIELDS[api].split(",")
        batch = rows[api][offset:offset + limit]
        assert params["ts_code"] == CODE + ".OF"
        if api == "fund_div":
            assert set(params) == {"ts_code", "limit", "offset"}
        data = dict(fields=fields, items=[[row.get(key) for key in fields] for row in batch],
                    count=0, has_more=len(rows[api]) > offset + limit)
        data.update(changes[api])
        if data["has_more"] is None:
            del data["has_more"]
        raw = json.dumps({"code": 0, "data": data}).encode()
        return raw, 200, AT + timedelta(seconds=1)

    requests.update(grant=GRANT, transport=download, budget=lambda: None,
                    stored=[stored(START, Decimal("0")), stored(END)])
    return rows, changes, calls, requests


def run(example, start=START, **overrides):
    return inputs.verify_inputs(CODE, start, END, AT, **{**example[3], **overrides})


def test_exact_empty_and_two_actual_valuation_days_no_invented_zero_or_gap(example):
    result = run(example)
    assert result["dates"] == [str(START), str(END)] and result["nav_rows"] == 2
    assert result["accumulated_dividend_nulls"] == result["accumulated_dividend_explicit_zeros"] == 1
    assert result["dividend_rows"] == 0 and not result["has_more"]
    assert len(result["pages"]) == result["network_requests"] == 2
    assert result["received_at"] == (AT + timedelta(seconds=1)).isoformat()
    assert example[2][-1][1]["start_date"] == "20261215"
    assert example[2][-1][1]["end_date"] == "20261217"
    again = inputs.verify_inputs(CODE, START, END, AT + timedelta(minutes=2), **example[3])
    assert again == {**result, "network_requests": 0}
    assert len(example[2]) == 2
    assert run(example, grant=replace(GRANT, fingerprint="renewed"))["network_requests"] == 2


@pytest.mark.parametrize("api,meta,reason", [
    ("fund_div", {"has_more": None}, "PAGINATION_UNVERIFIED"),
    ("fund_div", {"has_more": True}, "DIVIDEND_NOT_EMPTY_OR_TRUNCATED"),
    ("fund_div", {"has_more": 0}, "PAGINATION_UNVERIFIED"),
    ("fund_nav", {"has_more": None}, "PAGINATION_UNVERIFIED"),
    ("fund_div", {"total_count": 3}, "TRUNCATED"),
    ("fund_div", {"total_count": 3, "total": 0}, "TOTAL_CHANGED"),
    ("fund_nav", {"total": 99}, "TRUNCATED"),
    ("fund_div", {"fields": ["ts_code"]}, "FIELD_MISSING"),
])
def test_missing_proof_cannot_be_replaced_by_empty_items(example, api, meta, reason):
    example[1][api].update(meta)
    with pytest.raises(SourceIssue, match=reason):
        run(example)


def test_populated_event_blocks_even_if_count_zero(example):
    example[0]["fund_div"].append(DIV)
    with pytest.raises(SourceIssue, match="DIVIDEND_EVENTS_PRESENT"):
        run(example)
    assert len(example[2]) == 1


@pytest.mark.parametrize("changes,reason", [
    ({"ts_code": "008888.SH"}, "WRONG_SHARE_OR_DAY"),
    ({"ann_date": None}, "NAV_PUBLICATION_UNVERIFIED"),
    ({"ann_date": "20261219"}, "NAV_PUBLICATION_UNVERIFIED"),
    ({"ann_date": "20261216"}, "NAV_PUBLICATION_UNVERIFIED"),
    ({"accum_div": "0.001"}, "ACCUMULATED_DIVIDEND_UNRESOLVED"),
    ({"accum_div": "0"}, "NAV_BASELINE_MISMATCH"),
    ({"unit_nav": "0"}, "INVALID_NAV"),
    ({"adj_nav": None}, "NAV_ADJUSTMENT_UNRESOLVED"),
    ({"adj_nav": "1.49"}, "NAV_ADJUSTMENT_UNRESOLVED"),
    ({"accum_nav": "1.51"}, "NAV_ADJUSTMENT_UNRESOLVED"),
    ({"unit_nav": "1.49", "adj_nav": "1.49", "accum_nav": "1.49"}, "NAV_BASELINE_MISMATCH"),
])
def test_conflicting_input_blocks(example, changes, reason):
    example[0]["fund_nav"][0].update(changes)
    with pytest.raises(SourceIssue, match=reason):
        run(example)


def test_skipped_date_must_match_storage(example):
    example[0]["fund_nav"].pop()
    with pytest.raises(SourceIssue, match="NAV_DATE_MISMATCH"):
        run(example)


@pytest.mark.parametrize("rows", [[], [END, START], [START, START], [START - timedelta(days=1)]])
def test_bad_stored_scope_before_any_request(example, rows):
    with pytest.raises(SourceIssue, match="NAV_BASELINE"):
        run(example, stored=[stored(d) for d in rows])
    assert not example[2]


def test_pagination_complete_and_separate_requests(example):
    days = [END - timedelta(days=i) for i in range(101)]
    example[0]["fund_nav"] = list(map(sample_nav, days))
    result = run(example, start=days[-1], stored=[stored(day) for day in reversed(days)])
    assert result["nav_rows"] == 101 and len(result["pages"]) == result["network_requests"] == 3
    assert [p["offset"] for api, p in example[2] if api == "fund_nav"] == ["0", "100"]


def test_grant_missing_api_blocks_before_fetch(example):
    with pytest.raises(SourceIssue, match="NO_PERMISSION"):
        run(example, grant=replace(GRANT, apis=frozenset(("fund_div",))))
    assert not example[2]


def test_cached_inputs_recheck_live_grant(example):
    run(example)
    denied = source.Transport(lambda: None, verify_grant=lambda _grant, api: api != "fund_nav")
    with pytest.raises(SourceIssue, match="GRANT_CHANGED"):
        run(example, transport=denied)
    assert denied.service is None


def test_may_not_stitch_old_partial_nav_with_fresh_page(example):
    real = example[3]["transport"]
    example[1]["fund_nav"]["has_more"] = True

    def stop_after_first(grant, api, params):
        if params["offset"] != "0":
            raise SourceIssue("INTERRUPTED")
        return real(grant, api, params)

    with pytest.raises(SourceIssue, match="INTERRUPTED"):
        run(example, transport=stop_after_first)
    with pytest.raises(SourceIssue, match="INCOMPLETE_NAV_PAGE_GROUP"):
        run(example)
    assert len(example[2]) == 2


def test_budget_and_storage_errors_propagate(example):
    def fail(*_):
        raise OSError("storage")

    with pytest.raises(OSError, match="storage"):
        run(example, budget=fail)
    assert not example[2]
