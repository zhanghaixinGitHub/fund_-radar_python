"""按实际除息日交叉核验，仅使用隔离目录和合成回执。"""

import json
from dataclasses import replace
from datetime import date, datetime, timedelta
from unittest.mock import Mock

import pytest
from app.services import fund_exposure_common as common
from app.services import fund_f03_nav_source as source
from app.services import simulation_dividend_days as days
from app.services.fund_f03_nav_source import Grant, SourceIssue, Transport

TODAY = datetime.fromisoformat("2026-12-18T11:00:00+08:00")
DAY = date(2026, 12, 17)
EARLY = date(2026, 11, 2)
GRANT = Grant(days.TS, frozenset({"fund_div"}), TODAY - timedelta(days=2), 200, 365, "sample")


def row(symbol="012345.OF", day=DAY, **overrides):
    return {"ts_code": symbol, "ex_date": day.strftime("%Y%m%d"), "ann_date": "20261030", **overrides}


def payload(*rows, more=False, **metadata):
    fields = source.FIELDS["fund_div"].split(",")
    data = dict(fields=fields, items=[[r.get(f) for f in fields] for r in rows], count=0, **metadata)
    if more is not None:
        data["has_more"] = more
    return json.dumps({"code": 0, "data": data}).encode()


@pytest.fixture
def fixture(tmp_path, monkeypatch, historical_tushare):
    clock = [TODAY]
    monkeypatch.setattr(source, "ROOT", tmp_path)
    monkeypatch.setattr(common, "ROOT", tmp_path)
    monkeypatch.setattr(days, "ROOT", tmp_path / "dividend-days")
    monkeypatch.setattr(days, "now", lambda: clock[0])
    monkeypatch.setattr(source, "now", lambda: clock[0])
    queries = []

    def execute(*raw, day=DAY, grant=GRANT, budget=lambda: None, at=None):
        batches = iter(raw)

        def fetch(g, api, params):
            assert api == "fund_div" and g == grant
            assert set(params) == {"ex_date", "limit", "offset"}
            assert params["ex_date"] == day.strftime("%Y%m%d")
            queries.append(params)
            return next(batches), 200, clock[0]

        return days.day_evidence(day, at or clock[0], grant=grant, transport=fetch, budget=budget)

    return execute, clock, queries


def test_explicit_terminal_page_and_whole_set_reuse(fixture):
    go, clock, queries = fixture
    first = go(payload(row("009999.OF"), more=True, total_count=3),
               payload(row("000001.SH"), row("000002.SZ"), total_count=3))
    assert [p["offset"] for p in queries] == ["0", "1"]
    assert first["symbols"] == ["000001.SH", "000002.SZ", "009999.OF"]
    assert first["count"] == 3 and first["status"] == "OK"
    assert first["network_requests"] == len(first["pages"]) == 2
    clock[0] += timedelta(hours=3)
    assert go() == {**first, "network_requests": 0}
    clock[0] += timedelta(days=1)
    changed = go(payload(row()))
    assert changed["network_requests"] == 1
    assert changed["proof_sha256"] != first["proof_sha256"]


def test_empty_is_never_negative_evidence_and_expires_next_day(fixture):
    go, clock, _ = fixture
    item = go(payload(), day=EARLY)
    assert item["status"] == "EMPTY" and item["count"] == 0 and not item["symbols"]
    assert go(day=EARLY)["network_requests"] == 0
    clock[0] += timedelta(days=1)
    assert go(payload(row(day=EARLY)), day=EARLY)["status"] == "OK"


def test_historic_positive_retention_and_grant_version(fixture):
    go, clock, queries = fixture
    grant = replace(GRANT, retention=5)
    page = payload(row(day=EARLY))
    first = go(page, grant=grant, day=EARLY)
    clock[0] += timedelta(days=2)
    assert go(grant=grant, day=EARLY)["proof_sha256"] == first["proof_sha256"]
    assert go(page, grant=replace(grant, fingerprint="rotated"), day=EARLY)["network_requests"] == 1
    clock[0] += timedelta(days=3)
    assert go(page, grant=grant, day=EARLY)["network_requests"] == 1
    assert len(queries) == 3


@pytest.mark.parametrize("item,reason", [
    (row("000001"), "WRONG_SHARE_OR_DAY"),
    (row("000001.us"), "WRONG_SHARE_OR_DAY"),
    (row("012345.OF "), "WRONG_SHARE_OR_DAY"),
    (row(day=EARLY), "WRONG_SHARE_OR_DAY"),
    (row(ann_date="20261219"), "DIVIDEND_PUBLICATION_UNVERIFIED"),
    (row(imp_anndate="20261632"), "DIVIDEND_PUBLICATION_UNVERIFIED"),
])
def test_malformed_identity_never_supports_exclusion(fixture, item, reason):
    go, _, _ = fixture
    with pytest.raises(SourceIssue, match=reason):
        go(payload(item))


@pytest.mark.parametrize("bad,reason", [
    ([payload(more=None)], "PAGINATION_UNVERIFIED"),
    ([payload(row(), more=1)], "PAGINATION_UNVERIFIED"),
    ([payload(more=True)], "TRUNCATED"),
    ([payload(row(), more=True), payload()], "TRUNCATED"),
    ([payload(row(), total_count=3)], "TRUNCATED"),
    ([payload(row(), total=1, total_count=3)], "TOTAL_CHANGED"),
    ([payload(row(), more=True), payload(row())], "TRUNCATED"),
    ([payload(row(), more=True), payload(row(), row("000001.SZ"))], "PAGINATION_UNVERIFIED"),
    ([b'{"code": -1, "msg": "token"}'], "DENIED"),
    ([b'[]'], "FORMAT_CHANGED"),
])
def test_failed_page_cannot_become_empty_or_mix_with_new_attempt(fixture, bad, reason):
    go, clock, _ = fixture
    with pytest.raises(SourceIssue, match=reason):
        go(*bad)
    clock[0] += timedelta(seconds=5)
    retry = go(payload(row("100001.OF")))
    assert retry["symbols"] == ["100001.OF"] and retry["network_requests"] == 1


@pytest.mark.parametrize("changes", [
    dict(source="OTHER"), dict(apis=frozenset({"fund_nav"})), dict(rate=0), dict(retention=0),
    dict(verified=TODAY + timedelta(seconds=1)), dict(fingerprint=""),
])
def test_grant_invalid_even_with_cached_results(fixture, changes):
    go, _, queries = fixture
    go(payload(row()))
    with pytest.raises(SourceIssue, match="NO_PERMISSION"):
        go(grant=replace(GRANT, **changes))
    assert len(queries) == 1


def test_renewal_guard_and_budget_cannot_be_swallowed(fixture):
    go, _, _ = fixture
    go(payload(row()))
    transport = Transport(lambda: None, verify_grant=Mock(return_value=False))
    with pytest.raises(SourceIssue, match="GRANT_CHANGED"):
        days.day_evidence(DAY, TODAY, grant=GRANT, transport=transport, budget=lambda: None)
    with pytest.raises(TimeoutError):
        go(budget=Mock(side_effect=TimeoutError()))


def test_no_future_or_naive_day(fixture):
    go, _, queries = fixture
    with pytest.raises(ValueError):
        go(day=TODAY.date() + timedelta(days=1))
    with pytest.raises(ValueError):
        go(at=TODAY.replace(tzinfo=None))
    assert not queries


def test_replay_rechecks_original_hash(fixture, tmp_path):
    go, _, queries = fixture
    go(payload(row()))
    raw = next((tmp_path / "raw").glob("*.json"))
    raw.write_bytes(b"{}")
    with pytest.raises(RuntimeError, match="NAV_RAW_CHANGED"):
        go()
    assert len(queries) == 1
