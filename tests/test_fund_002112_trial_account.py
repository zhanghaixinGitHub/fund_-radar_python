"""002112 准备及原工单重读，使用临时模拟账本和原件，不改真实账户。"""

import json
from copy import deepcopy
from datetime import datetime, timedelta
from decimal import Decimal
from hashlib import sha256
from types import SimpleNamespace

import pytest
from app.services import fund_002112_trial_account as account
from app.services import fund_008888_account as domestic
from app.services import fund_daily_evidence as evidence
from app.services import fund_ready_account as readers
from app.services import fund_ready_account_execution as execution
from app.services.direction_1d_protocol import digest
from app.services.fund_daily_scope import select_single_holding
from app.services.fund_f03_preparation import scope_of
from app.services.prediction_window_v2 import window

CODE = "002112"
NOW = datetime.fromisoformat("2026-12-19T00:45:00+08:00")


def _state(t=NOW):
    return dict(scope=[CODE], scope_hash=digest([CODE]), checked_at=t.isoformat(), owner_user_id="owner",
                scope_selection=select_single_holding(CODE, [CODE]), supplement_run_id="job", window=window(t),
                research_runtime={"enabled": True})


def _row():
    fees = [("PURCHASE", 0, None, "0"), ("REDEEM", 0, 6, ".015"), ("REDEEM", 7, 29, ".005"),
            ("REDEEM", 30, None, "0")]
    return dict(snapshot=dict(fundCode=CODE, shares="3", frozenShares="1", availableShares="2", navDate=[2026, 12, 18],
                              openingDate=[2026, 11, 3], unitNav="1.25"), updated_at=NOW, issue=None,
                funding=dict(id=1), plans=[dict(id=1)], preference="SHORT", rule=None,
                orders=[dict(fund_code=CODE, side="BUY"), dict(fund_code=CODE, side="SELL", shares="1")],
                fees=[dict(fee_type=t, min_days=low, max_days=high, rate=rate) for t, low, high, rate in fees])


def _inspect(row, at=NOW):
    return account._inspect(row, digest([CODE, row["snapshot"], row["updated_at"]]), at)


@pytest.mark.parametrize("key", ["orders", "plans", "fees", "funding", "rule", "preference"])
def test_financial_changes_invalidate_proof_but_clock_does_not(key):
    row = _row()
    first = _inspect(row)
    assert first == _inspect(row, NOW + timedelta(minutes=1))
    assert first["fee_schedule_matches"] and not first["pending"]
    assert first["pending_buy"] == first["pending_sell"] == 1 and first["available"]
    row[key] = None if row[key] else {"changed": True}
    assert first["version"] != _inspect(row)["version"]


def test_fees_frozen_and_stale_versions():
    row = _row()
    row["fees"][2]["rate"] = "0"
    row["snapshot"]["availableShares"] = "3"
    assert set(_inspect(row, NOW - timedelta(seconds=1))["pending"]) == {
        "FEE_SCHEDULE_REVIEW", "FROZEN_REVIEW", "POSITION_REVIEW"}
    with pytest.raises(ValueError, match="POSITION_CHANGED"):
        account._inspect(row, "wrong", NOW)
    row["orders"][0]["fund_code"] = "008888"
    with pytest.raises(ValueError, match="ORDER"):
        _inspect(row)


def test_only_bound_owner_and_positive_position(monkeypatch):
    monkeypatch.setattr(account, "_owner", lambda scope: "owner")
    monkeypatch.setattr(account, "core_engine", lambda: pytest.fail("no account access"))

    def empty(owner, code):
        assert owner == "owner" and code == CODE
        return {}

    monkeypatch.setattr(account, "_holdings", empty)
    with pytest.raises(ValueError, match="BINDING"):
        account.review("other", scope_of(_state()), NOW)
    skipped = account.review("owner", scope_of(_state()), NOW)
    assert not skipped["positive"] and not skipped["execution_approved"]


def test_overlap_requires_same_report_period_and_preserves_unknowns(monkeypatch):
    rows = {CODE: ("2026-09-30", "10"), "fund-A": ("2026-09-30", "8"), "fund-B": ("2026-06-30", "4"),
            "fund-C": ("2026-09-30", None)}

    def exposure(code, at):
        end, weight = rows[code]
        return dict(reports={code: dict(endDate=end)}, watch=[dict(security="A", combined_pct=weight)])

    monkeypatch.setattr(account, "exposure", exposure)
    first = account._overlap(rows, NOW)
    assert first["others"] == 3 and first["no_weights"] == 2 and first["known_matches"] == 1
    assert first["primary_coverage_pct"] == "10" and "fund-" not in json.dumps(first)
    rows["fund-B"] = ("2026-09-30", "4")
    assert first["version"] != account._overlap(rows, NOW)["version"]


def test_market_alignment_cannot_use_future_verification(monkeypatch):
    row = _row()
    nav = SimpleNamespace(nav_date=(NOW - timedelta(days=1)).date(), unit_nav=Decimal("1.25"), revision="sample")
    market = SimpleNamespace(fund_code=CODE, supported=True, navs=[nav], dividend_coverage=None, dividends=[],
                             dividends_verified_at=NOW, refresh_status="SUCCEEDED", source="sample")
    monkeypatch.setattr(account, "read_market", lambda *args, **kwargs: market)
    item = _inspect(row)
    account._market(item, row["snapshot"], NOW)
    assert not item["pending"] and item["dividends"]["settlement_only"] and item["dividends"]["verified"]
    market.dividends_verified_at = NOW + timedelta(seconds=1)
    nav.unit_nav += Decimal(".01")
    account._market(item, row["snapshot"], NOW)
    assert set(item["pending"]) == {"NAV_REVIEW", "DIVIDEND_REVIEW"}


def test_baseline_requires_same_raw_original_and_never_rewrites_legacy_packet(tmp_path, monkeypatch):
    monkeypatch.setattr(evidence, "PYTHON_ROOT", tmp_path)
    directory = tmp_path / ".local-runs"
    directory.mkdir()
    source, pinned = dict(report={}, documents=[]), {}
    for name in account._BASELINE:
        body = "002112 C 样例，未向外请求 " + name
        raw = dict(art_code=name, notice_title=name, notice_date="2026-12-15 00:00:00", notice_content=body,
                   security=[dict(stock=CODE)])
        data = json.dumps(dict(data=raw, success=1)).encode()
        path = directory / f"{name}.json"
        path.write_bytes(data)
        pinned[name] = sha256(data).hexdigest()
        source["documents"].append(dict(raw_path=str(path), raw_sha256=pinned[name], codes=[CODE],
                                        kind="REPORT" if name == "report" else "ANNOUNCEMENT",
                                        id=name, title=name, body=body, body_hash=digest(body), body_scope="FULL_TEXT",
                                        url="https://example.org/" + name, published_date="2026-12-15",
                                        available_at="2026-12-16T00:15:00+08:00"))
    monkeypatch.setattr(account, "_BASELINE", pinned)
    monkeypatch.setattr(account, "read", lambda path: source)
    checked = account._materials(NOW)
    assert all(x["source_hash"] == x["body_hash"] for x in checked["documents"])
    assert all("source_hash" not in x for x in source["documents"])
    with pytest.raises(ValueError, match="COMPREHENSIVE_SOURCE_INVALID"):
        account._materials(NOW - timedelta(days=4))
    first = source["documents"][0]
    first.update(body="replacement", body_hash=digest("replacement"))
    with pytest.raises(ValueError, match="ORIGINAL"):
        account._materials(NOW)


def test_history_only_records_exceptions_does_not_change_account():
    class Reader:
        def execute(self, statement, params):
            assert params["fund"] == CODE and params["owner"] == "owner"
            assert "WHERE fund_code=:fund" in str(statement)
            assert not any(k in str(statement) for k in ("UPDATE", "DELETE", "INSERT"))
            if "recorded_on" in str(statement):
                results = [{"status": "MISSED", "n": 2}, {"status": "SKIPPED", "n": 1}]
            else:
                day = NOW.date() + timedelta(days=2)
                results = [dict(scheduled_date=day, execution_date=day, already_recorded=False)]
            return SimpleNamespace(mappings=lambda: results)

    item = _inspect(_row())
    account._history(item, Reader(), "owner", NOW)
    assert item["review"] == ["HISTORICAL_PLAN_EXCEPTIONS"] and not item["pending"]
    assert item["orders"]["missed"] == 2 and item["orders"]["skipped"] == 1
    assert item["orders"]["next_plan"] == "2026-12-21"


def test_template_and_binding_start_on_original_cutoff(monkeypatch, tmp_path):
    old = _state(NOW - timedelta(days=1))
    assert domestic.template(old, CODE) == {}
    assert set(domestic.template(_state(), CODE)["trade_review"]["checks"]) == set(domestic.CONDITIONS)
    reader = readers.AccountReaders(tmp_path, clock=lambda: NOW)
    monkeypatch.setattr(readers, "_holdings", lambda owner, code: {code: dict(version="v")})
    monkeypatch.setattr(account, "bind", lambda *args: pytest.fail("old cycle must not rebind"))
    scope = scope_of(old)
    assert reader._execution_holdings(scope, "owner", datetime.fromisoformat(scope.cutoff)) == {CODE: dict(version="v")}


@pytest.fixture
def ready(monkeypatch, tmp_path):
    monkeypatch.setattr(execution, "PROJECT", tmp_path)
    monkeypatch.setattr(evidence, "PYTHON_ROOT", tmp_path)
    monkeypatch.setattr(execution, "assert_daily_budget", lambda *args: None)
    monkeypatch.setattr(readers, "_owner", lambda scope: "owner")
    held = {CODE: dict(shares="1", version=digest("version"), pending=[])}
    monkeypatch.setattr(readers, "_holdings", lambda owner, code: deepcopy(held) if code == CODE else pytest.fail())
    monkeypatch.setattr(account, "bind", lambda owner, items, at: (items, {}))
    directory = tmp_path / ".local-runs" / "daily-prediction-20261219-fund-002112"
    state = _state()
    task = dict(fund_code=CODE, field="advice_conditions", required_date="2026-12-19")
    execution.save(directory / "run.json", state)
    execution.save(directory / "supplement-catalog.json", dict(job_id="job", window=state["window"], tasks=[task]))
    source = directory / "sample.txt"
    source.write_bytes(b"test-only channel 002112 C")
    sha = sha256(source.read_bytes()).hexdigest()
    ref = dict(fund_code=CODE, share_class="C", channel="样例渠道", received_at=NOW.isoformat(),
               raw_path=str(source), raw_sha256=sha, url="https://example.org/002112",
               published_at=scope_of(state).cutoff)
    receipt = dict(identity=execution.identity(state), reviewed_by="tester", fund_code=CODE,
                   items=[dict(task, status="REVIEW_REQUIRED")], **domestic.template(state, CODE))
    review = receipt["trade_review"]
    review.update(summary="仅限测试", public_sources=[ref], channel="样例渠道", submit=True)
    for key, row in review["checks"].items():
        row.update(source_ref=sha, result="样例" + key, checked_at=NOW.isoformat())
    reader = readers.AccountReaders(directory, clock=lambda: NOW)
    monkeypatch.setattr(readers, "AccountReaders", lambda directory: reader)
    return reader, state, receipt, held


def test_current_conditions_readback_and_changed_ledger_or_source(ready):
    reader, state, receipt, held = ready
    scope = scope_of(state)
    saved = domestic.prepare(reader.directory, state, receipt)
    assert "trade_review" not in saved
    path = reader.directory / "supplement-funds" / (CODE + ".json")
    record = dict(job_id="job", window=state["window"], items=saved["items"])
    execution.save(path, record)
    first = reader.account_reader(scope)
    assert first["trade_conditions"]["fund_code"] == CODE and "positions" not in first
    assert "shares" not in json.dumps(first)
    reader.clock = lambda: NOW + timedelta(minutes=1)
    assert reader.account_reader(scope)["business_version"] == first["business_version"]
    held[CODE]["version"] = digest("changed")
    assert "advice_ledger" in reader.account_reader(scope)["pending"]
    record["items"][0]["public_sources"][0]["url"] = "https://example.org/changed"
    execution.save(path, record, replace=True)
    with pytest.raises(ValueError, match="SOURCE_BINDING"):
        reader.account_reader(scope)


@pytest.mark.parametrize("issue", ["funding", "code", "channel", "class", "proof", *domestic.CONDITIONS])
def test_no_new_proof_with_unverified_conditions(ready, issue):
    reader, state, receipt, held = ready
    review = receipt["trade_review"]
    if issue == "funding":
        held[CODE]["pending"] = ["FUNDING_REVIEW"]
    elif issue == "code":
        review["checks"]["limits"]["fund_code"] = "008888"
    elif issue == "channel":
        review["public_sources"][0]["channel"] = "另一渠道"
    elif issue == "class":
        review["public_sources"][0]["share_class"] = "A"
    elif issue == "proof":
        review["checks"]["redemption"]["source_ref"] = "missing"
    else:
        review["checks"][issue]["result"] = ""
    with pytest.raises(ValueError):
        domestic.prepare(reader.directory, state, receipt)
    assert not (reader.directory / "worker-evidence").exists()
