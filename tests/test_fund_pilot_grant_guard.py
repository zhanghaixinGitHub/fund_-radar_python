"""只用替身检查目录采集的授权边界，不连接数据库或供应商。"""

from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock

import pytest
from app.integrations import fund_pilot_authorized as pilot
from sqlalchemy.exc import SQLAlchemyError

DAY = "2026-12-18"
STOCK = "688256.SH"


@pytest.fixture
def guarded(monkeypatch):
    settings = SimpleNamespace(
        tushare_token=SimpleNamespace(get_secret_value=lambda: "sample-only"), tushare_api_url=pilot.API
    )
    grant = Mock(
        return_value=dict(
            source_code=pilot.TUSHARE_SOURCE_CODE,
            enabled=True,
            license_scope=pilot.TUSHARE_SOURCE_LICENSE_SCOPE,
            authorized_api_names=["daily"],
            retention_days=365,
            rate_limit_per_minute=19,
            authorization_verified_at=datetime(2020, 1, 1, tzinfo=UTC),
        )
    )
    client = MagicMock()
    monkeypatch.setattr(pilot, "get_settings", lambda: settings)
    monkeypatch.setattr(pilot, "permission", grant)
    monkeypatch.setattr(pilot, "TushareFundClient", client)
    return grant, client


def test_daily_uses_current_rate_and_rechecks_after_revocation(guarded):
    grant, client = guarded
    query = client.return_value.__enter__.return_value._query
    query.return_value = [
        dict(ts_code=STOCK, trade_date="20261218", pct_chg=1, amount=2, vol=3),
        dict(ts_code="000001.SZ", trade_date="20261218", pct_chg=4, amount=5, vol=6),
    ]
    result = pilot.domestic_sample("daily", DAY, {STOCK})
    assert result["status"] == "SAMPLE" and [row["security"] for row in result["rows"]] == [STOCK]
    assert client.call_args.kwargs["request_rate_limit_per_minute"] == 19
    assert "sample-only" not in str(result)
    grant.return_value["enabled"] = False
    assert pilot.domestic_sample("daily", DAY, {STOCK})["status"] == "ACCESS_REQUIRED"
    query.assert_called_once_with(
        "daily", params={"trade_date": "20261218"}, fields="trade_date,ts_code,pct_chg,amount,vol"
    )
    client.assert_called_once()


@pytest.mark.parametrize("names", [["daily"], ["daily", "moneyflow"]])
def test_moneyflow_not_covered_by_current_license_even_with_token(guarded, names):
    grant, client = guarded
    grant.return_value["authorized_api_names"] = names
    result = pilot.domestic_sample("moneyflow", DAY, {STOCK})
    assert result == dict(
        url=pilot.API, api="moneyflow", params={"trade_date": "20261218"}, status="ACCESS_REQUIRED", rows=[]
    )
    client.assert_not_called()


@pytest.mark.parametrize(
    "invalid",
    [
        {"enabled": False},
        {"source_code": "other"},
        {"license_scope": "other"},
        {"authorized_api_names": []},
        {"authorized_api_names": "daily"},
        {"authorization_verified_at": None},
        {"authorization_verified_at": datetime(2020, 1, 1)},
        {"authorization_verified_at": datetime.max.replace(tzinfo=UTC)},
        {"retention_days": 0},
        {"rate_limit_per_minute": 0},
        {"rate_limit_per_minute": True},
    ],
)
def test_invalid_daily_grant_does_not_call_provider(guarded, invalid):
    grant, client = guarded
    grant.return_value.update(invalid)
    assert pilot.domestic_sample("daily", DAY, {STOCK})["status"] == "ACCESS_REQUIRED"
    client.assert_not_called()


@pytest.mark.parametrize("error", [SQLAlchemyError("unavailable"), ValueError("disabled")])
def test_unreadable_registry_fails_closed(guarded, error):
    grant, client = guarded
    grant.side_effect = error
    assert pilot.domestic_sample("daily", DAY, {STOCK})["status"] == "ACCESS_REQUIRED"
    client.assert_not_called()
