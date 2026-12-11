import json
from datetime import datetime
from types import SimpleNamespace

import pytest
from app.commands import fund_prediction_followthrough as followthrough
from app.services import fund_daily_runtime as runtime
from app.services import fund_daily_scope as selection
from app.services.fund_daily_prediction import DailyPredictionRun
from app.services.fund_exposure_common import read
from app.services.fund_materials_store import versioned_save


def holdings(count):
    return {f"{number:06}": {"marketValue": str(number % 7)} for number in range(1, count + 1)}


def test_rank_only_positive_share_scope_and_sort_ties():
    positions = holdings(13)
    chosen = selection.rank_holdings(positions, list(positions))
    assert chosen["eligible_count"] == 13
    assert selection.selected_codes(chosen) == [
        "000006", "000013", "000005", "000012", "000004", "000011", "000003", "000010", "000002", "000009",
    ]
    assert selection.selected_codes(selection.rank_holdings(holdings(3), list(holdings(3)))) == [
        "000003", "000002", "000001",
    ]
    assert selection.selected_codes(selection.rank_holdings({}, [])) == []
    with pytest.raises(ValueError, match="CHANGED_WHILE_RANKING"):
        selection.rank_holdings(positions, list(positions)[1:])
    positions["000013"]["marketValue"] = None
    with pytest.raises(ValueError, match="MARKET_VALUE_UNAVAILABLE"):
        selection.rank_holdings(positions, list(positions))


def test_daily_initialization_and_guard_use_only_pinned_top_holdings(tmp_path, monkeypatch):
    directory = tmp_path / ".local-runs" / "daily-prediction-20261127"
    binding = directory.parent / "automation-owner"
    binding.mkdir(parents=True)
    (binding / "account.json").write_text(json.dumps({"owner_user_id": "test-owner"}), encoding="utf-8")
    monkeypatch.setattr(runtime, "PROJECT", tmp_path)
    monkeypatch.setattr(runtime, "now", lambda: datetime.fromisoformat("2026-11-27T00:30:00+08:00"))
    monkeypatch.setattr("app.services.fund_daily_prediction_v2.adoption", lambda: True)
    monkeypatch.setattr(runtime, "window", lambda at: {"target_nav_date": "2026-11-30"})
    records = []
    monkeypatch.setattr(followthrough, "saved_records", lambda owner, codes, *args: records.append(codes) or [])
    positions = holdings(13)
    current = list(positions)
    monkeypatch.setattr(followthrough, "owner_scope", lambda *args: current)
    selected = []

    def rank(owner, codes):
        result = selection.rank_holdings(positions, codes)
        selected.append(result)
        return result

    monkeypatch.setattr(selection, "select_top_holdings", rank)
    backend = object.__new__(runtime.LocalDailyBackend)
    backend.directory, backend.core = directory, tmp_path
    backend.settings = SimpleNamespace(core_service_base_url="http://local")
    backend.top_holdings = True
    backend.get = lambda url: {}
    backend.save_profiles = lambda codes: {code: {} for code in codes}
    backend.supplements = lambda *args: None
    market_refreshes = []
    backend.refresh_scheduled_market = lambda codes: market_refreshes.append(list(codes)) or {"status": "SUCCEEDED"}
    monkeypatch.setattr("app.services.fund_daily_profiles.reset_fund_checklists", lambda *args: None)
    monkeypatch.setattr("app.services.fund_daily_commander.initialize_material_ledger", lambda *args: None)
    state = DailyPredictionRun(directory, backend).advance(initialize_only=True)
    assert market_refreshes == [state["scope"]]
    assert state["scheduled_market_refresh"] == {"status": "SUCCEEDED"}
    assert state["scope_selection"] == selected[0] == read(directory / "run.json")["scope_selection"]
    assert state["scope"] == records[0] == selection.selected_codes(selected[0])

    positions["000001"]["marketValue"] = "100000"
    backend.top_holdings = False
    assert backend.context()[2] == state["scope"] and len(selected) == 1

    def verify_command(command, **kwargs):
        actual = [command[i + 1] for i, arg in enumerate(command) if arg == "--fund-code"]
        assert actual == state["scope"]
        versioned_save(directory / "guard.json", {"scope": actual})
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(runtime.subprocess, "run", verify_command)
    assert backend.guard(directory / "guard.json", None)["scope"] == state["scope"]
    current.remove(state["scope"][0])
    with pytest.raises(ValueError, match="TOP_HOLDINGS_POSITION_CLOSED"):
        backend.context()


def test_top_holdings_defers_owner_wide_history_without_hiding_scope(tmp_path, monkeypatch):
    monkeypatch.setattr("app.services.fund_daily_outcomes.reconcile", lambda *a, **k: pytest.fail("wide write"))
    monkeypatch.setattr("app.services.prediction_natural_month.reconcile_due_endpoints", lambda backend: {})
    backend = object.__new__(runtime.LocalDailyBackend)
    backend.directory, backend.scope = tmp_path, ["000001"]
    backend.scope_selection = {"policy": selection.TOP_HOLDINGS}
    assert backend.one_day_outcomes()["status"] == "DEFERRED_OWNER_WIDE"
    assert read(tmp_path / "one-day-outcomes.json")["scope"] == backend.scope
    assert backend.one_day_outcome_status() is None


@pytest.mark.parametrize("held", [True, False])
def test_daily_single_holding_never_falls_back_to_other_funds(tmp_path, monkeypatch, held):
    at = datetime.fromisoformat("2026-12-04T00:30:00+08:00")
    code = "008888"
    directory = tmp_path / ".local-runs" / selection.single_run_name(at, code)
    binding = directory.parent / "automation-owner"
    binding.mkdir(parents=True)
    (binding / "account.json").write_text(json.dumps({"owner_user_id": "owner"}), encoding="utf-8")
    monkeypatch.setattr(runtime, "PROJECT", tmp_path)
    monkeypatch.setattr(runtime, "now", lambda: at)
    monkeypatch.setattr("app.services.fund_daily_prediction.assert_daily_budget", lambda *args: None)
    monkeypatch.setattr("app.services.fund_daily_prediction_v2.adoption", lambda: True)
    monkeypatch.setattr(runtime, "window", lambda clock: {"target_nav_date": "2026-12-04"})
    expected = [code] if held else []
    positions = ["000001", *expected]
    monkeypatch.setattr(followthrough, "owner_scope", lambda *args: positions)

    def check_scoped_read(owner, codes, *args):
        assert codes == expected
        return []

    monkeypatch.setattr(followthrough, "saved_records", check_scoped_read)
    backend = object.__new__(runtime.LocalDailyBackend)
    backend.directory, backend.core = directory, tmp_path
    backend.settings = SimpleNamespace(core_service_base_url="http://local")
    backend.get = lambda url: {}
    backend.save_profiles = lambda codes: {code: {} for code in codes}
    backend.supplements = lambda *args: None
    market_refreshes = []
    backend.refresh_scheduled_market = lambda codes: market_refreshes.append(list(codes)) or {"status": "SUCCEEDED"}
    monkeypatch.setattr("app.services.fund_daily_profiles.reset_fund_checklists", lambda *args: None)
    monkeypatch.setattr("app.services.fund_daily_commander.initialize_material_ledger", lambda *args: None)
    with pytest.raises(ValueError, match="SINGLE_HOLDING_INITIALIZATION_REQUIRED"):
        backend.context()
    backend.single_fund = code
    state = DailyPredictionRun(directory, backend).advance(initialize_only=True)
    assert market_refreshes == ([expected] if expected else [])
    assert state["scope"] == expected
    assert state["status"] == ("READY_FOR_DISPATCH" if held else "NO_POSITIVE_POSITION")
    backend.single_fund = None
    assert backend.context()[2] == expected
    positions[:] = ["000001"] if held else ["000001", code]
    with pytest.raises(ValueError, match="SINGLE_HOLDING_SCOPE_CHANGED"):
        backend.context()
