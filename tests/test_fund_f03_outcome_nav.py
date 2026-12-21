"""真实到期入口配合内存记录。所有数据库操作均替换，不读写正式预测、净值或历史成绩。"""

import json
from contextlib import nullcontext
from copy import deepcopy
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace

import pytest
from app.repositories.fund_sync import TUSHARE_SOURCE_CODE as TS
from app.services import fund_prediction_outcome_calendar as outcomes
from app.services import prediction_features as features
from app.services import prediction_generation as generation
from app.services.official_fund_nav import DBFUND_SOURCE_CODE as OFFICIAL
from app.services.prediction_contract import ValuationCalendar, fingerprint, legacy_policy

NOW = datetime(2026, 12, 15, 16, 30, tzinfo=UTC)
START, END = date(2026, 12, 14), date(2026, 12, 15)
CAL = ValuationCalendar("ORIGINAL", (START, END), START, END, "frozen")


def _nav(day, unit, source, **extra):
    return dict(nav_date=day, unit_nav=Decimal(unit), source_id=source, updated_at=NOW,
                accumulated_nav=Decimal("1.8"), **extra)


def _source(name):
    return dict(source_id=name, source_code=name, enabled=True, authorization_verified_at=NOW - timedelta(days=8),
                authorized_api_names=["fund_nav", "fund_div"] if name == TS else ["fund_nav"])


class Market:
    def __init__(self, code):
        self.code = code
        self.providers = {TS: _source(TS), OFFICIAL: _source(OFFICIAL)}
        self.state = dict(status="SUCCEEDED", message=None, dividends_verified_at=NOW)
        self.navs = {TS: [_nav(START, "1", TS), _nav(END, "1.1", TS)], OFFICIAL: []}
        self.dividends = []
        self.queries = []

    def one(self, connection, sql, **args):
        assert args["code"] == self.code
        if "FROM fund_share_class" in sql:
            return dict(fund_code=self.code, enabled=True, source_code=TS, source_id=TS)
        if "FROM fund_profile" in sql:
            return None
        assert "FROM simulation_market_refresh" in sql
        return self.state

    def rows(self, connection, sql, **args):
        if "FROM source_registry" in sql:
            assert args["registered"] == TS
            assert args["official"] == (OFFICIAL if self.code == "002112" else None)
            return list(self.providers.values())
        assert args["code"] == self.code
        if "FROM nav_daily" in sql:
            assert args["start"] == START and args["end"] == END and "LIMIT 3001" in sql
            self.queries.append(args["source"])
            return self.navs[args["source"]]
        assert "FROM fund_dividend" in sql and args["source"] == TS
        return self.dividends


def run(monkeypatch, market):
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return NOW.astimezone(tz)

    prediction = dict(fundCode=market.code, horizonId="T5_V1", startDate=str(START), endDate=str(END),
                      direction="UP", targetDefinitionId=legacy_policy()["target_definition_id"])
    original = deepcopy(prediction)
    checks, saved = [], []

    def insert(sql, params):
        assert "INSERT INTO prediction_outcome(" in str(sql)
        saved.append(json.loads(params["payload"]))
        return SimpleNamespace(rowcount=1)

    reader = SimpleNamespace(begin=lambda: nullcontext())
    tx = SimpleNamespace(execution_options=lambda **kw: nullcontext(reader))
    monkeypatch.setattr(features, "get_engine", lambda: SimpleNamespace(connect=lambda: tx))
    monkeypatch.setattr(features, "one", market.one)
    monkeypatch.setattr(features, "rows", market.rows)
    monkeypatch.setattr(features, "archive_fact", lambda *a: pytest.fail("禁止把到期管理人净值归入旧预测输入"))
    monkeypatch.setattr(outcomes, "restored_calendar", lambda prediction: CAL)
    monkeypatch.setattr(generation, "datetime", Clock)
    monkeypatch.setattr(generation, "get_engine", lambda: SimpleNamespace(
        connect=lambda: nullcontext(), begin=lambda: nullcontext(SimpleNamespace(execute=insert))))
    monkeypatch.setattr(generation, "rows", lambda *a, **k: [
        dict(prediction_id="fixture", payload=prediction, content_hash=fingerprint(prediction))
    ])
    monkeypatch.setattr(generation, "record_check", lambda *args: checks.append(args))
    result = generation.verify_outcomes()
    assert result["failed"] == 0 and len(checks) == 1 and prediction == original
    assert result["created"] == len(saved)
    return saved, checks[0]


def test_dbfund_only_or_mixed_dates_can_resolve(monkeypatch):
    market = Market("002112")
    market.navs[TS] = [_nav(START, "1", TS)]
    market.navs[OFFICIAL] = [_nav(END, "1.15", OFFICIAL)]
    saved, check = run(monkeypatch, market)
    assert check[1] == "SUCCEEDED" and Decimal(saved[0]["totalReturn"]) == Decimal("0.15")
    assert market.queries == [OFFICIAL, TS]
    market.navs[TS].clear()
    market.navs[OFFICIAL].insert(0, _nav(START, "1", OFFICIAL))
    saved, _ = run(monkeypatch, market)
    assert Decimal(saved[0]["totalReturn"]) == Decimal("0.15")


@pytest.mark.parametrize("field", ["unit_nav", "accumulated_nav"])
def test_dbfund_conflict_blocks_history_even_with_successful_status(monkeypatch, field):
    market = Market("002112")
    market.navs[OFFICIAL] = [_nav(END, "1.1", OFFICIAL)]
    market.navs[OFFICIAL][0][field] = Decimal("2.1")
    saved, check = run(monkeypatch, market)
    assert not saved and check[2]["code"] == "OUTCOME_NAV_CONFLICT"


@pytest.mark.parametrize("code", ["002112", "008888", "017437"])
@pytest.mark.parametrize("status", ["FAILED", "RUNNING", "DIVIDEND_CONFLICT", "NAV_CONFLICT", "OLD", "FUTURE"])
def test_failed_or_stale_market_cannot_create_history(monkeypatch, code, status):
    market = Market(code)
    if status == "OLD":
        market.state["dividends_verified_at"] = NOW - timedelta(days=2)
    elif status == "FUTURE":
        market.state["dividends_verified_at"] = NOW + timedelta(seconds=1)
    elif "CONFLICT" in status:
        market.state["message"] = status
    else:
        market.state["status"] = status
    saved, check = run(monkeypatch, market)
    assert not saved and check[1] == "PENDING_DATA"


@pytest.mark.parametrize("code", ["008888", "017437"])
def test_non_dbfund_only_uses_registered_provider_and_actual_dividend(monkeypatch, code):
    market = Market(code)
    market.navs[OFFICIAL] = [_nav(END, "9", OFFICIAL)]
    market.dividends = [dict(source_event_key="one", ex_date=END, nav_ex_date=END, implementation_ann_date=START,
                             updated_at=NOW, process_status="实施", cash_dividend=Decimal("0.02"))]
    saved, _ = run(monkeypatch, market)
    assert market.queries == [TS] and Decimal(saved[0]["totalReturn"]) == Decimal("0.12")


@pytest.mark.parametrize("invalid", ["revoked", "late_grant", "late_value", "late_announcement", "no_dividend"])
def test_unauthorized_or_late_version_not_used(monkeypatch, invalid):
    market = Market("002112")
    market.navs[TS].pop()
    market.navs[OFFICIAL] = [_nav(END, "1.1", OFFICIAL)]
    if invalid == "revoked":
        market.providers[OFFICIAL]["enabled"] = False
    elif invalid == "late_grant":
        market.providers[OFFICIAL]["authorization_verified_at"] = NOW + timedelta(seconds=1)
    elif invalid == "late_value":
        market.navs[OFFICIAL][0]["updated_at"] = NOW + timedelta(seconds=1)
    elif invalid == "late_announcement":
        market.navs[OFFICIAL][0]["ann_date"] = END + timedelta(days=2)
    else:
        market.providers[TS]["authorized_api_names"] = ["fund_nav"]
    saved, check = run(monkeypatch, market)
    assert not saved and check[1] == "PENDING_DATA"


def test_non_pilot_keeps_existing_reader(monkeypatch):
    def legacy(code, cutoff, *, start, legacy_calendar, verified_calendar):
        assert code == "012345" and start == START and verified_calendar == CAL
        return dict(calendar=CAL, navs=[_nav(START, "1", TS), _nav(END, "1.1", TS)],
                    dividends=[], dividendWatermark=NOW)

    monkeypatch.setattr(generation, "read_fund_data", legacy)
    assert run(monkeypatch, Market("012345"))[1][1] == "SUCCEEDED"
