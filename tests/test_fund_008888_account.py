"""仅在独立小目录复验 008888 的账本、交易条件、重读及缺证拒绝。"""

from copy import deepcopy
from datetime import datetime, timedelta
from hashlib import sha256
from pathlib import Path

import pytest
from app.services import fund_008888_account as chip
from app.services import fund_daily_evidence as evidence
from app.services import fund_ready_account as readers
from app.services import fund_ready_account_execution as trade
from app.services.direction_1d_protocol import digest
from app.services.fund_daily_scope import select_single_holding
from app.services.fund_f03_preparation import scope_of
from app.services.prediction_window_v2 import window

CODE = "008888"
NOW = datetime.fromisoformat("2026-12-18T00:40:00+08:00")


def _row():
    return dict(snapshot=dict(fundCode=CODE, shares="10", navDate=[2026, 12, 17]), updated_at=NOW, issue=None,
                funding={"id": 1}, preference="BALANCED", plans=[dict(id=1)], rule=None,
                orders=[dict(fund_code=CODE, side="BUY", amount="100"), dict(fund_code=CODE, side="SELL", shares="1")],
                fees=[dict(fee_type=t, min_days=low, max_days=high, rate=rate) for t, low, high, rate in
                      [("PURCHASE", 0, None, "0"), ("REDEEM", 0, 6, "0.015"), ("REDEEM", 7, None, "0")]])


@pytest.mark.parametrize("key", ["funding", "orders", "plans", "rule", "preference", "fees"])
def test_business_snapshot_covers_live_inputs_but_excludes_clock(key):
    row = _row()
    token = digest([CODE, row["snapshot"], NOW])
    first = chip._inspect(row, token, NOW)
    assert first == chip._inspect(row, token, NOW + timedelta(minutes=1))
    assert first["pending"] == [] and first["pending_buy"] == first["pending_sell"] == 1
    assert first["fee_schedule_matches"] and first["nav_date"] == "2026-12-17"
    row[key] = [] if row[key] is not None else dict(changed=True)
    assert chip._inspect(row, token, NOW)["version"] != first["version"]
    with pytest.raises(ValueError, match="POSITION_CHANGED"):
        chip._inspect(row, "stale", NOW)


def test_changed_funding_cannot_mix_two_account_versions():
    funding = dict(status="ACTIVE", confirmed_at=NOW.isoformat(), payload={"revision": 2})
    row = dict(_row(), funding=funding)
    proof = dict(status="REUSED_VERIFIED", observations=dict(funding_version=digest(funding["payload"]),
                                                            confirmed_at=NOW.isoformat()))
    assert chip._funding_matches(row, proof)
    assert not chip._funding_matches(row, dict(proof, status="ACCESS_REQUIRED"))
    for patch in [dict(payload={}), dict(status="CANCELLED"), dict(confirmed_at=(NOW - timedelta(days=1)).isoformat())]:
        assert not chip._funding_matches(dict(row, funding=dict(funding, **patch)), proof)


def test_position_dated_in_future_needs_recheck():
    row = _row()
    result = chip._inspect(row, digest([CODE, row["snapshot"], NOW]), NOW - timedelta(seconds=1))
    assert "POSITION_REVIEW" in result["pending"]


def test_position_skip_and_invalid_frozen_quantity(monkeypatch):
    monkeypatch.setattr(chip, "core_engine", lambda: pytest.fail("unexpected database"))
    assert chip.bind("unused", {}, NOW)[1]["positive"] is False
    row = _row()
    row["orders"][1]["shares"] = "11"
    with pytest.raises(ValueError, match="FROZEN"):
        chip._inspect(row, digest([CODE, row["snapshot"], NOW]), NOW)


@pytest.fixture
def ready(tmp_path, monkeypatch):
    monkeypatch.setattr(trade, "PROJECT", tmp_path)
    monkeypatch.setattr(evidence, "PYTHON_ROOT", tmp_path)
    monkeypatch.setattr(trade, "assert_daily_budget", lambda *args: None)
    held = {CODE: dict(shares="1", version=digest("holding")), "002112": dict(shares="1", version=digest("other"))}
    monkeypatch.setattr(readers, "_owner", lambda scope: "owner")
    monkeypatch.setattr(readers, "_holdings", lambda *a: deepcopy(held))
    monkeypatch.setattr(chip, "bind", lambda owner, holdings, at: (holdings, {}))
    monkeypatch.setattr(trade, "exposure", lambda *a: {"watch": [dict(security="A", combined_pct="12")]})
    folder = tmp_path / ".local-runs" / "daily-prediction-20261218-fund-008888"
    picked = dict(scope=[CODE], scope_hash=digest([CODE]), checked_at=NOW.isoformat(), owner_user_id="owner",
                  scope_selection=select_single_holding(CODE, [CODE]), supplement_run_id="job", window=window(NOW),
                  research_runtime={"enabled": True})
    task = dict(fund_code=CODE, field="advice_conditions", required_date="2026-12-18")
    catalog = dict(job_id="job", window=picked["window"], tasks=[task])
    trade.save(folder / "run.json", picked)
    trade.save(folder / "supplement-catalog.json", catalog)
    original = folder / "source.txt"
    original.write_bytes(b"sample trade details for 008888 C")
    sha = sha256(original.read_bytes()).hexdigest()
    ref = dict(fund_code=CODE, share_class="C", channel="样例渠道", received_at=NOW.isoformat(),
               raw_path=str(original), raw_sha256=sha,
               url="https://example.org/008888", published_at=scope_of(picked).cutoff)
    receipt = dict(identity=trade.identity(picked), reviewed_by="reviewer", fund_code=CODE,
                   items=[dict(task, status="REVIEW_REQUIRED")], **chip.template(picked, CODE))
    details = receipt["trade_review"]
    details.update(summary="样例完成核对", public_sources=[ref], channel="样例渠道", submit=True)
    for name, row in details["checks"].items():
        row.update(source_ref=sha, result="样例" + name, checked_at=NOW.isoformat())
    reader = readers.AccountReaders(folder, clock=lambda: NOW)
    monkeypatch.setattr(readers, "AccountReaders", lambda directory: reader)
    return reader, picked, receipt, held


@pytest.mark.parametrize("issue", ["FUNDING_REVIEW", "FEE_SCHEDULE_REVIEW", "POSITION_REVIEW"])
def test_invalid_ledger_refuses_signature_and_readback(ready, issue):
    reader, state, receipt, held = ready
    held[CODE]["pending"] = [issue]
    with pytest.raises(ValueError, match="INCOMPLETE"):
        chip.prepare(reader.directory, state, receipt)
    assert issue in reader.account_reader(scope_of(state))["pending"]


def test_reviewed_order_roundtrip_and_real_change(ready):
    reader, state, receipt, held = ready
    scope = scope_of(state)
    assert not chip.template(state, "017437")
    assert not chip.template(dict(state, research_runtime=None), CODE)
    result = chip.prepare(reader.directory, state, receipt)
    assert receipt["items"][0]["status"] == "REVIEW_REQUIRED" and "trade_review" not in result
    assert chip.prepare(reader.directory, state, receipt) == result
    path = reader.directory / "supplement-funds" / "008888.json"
    record = dict(job_id="job", window=state["window"], items=result["items"])
    trade.save(path, record)
    first = reader.account_reader(scope)
    assert first["trade_conditions"]["verified"] and len(first["positions"]) == 2
    reader.clock = lambda: NOW + timedelta(minutes=1)
    again = reader.account_reader(scope)
    assert first["advice_as_of"] != again["advice_as_of"] and first["business_version"] == again["business_version"]
    held[CODE]["version"] = digest("changed")
    assert "advice_conditions" in reader.account_reader(scope)["pending"]
    record["items"][0]["public_sources"][0]["url"] = "https://example.org/changed"
    trade.save(path, record, replace=True)
    with pytest.raises(ValueError, match="SOURCE_BINDING"):
        reader.account_reader(scope)


def test_existing_proof_is_read_even_if_ordinary_windows_path_misses_it(ready, monkeypatch):
    reader, state, receipt, _ = ready
    first = chip.prepare(reader.directory, state, receipt)
    target = Path(first["items"][0]["evidence_ref"])
    exists = Path.exists
    monkeypatch.setattr(Path, "exists", lambda p: False if p == target else exists(p))
    assert chip.prepare(reader.directory, state, receipt) == first


@pytest.mark.parametrize("collision", ["same", "different", "missing"])
def test_simultaneous_proof_publish_requires_identical_bytes(ready, monkeypatch, collision):
    reader, state, receipt, _ = ready
    save = trade.save

    def publish(path, proof, **kwargs):
        if collision != "missing":
            save(path, proof if collision == "same" else {"changed": True}, **kwargs)
        raise FileExistsError

    monkeypatch.setattr(trade, "save", publish)
    if collision == "same":
        assert chip.prepare(reader.directory, state, receipt)["items"][0]["status"] == "NEW_VERIFIED"
    elif collision == "different":
        with pytest.raises(ValueError, match="PROOF_READBACK"):
            chip.prepare(reader.directory, state, receipt)
    else:
        with pytest.raises(FileExistsError):
            chip.prepare(reader.directory, state, receipt)


@pytest.mark.parametrize("key", list(chip.CONDITIONS))
def test_empty_term_cannot_be_signed(ready, key):
    reader, state, receipt, _ = ready
    review = receipt["trade_review"]
    review["submit"] = False
    assert chip.prepare(reader.directory, state, receipt) is receipt
    review["submit"] = True
    review["checks"][key]["result"] = ""
    with pytest.raises(ValueError, match="INCOMPLETE"):
        chip.prepare(reader.directory, state, receipt)
    assert not (reader.directory / "worker-evidence").exists()


@pytest.mark.parametrize("bad", ["source_ref", "fund_code", "wrong_channel", "wrong_share", "late", "after_check",
                                 "duplicate", "source_channel", "missing_receipt", "wrong_receipt",
                                 "before_publication"])
def test_wrong_terms_never_enter_ledger(ready, bad):
    reader, state, receipt, _ = ready
    info = receipt["trade_review"]
    source = info["public_sources"][0]
    row = info["checks"]["fees"]
    if bad == "source_channel":
        source["channel"] = "另外的渠道"
    elif bad == "duplicate":
        info["public_sources"].append(dict(source, channel="另外的渠道"))
    elif bad == "missing_receipt":
        del source["received_at"]
    elif bad == "before_publication":
        source["received_at"] = (NOW - timedelta(days=1)).isoformat()
    elif bad == "wrong_receipt":
        source["received_at"] = (NOW + timedelta(seconds=1)).isoformat()
    elif bad == "source_ref":
        row["source_ref"] = digest("unrelated")
    elif bad == "wrong_channel":
        row["channel"] = "其他"
    elif bad == "fund_code":
        source["fund_code"] = "002112"
    elif bad == "wrong_share":
        source["share_class"] = "A"
    elif bad == "late":
        row["checked_at"] = (NOW + timedelta(minutes=5)).isoformat()
    else:
        source["available_at"] = (NOW + timedelta(minutes=5)).isoformat()
    with pytest.raises(ValueError):
        chip.prepare(reader.directory, state, receipt)
    assert not (reader.directory / "worker-evidence").exists()
