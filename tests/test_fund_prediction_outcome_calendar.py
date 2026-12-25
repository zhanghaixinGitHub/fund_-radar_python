from contextlib import nullcontext
from datetime import datetime
from types import SimpleNamespace

import pytest
from app.services import fund_prediction_outcome_calendar as service
from app.services.prediction_contract import fingerprint


def fixture(monkeypatch):
    from app.services import comprehensive_multi_prediction as multi

    review = {"horizon_id": "T5_V1"}
    source = {"data": {"fund_code": "019449", "as_of": "2026-10-23T01:00:00+08:00"}, "review": review}
    row = {"fund_code": "019449", "knowledge_cutoff": datetime.fromisoformat(source["data"]["as_of"]),
           "payload": source, "content_hash": fingerprint(source)}
    prediction = {"fundCode": "019449", "featureHash": row["content_hash"], "reviewHash": fingerprint(review),
                  "generatedAt": "2026-10-23T01:01:00+08:00", "horizonId": "T5_V1", "startDate": "2026-10-23",
                  "baseNavDate": "2026-10-22", "endDate": "2026-10-29", "calendarId": "OWN_JP",
                  "calendarHash": "calendar", "targetDefinitionId": "test",
                  "predictionPolicySnapshot": {"target_definition_id": "test"}}
    calendar = object()
    monkeypatch.setattr(multi, "review_calendar", lambda *a: calendar)
    monkeypatch.setattr(service, "target_dates", lambda *a, **kw: {k: prediction[k] for k in (
        "baseNavDate", "startDate", "endDate", "horizonId", "calendarId", "calendarHash", "targetDefinitionId")})
    return prediction, row, calendar


def test_uses_same_original_calendar_for_outcome_only(monkeypatch):
    prediction, row, calendar = fixture(monkeypatch)
    assert service.verified_calendar(prediction, row) is calendar
    assert service.restored_calendar({"generationMethod": "OLD_METHOD"}) is None


@pytest.mark.parametrize("field,value", [("fund_code", "000001"), ("content_hash", "wrong")])
def test_wrong_fund_or_hash_cannot_supply_calendar(monkeypatch, field, value):
    prediction, row, _ = fixture(monkeypatch)
    row[field] = value
    with pytest.raises(ValueError):
        service.verified_calendar(prediction, row)


def test_calendar_revision_cannot_change_original_target(monkeypatch):
    prediction, row, _ = fixture(monkeypatch)
    monkeypatch.setattr(service, "target_dates", lambda *a, **kw: {**prediction, "endDate": "2026-10-30"})
    with pytest.raises(ValueError, match="CALENDAR_CHANGED"):
        service.verified_calendar(prediction, row)


@pytest.mark.parametrize("change", [None, "snapshot", "revision", "source", "end_date"])
def test_008888_only_restore_hash_bound_annual_prefix(monkeypatch, change):
    from app.repositories import direction_1d as repo
    from app.services import prediction_features, trading_calendar

    prediction, row, _ = fixture(monkeypatch)
    years = trading_calendar.load_live_calendars()
    assert len(years) >= 2
    expected = fingerprint([x.content_hash for x in years[:-1]])
    prediction.update(fundCode="008888", calendarId="CN_FUND_SSE_ASSUMPTION_V1", calendarHash=expected)
    row.update(fund_code="008888")
    row["payload"]["data"].update(fund_code="008888", window=dict(
        calendar_version="different" if change == "snapshot" else expected))
    row["content_hash"] = prediction["featureHash"] = fingerprint(row["payload"])
    fund = dict(fund_code="008888", status="ACTIVE", source_code="registered", fund_name="芯片", fund_type="STOCK")

    def execute(sql, params=None):
        assert str(sql).startswith(("SET TRANSACTION READ ONLY", "SELECT enabled"))
        return SimpleNamespace(scalar_one_or_none=lambda: change != "source")

    connection = SimpleNamespace(execute=execute)
    monkeypatch.setattr(service, "get_engine", lambda: SimpleNamespace(connect=lambda: nullcontext(connection)))
    monkeypatch.setattr(repo, "profiles", lambda conn, codes: [fund] if codes == ["008888"] else [])
    monkeypatch.setattr(prediction_features, "read_fund_data", lambda *a: pytest.fail("不读写行情"))
    if change == "revision":
        changed = [SimpleNamespace(content_hash="revised", sessions=years[0].sessions,
                                   definition=years[0].definition), *years[1:]]
        monkeypatch.setattr(trading_calendar, "load_live_calendars", lambda: changed)
        monkeypatch.setattr(prediction_features, "load_live_calendars", lambda: changed)
    if change == "end_date":
        monkeypatch.setattr(service, "target_dates", lambda *a, **kw: dict(prediction, endDate="2026-10-30"))
    if change:
        with pytest.raises(ValueError, match="CALENDAR_CHANGED|FUND_UNAVAILABLE"):
            service.verified_calendar(prediction, row)
    else:
        calendar = service.verified_calendar(prediction, row)
        assert calendar.source_hash == expected and calendar.coverage_end == years[-2].definition.coverage_end
        assert calendar.sessions == tuple(day for year in years[:-1] for day in year.sessions)
