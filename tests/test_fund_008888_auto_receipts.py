"""自动签收必须经原清单、合并和最终验收，保留当前批次身份和发表边界。"""

from copy import deepcopy
from datetime import datetime, timedelta
from pathlib import Path

import pytest
from app.services import fund_008888_auto_account as account
from app.services import fund_008888_auto_receipts as auto
from app.services import fund_008888_auto_research as research
from app.services import fund_daily_budget as budget
from app.services import fund_daily_guard as guard
from app.services import fund_daily_profiles as profiles
from app.services.direction_1d_protocol import digest
from app.services.fund_daily_supplements import task_key
from app.services.fund_exposure_common import read, save

CODE = "008888"
DAY = "2026-12-22"
AT = datetime.fromisoformat(DAY + "T00:34:00+08:00")
LIMIT = AT + timedelta(minutes=26)


def _setup(folder, monkeypatch):
    monkeypatch.setattr(auto, "check_storage", lambda: None)
    monkeypatch.setattr(auto, "now", lambda: AT)
    monkeypatch.setattr(auto, "PROJECT", folder.parent / "03-python")
    monkeypatch.setattr(budget, "assert_daily_budget", lambda *args: None)
    monkeypatch.setattr(guard, "collection_deadline", lambda *args: LIMIT)
    monkeypatch.setattr(profiles, "read_checklist_profile", lambda *args: {})
    monkeypatch.setattr(profiles, "save_fund_receipts_checklist", lambda *args: None)
    window = dict(base_nav_date=DAY, target_nav_date="2026-12-23", status="OPEN",
                  window_open_at=DAY + "T00:00:00+08:00", deadline_at="2026-12-23T00:00:00+08:00",
                  generation_policy="CN_NAV_NEXT_VALUATION_MIDNIGHT_V1")
    selection = dict(policy="SINGLE_HOLDING", fund_code=CODE, ranked=[dict(fund_code=CODE)])
    state = dict(scope=[CODE], scope_hash=digest([CODE]), owner_user_id="demo", scope_selection=selection,
                 research_runtime=True, f03_preparation={"active": True}, status="READY_FOR_DISPATCH",
                 checked_at=AT.isoformat(), supplement_run_id="task", window=window)
    save(folder / "run.json", state, share_materials=False)
    tasks = [dict(fund_code=CODE, field=field, required_date=None if field == "outcome_nav" else DAY,
                  next_source="待核", timing="current")
             for field in ("advice_ledger", "advice_conditions", "outcome_nav", "advice_rating")]
    save(folder / "supplement-catalog.json", dict(tasks=tasks, job_id="task", window=window), share_materials=False)
    items = [dict(task, status=auto.WAIT, attempted_at="") for task in tasks]
    ledger = dict(items=items, day=DAY, job_id="task", window=window, fund_code=CODE)
    save(folder / "supplement-funds/008888.json", ledger, share_materials=False)
    save(folder / "source-rechecks.json", ledger, share_materials=False)
    available = dict(advice_ledger="NEW_VERIFIED", advice_conditions="REVIEW_REQUIRED")

    def collect(directory, run, requested, *, guard):
        guard()
        return {task_key(t): dict(status=available[t["field"]], observations=dict(revision=1),
                                  attempted_source="账本", summary="核对结果", next_source="复核")
                for t in requested if t["field"] in available}
    monkeypatch.setattr(account, "collect", collect)
    return state, available


def _read(folder):
    return read(folder / "supplement-funds/008888.json")["items"]


def test_changed_portfolio_stops_before_looking_for_a_new_proof(tmp_path, monkeypatch):
    state, _ = _setup(tmp_path, monkeypatch)
    source = account.collect
    version = "before"

    def collect(*args, **kwargs):
        result = source(*args, **kwargs)
        for row in result.values():
            row["observations"]["account_version"] = version
        return result

    monkeypatch.setattr(account, "collect", collect)
    auto.publish(tmp_path, state)
    rows = _read(tmp_path)
    assert auto.audit(tmp_path, state, rows)["verified"] == 1
    version = "after"
    with pytest.raises(ValueError, match="^DAILY_AUTO_ACCOUNT_CHANGED$"):
        auto.audit(tmp_path, state, rows)
    assert _read(tmp_path) == rows


def test_publish_preserves_state_and_followups_are_independent(tmp_path, monkeypatch):
    state, available = _setup(tmp_path, monkeypatch)
    assert auto.publish(tmp_path, state) == dict(total=4, verified=1, pending=1, unattempted=2)
    assert state["status"] == "READY_FOR_DISPATCH" and read(tmp_path / "run.json") == state
    prior = _read(tmp_path)
    assert auto.publish(tmp_path, state) is None
    assert auto.audit(tmp_path, state, prior)["verified"] == 1
    available["outcome_nav"] = "NEW_VERIFIED"
    assert auto.publish(tmp_path, state, dependent=True)["unattempted"] == 1
    available["advice_rating"] = "NEW_VERIFIED"
    assert auto.publish(tmp_path, state, dependent=True)["unattempted"] == 0
    rows = _read(tmp_path)
    assert rows[:2] == prior[:2] and auto.audit(tmp_path, state, rows)["verified"] == 3
    assert auto.publish(tmp_path, state, dependent=True) is None
    assert read(tmp_path / "supplement-execution.json")["pending_item_count"] == 1


def test_dependent_items_share_a_single_account_read_but_keep_individual_proofs(tmp_path, monkeypatch):
    state, available = _setup(tmp_path, monkeypatch)
    auto.publish(tmp_path, state)
    available.update(outcome_nav="REVIEW_REQUIRED", advice_rating="NEW_VERIFIED")
    calls, collect = [], account.collect

    def record(directory, run, tasks, *, guard):
        calls.append([task["field"] for task in tasks])
        return collect(directory, run, tasks, guard=guard)

    monkeypatch.setattr(account, "collect", record)
    assert auto.publish(tmp_path, state, dependent=True)["unattempted"] == 0
    assert calls == [["outcome_nav", "advice_rating"]]
    observed = _read(tmp_path)
    assert observed[2]["evidence_ref"] != observed[3]["evidence_ref"]
    assert auto.audit(tmp_path, state, observed)["verified"] == 2


@pytest.mark.parametrize("case", ["owner", "batch", "pending", "hash", "file", "duplicate", "removed",
                                 "marker", "unbound", "catalog", "time", "replay", "stale"])
def test_modified_inputs_do_not_pass(tmp_path, monkeypatch, case):
    state, available = _setup(tmp_path, monkeypatch)
    auto.publish(tmp_path, state)
    rows = _read(tmp_path)
    if case == "owner":
        state["owner_user_id"] = "other"
    if case == "batch":
        state["supplement_run_id"] = "other"
    if case == "pending":
        rows[1]["status"] = "NEW_VERIFIED"
    if case == "hash":
        rows[0]["observations"]["revision"] = 2
    if case == "file":
        Path(rows[0]["evidence_ref"]).write_text("{}", encoding="utf-8")
    if case == "duplicate":
        rows.append(rows[0])
    if case == "removed":
        rows.pop()
    if case == "marker":
        state.pop(auto.MARKER)
    if case == "unbound":
        rows[-1]["auto_receipt"] = auto.VERSION
    if case == "catalog":
        p = tmp_path / "supplement-catalog.json"
        catalog = read(p)
        catalog["tasks"][0]["verification"] = "替换核对条件"
        save(p, catalog, replace=True, share_materials=False)
    if case == "time":
        state["checked_at"] = (AT - timedelta(seconds=1)).isoformat()
    if case == "replay":
        available.pop("advice_ledger")
    if case == "stale":
        rows[1].pop("auto_receipt")
    with pytest.raises(ValueError, match="DAILY_AUTO"):
        auto.audit(tmp_path, state, rows)


@pytest.mark.parametrize("case", ["closed", "other", "historical", "no_deadline", "deadline", "assignment"])
def test_no_work_outside_active_scope(tmp_path, monkeypatch, case):
    state, _ = _setup(tmp_path, monkeypatch)
    if case == "closed":
        state["status"] = "CLOSED"
    if case == "other":
        state["scope"] = ["017437"]
    if case == "historical":
        state["checked_at"] = "2026-12-21T00:34:00+08:00"
    if case in {"deadline", "no_deadline"}:
        monkeypatch.setattr(guard, "collection_deadline", lambda *args: AT if case == "deadline" else None)
    if case == "assignment":
        (tmp_path / "commander.json").write_text("{}", encoding="utf-8")
    assert auto.publish(tmp_path, state) is None and auto.MARKER not in state
    assert all(r["status"] == auto.WAIT for r in _read(tmp_path))


def test_guard_stops_later_groups_without_making_receipts(tmp_path, monkeypatch):
    state, _ = _setup(tmp_path, monkeypatch)
    tasks = read(tmp_path / "supplement-catalog.json")["tasks"]
    calls = []
    original = auto._collect

    def collect(group, *args, **kwargs):
        calls.append(group)
        return original(group, *args, **kwargs)

    monkeypatch.setattr(auto, "_collect", collect)
    previous = {task_key(t): t for t in _read(tmp_path)}
    assert not auto.stage(tmp_path, state, tasks, previous, source=tmp_path, clock=lambda: LIMIT if calls else AT,
                          guard=lambda: None, deadline=LIMIT)
    assert calls == ["quotes"] and auto.MARKER not in state


def test_verified_requires_new_evidence_for_change(tmp_path, monkeypatch):
    state, _ = _setup(tmp_path, monkeypatch)
    auto.publish(tmp_path, state)
    rows = _read(tmp_path)
    at = (AT + timedelta(minutes=1)).isoformat()
    state["checked_at"] = at
    replaced = deepcopy(rows)
    replaced[1].pop("auto_receipt")
    replaced[1].update(attempted_at=at, evidence_ref=str(tmp_path / "independent.json"))
    assert auto.audit(tmp_path, state, replaced)["verified"] == 1
    replaced[0].pop("auto_receipt")
    replaced[0].update(attempted_at=at, evidence_ref=str(tmp_path / "other.json"))
    with pytest.raises(ValueError, match="STALE_REPLACEMENT"):
        auto.audit(tmp_path, state, replaced)


def test_breadth_keeps_unverified_out_and_splits_direct_exposure():
    holdings = dict(as_of="2026-09-30", target="159995", target_fund_pct=90, basis="DISCLOSED_ONLY",
                    watch=[dict(security=str(i), direct_pct=1, etf_pct=2, combined_pct=2.8) for i in range(10)])
    quotes = {(CODE, f"CLOSE:{i}", DAY): dict(status="NEW_VERIFIED" if i < 3 else "REVIEW_REQUIRED",
                                               evidence_sha256=digest(i), observations=dict(quote=dict(
                                                   date=DAY, symbol=str(i), previous_close=10, close=amount)))
              for i, amount in enumerate((12, 10, 9, 15))}
    info = research.breadth(holdings, quotes, DAY)
    assert (info["up"], info["flat"], info["down"], info["missing"]) == (1, 1, 1, 7)
    assert info["direct_pp"] == "0.100000" and info["via_etf_pp"] == "0.180000"
    holdings["watch"][0]["combined_pct"] = 13
    with pytest.raises(ValueError, match="HOLDING_WEIGHT"):
        research.breadth(holdings, quotes, DAY)


def test_template_can_be_submitted_only_with_an_actual_new_proof(tmp_path, monkeypatch):
    from app.services.fund_daily_handoff import check_attempts

    state, _ = _setup(tmp_path, monkeypatch)
    auto.publish(tmp_path, state)
    template = _read(tmp_path)
    order = {"dispatched_at": (AT + timedelta(seconds=1)).isoformat()}
    binding = auto.identity(state)
    with pytest.raises(ValueError, match="NO_ATTEMPTS"):
        check_attempts(tmp_path, CODE, binding, order, template)
    new = template[1]
    new["attempted_at"] = state["checked_at"] = (AT + timedelta(minutes=1)).isoformat()
    auto.accept_replacements(tmp_path, state, template)
    assert new["auto_receipt"] == auto.VERSION
    with pytest.raises(ValueError, match="ROW_CHANGED"):
        auto.audit(tmp_path, state, template)
    path = tmp_path / "worker-evidence/008888/independent.json"
    payload = {"current": "updated"}
    save(path, payload, share_materials=False)
    new.update(observations=payload, evidence_ref=str(path), evidence_sha256=auto.sha256(path.read_bytes()).hexdigest())
    auto.accept_replacements(tmp_path, state, template)
    assert "auto_receipt" not in new
    check_attempts(tmp_path, CODE, binding, order, template)
    assert auto.audit(tmp_path, state, template)["pending"] == 1


def test_real_initialization_prints_new_counts_and_preserves_run_status(tmp_path, monkeypatch, capsys):
    import json

    from app.commands import fund_daily_prediction as cli

    state, _ = _setup(tmp_path, monkeypatch)
    cli._auto_receipts(tmp_path, state)
    summary = json.loads(capsys.readouterr().out)
    assert summary["status"] == "READY_FOR_DISPATCH"
    assert summary["supplements"]["counts"] == {"NEW_VERIFIED": 1, "REVIEW_REQUIRED": 1, "NOT_ATTEMPTED": 2}
    assert summary["supplements"]["item_count"] == 4


def test_change_during_check_does_not_replace_the_ledger(tmp_path, monkeypatch):
    state, _ = _setup(tmp_path, monkeypatch)
    collect = account.collect

    def changed(*args, **kwargs):
        value = collect(*args, **kwargs)
        save(tmp_path / "run.json", dict(state, status="CLOSED"), replace=True, share_materials=False)
        return value

    monkeypatch.setattr(account, "collect", changed)
    with pytest.raises(ValueError, match="RACE"):
        auto.publish(tmp_path, state)
    assert read(tmp_path / "run.json")["status"] == "CLOSED"
    assert all(r["status"] == auto.WAIT for r in _read(tmp_path))


def test_access_denied_single_source_cannot_count_as_complete(monkeypatch, tmp_path):
    state, _ = _setup(tmp_path, monkeypatch)
    tasks = read(tmp_path / "supplement-catalog.json")["tasks"]
    key = task_key(tasks[0])
    value = dict(status="REUSED_VERIFIED", attempted_source="目录", next_source="核原文",
                 summary="目录不能代替原件", observations={"evidence_eligible": False})
    with pytest.raises(ValueError, match="DIRECTORY"):
        auto._rows(tmp_path, "account", auto._binding(state, tasks), tasks, {key: value},
                   datetime.fromisoformat(auto.scope_of(state).cutoff), AT, write=True)
