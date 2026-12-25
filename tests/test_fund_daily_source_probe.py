import json
from types import SimpleNamespace

import httpx
import pytest
from app.commands import fund_daily_source_probe as probe
from pydantic import SecretStr

DAY = probe.SAMPLE_DAY
DAILY = probe.CASES[0]
NAV = next(c for c in probe.CASES if c.api == "fund_nav")
ONE = [DAILY.code, DAY, 10, 11, -9.09]
TOKEN = "never-save-the-test-token"


def body(*rows, case=DAILY):
    return {"code": 0, "data": {"fields": case.fields.split(","), "items": list(rows), "has_more": False}}


def exercise(monkeypatch, handler, *, live=True, url=probe.API, **changes):
    settings = SimpleNamespace(tushare_api_url=url, tushare_token=SecretStr(TOKEN))
    registry = {"enabled": True, "verified": "2026-12-16", "apis": ["daily", "daily_basic", "extra"], "rate": 200}
    return probe.run(registry | changes, settings, live=live, transport=httpx.MockTransport(handler))


@pytest.mark.parametrize("kwargs", [
    {"live": False}, {"enabled": False}, {"verified": None}, {"apis": ["extra"]},
    {"url": "https://example.org"}, {"rate": None}, {"rate": 0},
])
def test_no_implicit_probe_or_unapproved_host(monkeypatch, kwargs):
    report = exercise(monkeypatch, lambda request: pytest.fail("unexpected call"), **kwargs)
    assert report["apis_tested"] == 0
    assert TOKEN not in json.dumps(report)


def test_registration_only_narrows_fixed_scope(monkeypatch):
    queried = []

    def handler(request):
        query = json.loads(request.content)
        queried.append(query["api_name"])
        assert query["token"] == TOKEN
        assert request.url.host == "api.tushare.pro"
        return httpx.Response(200, json=body(ONE))

    result = exercise(monkeypatch, handler, apis=["daily", "extra"])
    assert queried == ["daily"]
    assert result["apis_with_sample"] == ["daily"]
    assert TOKEN not in json.dumps(result)
    assert result["checks"][0]["has_exact_publication_time"] is False
    assert "items" not in json.dumps(result)


@pytest.mark.parametrize(("value", "status"), [
    (body(), "EMPTY"), (body(ONE), "SAMPLE"), (body(["bad", *ONE[1:]]), "WRONG_CODE"),
    (body([ONE[0], "20261214", *ONE[2:]]), "WRONG_DATE"),
    (body([*ONE[:2], "NaN", *ONE[3:]]), "FIELD_MISSING"),
    (body([*ONE[:2], True, *ONE[3:]]), "FIELD_MISSING"),
    (body(ONE, ONE), "OUTSIDE_SAMPLE"), (body(ONE[:-1]), "FORMAT_CHANGED"),
    ({"code": 0, "data": {"has_more": True}}, "TRUNCATED"),
    ({"code": 0, "data": None}, "FORMAT_CHANGED"),
    ({"code": -1, "msg": "无权限"}, "ACCESS_REQUIRED"),
    ({"code": -1, "msg": "每分钟访问次数"}, "RATE_LIMITED"),
])
def test_no_false_coverage(value, status):
    assert probe.assess(DAILY, value)["status"] == status


def test_duplicates_and_announcement_day():
    row = [NAV.code, "20261214", DAY, 1.1, 1.2]
    result = probe.assess(NAV, body(row, case=NAV))
    assert result["announcement_dates"] == ["2026-12-15"]
    assert result["dates"] == ["2026-12-14"]
    assert probe.assess(NAV, body(row, row, case=NAV))["status"] == "DUPLICATE"


@pytest.mark.parametrize(("response", "status"), [
    (httpx.Response(429), "RATE_LIMITED"), (httpx.Response(403), "HTTP_DENIED"),
    (httpx.Response(200, json={"code": -1, "msg": "invalid token " + TOKEN}), "AUTH_FAILED"),
])
def test_stop_after_rejection(monkeypatch, response, status):
    monkeypatch.setattr(probe, "CASES", (DAILY, DAILY))
    result = exercise(monkeypatch, lambda request: response)
    assert [r["status"] for r in result["checks"][:2]] == [status, "STOPPED_AFTER_REJECTION"]
    assert TOKEN not in json.dumps(result)


def test_no_redirect_or_oversized_body(monkeypatch):
    monkeypatch.setattr(probe, "CASES", (DAILY, DAILY))
    replies = iter((httpx.Response(307, headers={"Location": "https://example.org"}),
                    httpx.Response(200, content=b"x" * (probe.LIMIT_BYTES + 1))))
    result = exercise(monkeypatch, lambda request: next(replies))
    assert [r["status"] for r in result["checks"][:2]] == ["HTTP_ERROR", "RESPONSE_LIMIT"]


def test_budget_after_rate_wait(monkeypatch):
    calls = []
    monkeypatch.setattr(probe.tushare_access, "reserve_free", lambda *args: calls.append(args))
    monkeypatch.setattr(probe.time, "monotonic", lambda: len(calls))
    assert probe._query(None, TOKEN, DAILY, 1, 1)["status"] == "BUDGET_REACHED"
    assert len(calls) == 1


def test_create_report_once(tmp_path):
    path = tmp_path / "probe.json"
    probe.save_report({"value": 0}, path)
    with pytest.raises(FileExistsError):
        probe.save_report({"value": 1}, path)
    assert json.loads(path.read_bytes()) == {"value": 0}
