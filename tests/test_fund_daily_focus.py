"""短查询只读，不能覆写业务回执或用同数量的旧摘要掩盖变化。"""

import json
from datetime import datetime, timedelta

import pytest
from app.commands.fund_daily_focus import main
from app.services import fund_daily_focus as view
from app.services.direction_1d_protocol import digest
from app.services.fund_daily_commander import identity
from app.services.fund_daily_scope import select_single_holding, single_run_name
from app.services.fund_exposure_common import read
from app.services.fund_materials_store import versioned_save

AT = datetime.fromisoformat("2026-12-19T07:10:00+08:00")
CODE = "008888"


@pytest.fixture
def case(tmp_path, monkeypatch):
    monkeypatch.setattr("app.services.fund_materials_store.PROJECT", tmp_path)
    monkeypatch.setattr(view, "PROJECT", tmp_path)
    monkeypatch.setattr(view, "now", lambda: AT)
    monkeypatch.setenv("CODEX_THREAD_ID", "scheduled")
    monkeypatch.setattr(view, "summary", lambda _, **kw: {"status": "OPEN", "stop_new_work": False})

    def build(code=CODE):
        root = tmp_path / ".local-runs"
        directory = root / single_run_name(AT, code)
        state = {"scope": [code], "scope_selection": select_single_holding(code, [code]),
                 "owner_user_id": "private", "checked_at": AT.isoformat(), "supplement_run_id": "job",
                 "scope_hash": digest([code]), "window": {"window_open_at": AT.isoformat(),
                                                         "deadline_at": (AT + timedelta(hours=1)).isoformat()}}
        binding = identity(state)
        versioned_save(directory / "run.json", state)
        ticket = {"day": binding["day"], "run_dir": str(directory), "fund_code": code, "enabled": True,
                  "identity": binding, "thread_id": "scheduled", "armed_at": AT.isoformat()}
        versioned_save(root / "daily-recovery/funds" / code / "armed.json", ticket)
        versioned_save(root / "daily-recovery/funds" / code / "active-session.json", ticket)
        versioned_save(directory / "commander-next.json",
                       {"identity": binding, "funds": [{"fund_code": code, "action": "RETURN_TO_WORKER"}]})
        tasks = [{"fund_code": code, "field": f"CLOSE:{n}", "required_date": "2026-12-18"} for n in range(13)]
        base = {"job_id": "job", "window": state["window"]}
        versioned_save(directory / "supplement-catalog.json", {**base, "tasks": tasks})
        rows = [{**task, "status": "REVIEW_REQUIRED", "summary": "原件" * 5000, "next_source": "token=private",
                 "evidence_ref": str(directory / "raw.json")} for task in tasks]
        rows[-1]["status"] = "NEW_VERIFIED"
        versioned_save(directory / "supplement-funds" / f"{code}.json",
                       {**base, "day": binding["day"], "fund_code": code, "items": rows})
        return directory

    return build


@pytest.mark.parametrize("code,hour", [("002112", "00:30"), ("008888", "00:30"), ("017437", "07:00")])
def test_bounded_read_only(case, code, hour, capsys):
    path = case(code)
    before = {p: p.stat().st_mtime_ns for p in path.rglob("*")}
    args = ["--run-dir", str(path), "--fund-code", code]
    assert main(args) == 0
    overview = json.loads(capsys.readouterr().out)
    assert overview["gap_groups"] == {"CLOSE": 12} and hour in overview["cutoff"]
    assert overview["last_commander"]["action"] == "RETURN_TO_WORKER"
    assert view.focus(path, code, if_version=overview["version"])["unchanged"]
    gaps = view.focus(path, code, section="gaps", if_version=overview["version"])
    assert len(gaps["gaps"]) == gaps["next_offset"] == 10
    assert len(view.focus(path, code, section="gaps", offset=10)["gaps"]) == 2
    assert main([*args, "--field", "CLOSE:0"]) == 0
    detail = capsys.readouterr().out
    assert len(detail.encode()) < 4096 and "private" not in detail and "raw.json" in detail
    assert {p: p.stat().st_mtime_ns for p in path.rglob("*")} == before


@pytest.mark.parametrize("field", ["analysis_operations", "rating_risk"])
def test_remaining_check_is_only_exposed_for_active_local_review(case, monkeypatch, field):
    path = case()
    guard = dict(status="OPEN", stop_new_work=False, supplement_deadline_at=(AT + timedelta(minutes=5)).isoformat())
    monkeypatch.setattr(view, "summary", lambda _, **kw: guard)
    for filename, kind in (("supplement-catalog.json", "tasks"), (f"supplement-funds/{CODE}.json", "items")):
        doc = read(path / filename)
        row = doc[kind][0]
        row["field"] = field
        if kind == "items":
            if field.startswith("rating_"):
                row["observations"] = dict(details=dict(local_review=dict(score_eligible=False)))
            else:
                row["auto_receipt"] = "CHIP_AUTO_V1"
        versioned_save(path / filename, doc)
    item = view.focus(path, CODE, field=field)["item"]
    assert item["remaining_check"] and item["repeat_same_evidence"] is False
    assert item["status"] == "REVIEW_REQUIRED"
    guard.update(supplement_closed=True)
    assert "remaining_check" not in view.focus(path, CODE, field=field)["item"]


def test_changed_evidence_or_stop_never_suppressed(case, monkeypatch):
    path = case()
    first = view.focus(path, CODE)
    source = path / "supplement-funds" / f"{CODE}.json"
    ledger = read(source)
    ledger["items"][1]["evidence_sha256"] = "b" * 64
    versioned_save(source, ledger)
    second = view.focus(path, CODE, if_version=first["version"])
    assert second["version"] != first["version"]
    monkeypatch.setattr(view, "summary", lambda _, **kw: {"status": "PAUSED_TOKENS", "stop_new_work": True})
    last = view.focus(path, CODE, if_version=second["version"])
    assert last["before_new_work"] == "STOP" and "action" not in last["last_commander"]


def test_local_section_uses_bound_session_and_stops_if_budget_changes(case, monkeypatch):
    from app.services import fund_008888_local as local

    folder = case()
    seen = []
    guard = dict(status="OPEN", stop_new_work=False, supplement_closed=True,
                 supplement_deadline_at=(AT - timedelta(minutes=5)).isoformat())
    monkeypatch.setattr(view, "summary", lambda *a, **kw: guard)

    def summarize(directory, cutoff, end, field):
        seen.append((end, field))
        return dict(formal=False, count=10)

    monkeypatch.setattr(local, "daily", summarize)
    result = view.focus(folder, CODE, section="local", field="companies")
    assert seen == [(AT - timedelta(minutes=5), "companies")]
    assert result["local"]["count"] == 10 and result["before_new_work"] == "EXISTING_ONLY"
    assert view.focus(folder, CODE)["local"]["formal"] is False
    monkeypatch.setenv("CODEX_THREAD_ID", "different")
    assert "local" not in view.focus(folder, CODE, section="local")
    assert len(seen) == 2
    monkeypatch.setenv("CODEX_THREAD_ID", "scheduled")
    responses = iter([guard, dict(guard, stop_new_work=True)])
    monkeypatch.setattr(view, "summary", lambda *a, **kw: next(responses))
    last = view.focus(folder, CODE)
    assert "local" not in last and last["before_new_work"] == "STOP" and "action" not in last["last_commander"]


@pytest.mark.parametrize("code,field", [("017437", "market"), ("002112", "fees"), (CODE, "other")])
def test_local_disallows_unrelated_scope(case, code, field):
    with pytest.raises(ValueError, match="FOCUS_QUERY"):
        view.focus(case(code), code, section="local", field=field)


def test_guard_usage_updates_but_does_not_reprint_the_same_page(case, monkeypatch):
    path = case()
    raw = {"status": "OPEN", "stop_new_work": False, "issues": ["private"], "total_tokens": 1000}
    monkeypatch.setattr(view, "summary", lambda _, **kw: raw)
    first = view.focus(path, CODE, section="gaps")
    assert "issues" not in first["guard"]
    raw.update(total_tokens=1100, checked_at=AT.isoformat())
    again = view.focus(path, CODE, section="gaps", if_version=first["version"])
    assert again["unchanged"] and "gaps" not in again and again["guard"]["total_tokens"] == 1100
    raw.update(status="CONSERVE")
    assert "gaps" in view.focus(path, CODE, section="gaps", if_version=first["version"])


def test_elapsed_collection_hides_old_dispatch_only(case, monkeypatch):
    path = case()
    first = view.focus(path, CODE)
    monkeypatch.setattr(view, "summary", lambda _, *, at: {"status": "OPEN", "stop_new_work": False,
                        "supplement_closed": True, "supplement_allowed": False, "dispatch_allowed": False})
    limited = view.focus(path, CODE, if_version=first["version"])
    assert limited["before_new_work"] == "EXISTING_ONLY" and "action" not in limited["last_commander"]
    assert not limited["guard"]["supplement_allowed"] and limited["version"] != first["version"]


def test_no_cross_batch_or_silent_empty_results(case, capsys, monkeypatch):
    path = case()
    monkeypatch.setenv("CODEX_THREAD_ID", "other")
    assert view.focus(path, CODE)["before_new_work"] == "STOP"
    with pytest.raises(ValueError, match="FOCUS_FUND"):
        view.focus(path, "017437")
    with pytest.raises(ValueError, match="FOCUS_FIELD"):
        view.focus(path, CODE, field="CLOSE:0", required_date="2026-12-10")
    source = path / "supplement-catalog.json"
    versioned_save(source, {**read(source), "job_id": "other"})
    assert main(["--run-dir", str(path), "--fund-code", CODE]) == 2
    assert json.loads(capsys.readouterr().out)["error"] == "FOCUS_BATCH_MISMATCH"


def test_round_view_is_bound_and_stops_on_reserve(case, monkeypatch):
    from app.services import fund_008888_round_inputs as inputs

    directory = case()
    guard = dict(status="OPEN", stop_new_work=False, supplement_deadline_at=(AT + timedelta(minutes=10)).isoformat(),
                 remaining_tokens=100000, estimated_next_tokens=40000, reserve_tokens=85000, new_work_tokens=15000)
    monkeypatch.setattr(view, "summary", lambda *a, **kw: guard)
    calls = []

    def collect(*args):
        calls.append(args)
        return {"summary": {"account": {"checked_at": len(calls)}}, "version": "same", "formal": False}

    monkeypatch.setattr(inputs, "daily_view", collect)
    params = dict(section="local", field="round")
    first = view.focus(directory, CODE, **params)
    assert first["guard"]["reserve_tokens"] == 85000 and first["local"]["formal"] is False
    guard.update(remaining_tokens=96000, estimated_next_tokens=41000, new_work_tokens=11000)
    second = view.focus(directory, CODE, if_version=first["version"], **params)
    assert second["unchanged"] and second["guard"]["remaining_tokens"] == 96000
    guard.update(stop_new_work=True, status="PAUSED_TOKEN_RESERVE")
    blocked = view.focus(directory, CODE, if_version=first["version"], **params)
    assert blocked["before_new_work"] == "STOP" and "local" not in blocked and len(calls) == 2


def test_optional_overview_never_crowds_out_stop_rule(case, monkeypatch, capsys):
    from app.services import fund_008888_local as local

    directory = case()
    guard = dict(status="OPEN", stop_new_work=False, supplement_closed=True,
                 supplement_deadline_at=AT.isoformat(), supplement_allowed=False)
    monkeypatch.setattr(view, "summary", lambda *a, **kw: guard)
    monkeypatch.setattr(local, "daily", lambda *args: dict(signals={"market": "值" * 5000}, version="same"))
    assert main(["--run-dir", str(directory), "--fund-code", CODE]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["before_new_work"] == "EXISTING_ONLY" and "signals" not in result["local"]
    assert result["local"]["version"] == "same" and "action" not in result["last_commander"]


def test_first_round_with_signed_checks_keeps_the_actual_limit(case, monkeypatch, capsys):
    from app.services import fund_008888_round_inputs as inputs

    directory = case()
    guard = dict(status="CONSERVE", stop_new_work=False, total_tokens=200001, reserve_tokens=85000,
                 supplement_deadline_at=(AT + timedelta(minutes=1)).isoformat(), reason="预留用量" * 12)
    monkeypatch.setattr(view, "summary", lambda *a, **kw: guard)
    checks = dict(financials=dict(limits="仅作观察" * 220), company_documents={"pending": 75, "priority": 11},
                  sample={"verified_each_day": False}, target={"gaps": {"fd_share": {}}})
    summary = dict(account=dict(advice_only=True, execution_approved=False), monthly={"verified": ["rating_return"]},
                   rating=dict(score="46.2", kind="估算分", pending=15, applicability={"limits": "待核" * 100}),
                   local_checks=checks, receipts=dict(total=50, verified=23, pending=23, unattempted=4),
                   periods=dict.fromkeys(("T1", "T5_V1", "T20_V1", "M6_V1"), {"basis": "预计" * 18}))
    monkeypatch.setattr(inputs, "daily_view", lambda *_: dict(summary=summary, version=digest(summary),
                                                              part="round", formal=False))
    args = ["--run-dir", str(directory), "--fund-code", CODE, "--section", "local", "--field", "round"]
    assert view.output_bytes(summary) > 4096
    assert main(args) == 0
    payload = capsys.readouterr().out.strip()
    result = json.loads(payload)
    short = result["local"]["summary"]
    assert len(payload.encode()) <= 4096 and result["guard"] == guard and result["ticket"] == "BOUND"
    assert short["local_checks"]["query"] == "--section local --field checks"
    assert short["local_checks"]["sample_verified_each_day"] is False
    assert all(short[k] == summary[k] for k in ("account", "rating", "monthly", "periods", "receipts"))
    assert "financials" in checks and result["local"]["formal"] is False
    again = args + ["--if-version", result["version"]]
    assert main(again) == 0 and json.loads(capsys.readouterr().out)["unchanged"]
    checks["financials"]["limits"] += "修订"
    assert main(again) == 0 and json.loads(capsys.readouterr().out)["version"] != result["version"]
    guard["supplement_allowed"] = False
    assert main(args) == 0 and json.loads(capsys.readouterr().out)["before_new_work"] == "EXISTING_ONLY"


def test_checks_drilldown_reads_only_bound_rows(case, monkeypatch, capsys):
    directory = case()
    guard = dict(status="OPEN", stop_new_work=False, supplement_deadline_at=(AT + timedelta(minutes=5)).isoformat())
    monkeypatch.setattr(view, "summary", lambda *a, **kw: guard)
    ledger = directory / "supplement-funds/008888.json"
    catalog = directory / "supplement-catalog.json"
    items, tasks, state = read(ledger), read(catalog), read(directory / "run.json")
    row = items["items"][0]
    tasks["tasks"][0]["field"] = "advice_overlap"
    row.update(field="advice_overlap", auto_receipt="v1", observations=dict(paired_pct="0.204", amount="private"))
    state["chip_auto_receipts"] = dict(groups=dict(account=dict(hashes={row["field"]: digest(row)})))
    for path, doc in ((ledger, items), (catalog, tasks), (directory / "run.json", state)):
        versioned_save(path, doc)
    args = ["--run-dir", str(directory), "--fund-code", CODE, "--section", "local", "--field"]
    for field in ("checks", "checks.overlap"):
        assert main([*args, field]) == 0
        response = capsys.readouterr().out
        assert "private" not in response and len(response.encode()) <= 4096
        assert json.loads(response)["local"]["summary"]["overlap"]["paired_pct"] == "0.204"
    assert main([*args, "checks.private"]) == 2
    assert json.loads(capsys.readouterr().out)["error"] == "FOCUS_QUERY"
    row["observations"]["paired_pct"] = "99"
    versioned_save(ledger, items)
    assert main([*args, "checks"]) == 0
    changed = json.loads(capsys.readouterr().out)
    assert "review" in changed["local"] and "summary" not in changed["local"]
    guard.update(stop_new_work=True, status="PAUSED_TOKEN_RESERVE")
    assert main([*args, "checks"]) == 0
    stopped = json.loads(capsys.readouterr().out)
    assert "local" not in stopped and stopped["before_new_work"] == "STOP"


def test_byte_limit_includes_utf8_header_and_preserves_unabridged_input():
    exact = {"note": "值" * 1361 + "xx"}
    assert len(view.encode(exact).encode()) == 4096
    with pytest.raises(ValueError, match="OUTPUT_LIMIT"):
        view.encode({"note": exact["note"] + "x"})
    groups = dict(sample={"columns": "列" * 900}, financials={"reports": "表" * 700})
    raw = dict(local=dict(part="checks", version="v", formal=False, summary=groups))
    result = view.short_view(raw)
    assert result["local"]["summary"]["groups"] == sorted(groups)
    assert raw["local"]["summary"] == groups and len(view.encode(result).encode()) <= 4096
