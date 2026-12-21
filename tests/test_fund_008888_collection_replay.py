"""用隔离的两次签收和两份原始响应检验补件回放，禁止向真实资料目录写入。"""

import json
from datetime import datetime, timedelta
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace

import pytest
from app.services import fund_008888_collection_replay as view
from app.services.direction_1d_protocol import digest

CODE = view.CODE
CUTOFF = datetime.fromisoformat("2026-12-19T00:30:00+08:00")
ARMED = CUTOFF + timedelta(minutes=1, seconds=49)
DATE = "2026-12-18"


def at(minutes):
    return (ARMED + timedelta(minutes=minutes)).isoformat()


@pytest.fixture
def case(tmp_path, monkeypatch):
    directory = tmp_path / ".local-runs" / view.single_run_name(CUTOFF, CODE)
    proof = directory / "worker-evidence" / CODE / "derived/index-difference.json"
    state = dict(scope=[CODE], scope_hash=digest([CODE]), checked_at=at(100), owner_user_id="fixture",
                 scope_selection=dict(policy="SINGLE_HOLDING", fund_code=CODE), supplement_run_id="job",
                 window=dict(window_open_at=CUTOFF.isoformat(), deadline_at=at(300)))
    binding = view.identity(state)
    quality = dict(binding_hash=digest(binding), fund_code=CODE, day=binding["day"], planned_at=CUTOFF.isoformat(),
                   armed_at=at(0), deadline_at=at(120), dispatch_audit=dict(current=dict(thread_matched=True)))
    roster = dict(symbols=[f"{j:06d}.SZ" for j in range(11)])
    selected = [*roster["symbols"], *view.INDICES]
    old = [f"{j:06d}.SZ" for j in range(100, 165)]
    report = dict(status="SCOPE_REPLAY_PASSED", fund_code=CODE, share_class="C",
                  original=dict(directory=directory.name, cutoff=CUTOFF.isoformat(), items=115),
                  replay=dict(frozen_roster_version=digest(roster), close_required_dates=dict.fromkeys(selected, DATE),
                              items=50), historical_observation_only=dict(symbols=old, symbols_sha256=digest(old),
                                                                          source_and_company_list_sha256=view.HISTORICAL))
    tasks = [dict(fund_code=CODE, field="CLOSE:" + symbol, required_date=DATE, information_cutoff=CUTOFF.isoformat())
             for symbol in [*selected, *old]]
    tasks.extend(dict(fund_code=CODE, field=name) for name in ["analysis_breadth", "advice_rating",
                                                               *(f"topic_{i}" for i in range(34))])
    control = dict(identity=binding, events=[], accepted_receipts={})
    versions = {"worker-receipts": [], "supplement-funds": []}
    raw = b'{"verified":true}'
    for start in (2, 60):
        dispatch = dict(sequence=len(control["events"]) + 1, assignment_id=str(start), worker="test",
                        dispatched_at=at(start), deadline_at=at(120), run_dir=str(directory))
        items = [dict(t, status="ACCESS_REQUIRED") for t in tasks]
        for row in items:
            if row["field"] in (view.FIELD, "advice_rating"):
                status = "NEW_VERIFIED" if start == 60 else "REVIEW_REQUIRED"
                if row["field"] == view.FIELD:
                    status = "MISMATCH"
                row.update(status=status, attempted_at=at(start + 10), observations={"source": "test"},
                           evidence_ref=str(proof), evidence_sha256=sha256(raw).hexdigest())
        receipt = dict(items=items, reviewed_by="test", identity=binding, dispatch=dispatch, fund_code=CODE)
        token = view.receipt_id(receipt)
        ledger = dict(items=items, fund_code=CODE, job_id="job", window=state["window"], day=binding["day"])
        versions["worker-receipts"].insert(0, receipt)
        versions["supplement-funds"].insert(0, ledger)
        report["original"]["ledger_digest"] = digest(ledger)
        details = dict(assignment_id=str(start), receipt_id=token, fund_code=CODE)
        control["events"].extend([dict(action="DISPATCH", at=at(start), fund_code=CODE, **dispatch),
                                  dict(action="MERGE", at=at(start + 11), **details),
                                  dict(action="ACCEPT", at=at(start + 12), **details)])
        control["accepted_receipts"][token] = dict(accepted_at=at(start + 12), assignment_id=str(start), worker="test")
    files = {"run.json": state, "execution-quality.json": quality, "008888-scope-replay.json": report,
             "commander.json": control,
             "supplement-catalog.json": dict(job_id="job", window=state["window"], tasks=tasks)}
    prices = {}
    for name, received, close, amount in [("first", at(-400), 12953.14, 79024503.464),
                                          ("second", at(4), 12953.1409, 79024503.46406)]:
        data = dict(has_more=False, fields=list(view.prices.FIELDS),
                    items=[[view.INDEX, "20261218", close, 12932.8406, 0.157, amount]])
        body = json.dumps(dict(code=0, data=data)).encode()
        key = sha256(body).hexdigest()
        prices[name] = dict(**view.prices.request(view.INDEX, DATE), file=f"raw/{key}.json",
                            sha256=key, received_at=received, expires_at=at(500))
        prices[key] = body
    files["008888-first-run-audit.json"] = dict(close=dict(receipts={view.INDEX: "first"}),
                                                 precision=[dict(at=at(4), receipt="second")])
    files[proof.name] = dict(status="MISMATCH", provider=view.prices.URL, checked=at(11), values=[
        dict(received_at=prices[k]["received_at"], sha256=prices[k]["sha256"],
             file=str(view.prices.path_for(prices[k]["sha256"]))) for k in ("first", "second")])
    monkeypatch.setattr(view, "PROJECT", tmp_path)
    monkeypatch.setattr(view, "read", lambda path: files[path.name])
    monkeypatch.setattr(view, "_roster", lambda cutoff: roster if cutoff == CUTOFF else {})
    monkeypatch.setattr(view, "_versions", lambda path, name: versions[name])
    monkeypatch.setattr(view, "original_bytes", lambda path: raw)
    monkeypatch.setattr(view.prices, "receipt", prices.__getitem__)
    monkeypatch.setattr(view.prices, "original_bytes", lambda path: prices[Path(path).stem])
    return SimpleNamespace(directory=directory, files=files, control=control, report=report, prices=prices)


def test_only_previously_accepted_evidence_and_current_rules_separate(case):
    result = view.replay(case.directory)
    assert result["as_of"] == at(30) and result["armed_at"] == at(0) and result["accepted_at"] == at(14)
    assert result["scope"] == dict(total=50, close=14, other=36, historical_excluded=65)
    assert result["counts"] == dict(verified=0, pending=2, missing=48)
    assert result["current_rules"]["close_counts"] == dict(verified=1, pending=0, missing=13)
    precision = result["current_rules"]["precision"]
    assert precision["historical_rule"] == "VERSION_CHANGED"
    assert precision["selected_sha256"] == case.prices["first"]["sha256"]
    assert precision["fields"]["close"] == {"original": "12953.14", "observed": "12953.1409"}
    assert result["full_history"]["changed_fields"] == ["advice_rating"]
    assert result["full_history"]["counts"]["verified"] == 1
    assert not result["accepted"] and not case.directory.exists()


def test_no_credit_until_accept_and_no_retroactive_verification(case):
    early = view.replay(case.directory, minutes=13)
    assert early["counts"]["missing"] == 50 and not early["receipt_id"]
    assert early["current_rules"]["precision"]["status"] == "NOT_AVAILABLE"
    assert view.replay(case.directory, minutes=71)["counts"]["verified"] == 0
    assert view.replay(case.directory, minutes=72)["counts"]["verified"] == 1
    assert view.replay(case.directory, minutes=None)["full_history"]["changed_fields"] == []


@pytest.mark.parametrize("changed", ["day", "price", "arrival", "after_cutoff"])
def test_changed_or_late_price_never_qualifies(case, changed):
    if changed == "price":
        case.prices[case.prices["first"]["sha256"]] = b"modified"
    elif changed == "day":
        case.prices["second"]["params"]["trade_date"] = "20261217"
    elif changed == "arrival":
        case.prices["second"]["received_at"] = at(40)
    else:
        case.prices["first"]["received_at"] = at(1)
    result = view.replay(case.directory)
    assert result["current_rules"]["precision"]["status"] == "UNVERIFIED"
    assert result["current_rules"]["counts"] == result["counts"]


@pytest.mark.parametrize("change", ["scope", "handoff", "ledger", "clock"])
def test_reject_cross_batch_or_tampered_versions(case, change):
    if change == "scope":
        case.report["replay"]["frozen_roster_version"] = "other"
    elif change == "handoff":
        case.control["events"][1]["assignment_id"] = "other"
    elif change == "ledger":
        case.report["original"]["ledger_digest"] = "other"
    else:
        case.files["execution-quality.json"]["armed_at"] = at(6)
    with pytest.raises(ValueError, match="COLLECTION_REPLAY_"):
        view.replay(case.directory)
