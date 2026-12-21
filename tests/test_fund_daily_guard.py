"""隔离单基金票据。检查进入真实命令、模型续办、原时限和最终回执的关系。"""

import json
import sys
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest
from app.commands import fund_daily_gate as gate
from app.services import fund_daily_budget as budget
from app.services import fund_daily_execution as execution
from app.services import fund_daily_guard as guard
from app.services import fund_daily_stop_receipt as receipts
from app.services.direction_1d_protocol import digest
from app.services.fund_daily_scope import select_single_holding, single_run_name
from app.services.fund_exposure_common import read
from tests.test_fund_daily_r05_stop import AT, scenario, write  # noqa: F401


def counter(monkeypatch, total=50_000):
    usage = dict(status="OBSERVED", total_tokens=total, cursor={"watermark": 1}, issues=[])
    calls = []
    def meter(ticket, at, previous=None):
        calls.append(previous)
        return dict(usage)

    monkeypatch.setattr(guard, "measure", meter)
    return usage, calls


@pytest.fixture
def active(scenario, monkeypatch):  # noqa: F811
    s = scenario
    monkeypatch.delenv("FUND_DAILY_PROGRESS_GATE")
    monkeypatch.setattr(guard, "START", s.ticket["day"])
    s.usage, s.calls = counter(monkeypatch)
    guard.configure(s.ticket)
    write(s.path, s.ticket)
    guard.checkpoint(s.folder, s.ticket, AT, "arm", create=True)
    return s


def incomplete(s):
    s.snapshot.update(status="CONTINUE", can_finish=False, live_verified=False, next_action="CONTINUE",
                      funds=[dict(fund_code=s.code, action="RETURN_TO_WORKER", remaining=[
                          dict(field="nav", required_date=s.ticket["day"], outcome="CONTINUE",
                               receipt_status="REVIEW_REQUIRED")])])
    s.seal("checkpoint")


@pytest.mark.parametrize("code", ["002112", "008888", "017437"])
def test_first_arm_bind_and_rearm_fix_start_and_policy(monkeypatch, tmp_path, capsys, code):
    at = datetime.fromisoformat("2026-12-20T07:01:00+08:00")
    base = tmp_path / ".local-runs"
    folder = base / "daily-recovery/funds" / code
    path = folder / "armed.json"
    directory = base / single_run_name(at, code)
    monkeypatch.setattr(gate, "PROJECT", tmp_path)
    monkeypatch.setattr(budget, "GATE_ROOT", base / "daily-recovery")
    monkeypatch.setattr("app.services.fund_materials_store.PROJECT", tmp_path)
    monkeypatch.setenv("CODEX_THREAD_ID", "fixture")
    monkeypatch.delenv("FUND_DAILY_PROGRESS_GATE", raising=False)
    usage, calls = counter(monkeypatch)
    args = SimpleNamespace(fund_code=code, thread_id="fixture", run_dir=None, rerun_current_window=False)
    gate.arm(args, at, directory.name, path)
    one = json.loads(capsys.readouterr().out)
    assert one["work_guard"] == guard.VERSION and one["identity"] is None and one["guard"]["status"] == "OPEN"
    assert not directory.exists()
    write(directory / "run.json", dict(scope=[code], scope_selection=select_single_holding(code, [code]),
          owner_user_id="test", checked_at=at.isoformat(), supplement_run_id="job",
          window={"deadline_at": (at + timedelta(hours=3)).isoformat()}))
    monkeypatch.setenv("FUND_DAILY_PROGRESS_GATE", "off")
    usage["total_tokens"] = guard.WARN
    gate.arm(args, at + timedelta(seconds=1), directory.name, path)
    two = json.loads(capsys.readouterr().out)
    assert two["identity"] and two["armed_at"] == one["armed_at"] and guard.mode(two) == "enforce"
    assert two["guard"]["status"] == "CONSERVE" and calls == [None, usage["cursor"]]
    assert guard.summary(directory) == two["guard"]
    usage["total_tokens"] = guard.LIMIT
    gate.arm(args, at + timedelta(seconds=2), directory.name, path)
    assert json.loads(capsys.readouterr().out)["guard"]["stop_new_work"]
    assert read(path)["armed_at"] == one["armed_at"]


@pytest.mark.parametrize("scenario", ["002112", "008888", "017437"], indirect=True)
def test_budget_stops_new_work_hook_and_rearm_without_acceptance(active, capsys, monkeypatch):
    s = active
    incomplete(s)
    s.usage["total_tokens"] = guard.LIMIT
    monkeypatch.setattr(sys, "argv", ["gate", "--action", "check", "--fund-code", s.code])
    with pytest.raises(SystemExit) as stopped:
        gate.main()
    assert stopped.value.code == 2
    assert json.loads(capsys.readouterr().out)["status"] == "PAUSED_TOKEN_LIMIT"
    assert read(s.path)["enabled"]
    s.usage["total_tokens"] = 10
    assert guard.before_work(s.directory, s.clock[0], "dispatch", s.snapshot)["stop_new_work"]
    assert s.hook()["continue"] is False
    record = read(s.folder / "last-stop-check.json")
    assert record["status"] == "PAUSED_TOKEN_LIMIT" and record["accepted"] is False
    closed = read(s.path)
    assert not closed["enabled"] and "accepted_at" not in closed
    gate.arm(s.args, s.clock[0], s.directory.name, s.path)
    capsys.readouterr()
    assert read(s.path) == closed and s.hook() == {}


@pytest.mark.parametrize("fault", ["missing", "corrupt", "wrong_owner", "partial", "unknown", "decrease"])
def test_incomplete_count_does_not_authorize_new_work(active, fault):
    s = active
    path = guard._path(s.folder, s.ticket)
    if fault == "missing":
        path.unlink()
    elif fault == "corrupt":
        path.write_text("{}", encoding="utf-8")
    elif fault == "wrong_owner":
        write(path, {**read(path), "identity": "other"})
    elif fault == "decrease":
        s.usage.update(total_tokens=5)
    else:
        s.usage.update(status=fault.upper(), total_tokens=None if fault == "unknown" else 50_000)
    assert guard.before_work(s.directory, s.clock[0], "check")["status"] == "PAUSED_METER"
    assert s.hook()["continue"] is False
    assert read(s.path)["pause_status"] == "PAUSED_METER"


def test_real_dispatch_deduplicates_at_stop_without_a_second_prompt(active):
    s = active
    incomplete(s)
    one = guard.before_work(s.directory, s.clock[0], "dispatch", s.snapshot)
    assert one["next_step"] == "RETURN_TO_WORKER" and not one["stop_new_work"]
    assert s.hook()["continue"] is False
    assert read(s.path)["pause_status"] == "PAUSED_NO_PROGRESS"
    assert read(s.folder / "last-stop-check.json")["continuation"]["decision"] == "NO_PROGRESS"


def test_dispatch_and_business_work_have_distinct_progress_keys(active):
    s = active
    incomplete(s)
    def work(action):
        return guard.before_work(s.directory, s.clock[0], action, s.snapshot)

    assert not work("dispatch")["stop_new_work"]
    assert not work("prepare")["stop_new_work"]
    assert not work("publish")["stop_new_work"]
    row = s.snapshot["funds"][0]
    row["advice_delivered"] = True
    assert not work("prepare")["stop_new_work"]
    row["remaining"][0].update(summary="措辞变化", checked_at=AT.isoformat())
    assert work("dispatch")["status"] == "PAUSED_NO_PROGRESS"
    assert work("prepare")["stop_new_work"]


def test_second_prepare_stops_and_cross_session_check_rejected(active, monkeypatch):
    s = active
    incomplete(s)
    assert not guard.before_work(s.directory, s.clock[0], "prepare", s.snapshot)["stop_new_work"]
    monkeypatch.setenv("CODEX_THREAD_ID", "wrong")
    with pytest.raises(ValueError, match="ORIGINAL_THREAD"):
        guard.before_work(s.directory, s.clock[0], "prepare", s.snapshot)
    monkeypatch.setenv("CODEX_THREAD_ID", "fixture")
    assert guard.before_work(s.directory, s.clock[0], "prepare", s.snapshot)["status"] == "PAUSED_NO_PROGRESS"


def test_audited_finish_still_consumed_and_report_shows_meter(active):
    s = active
    s.seal()
    report = execution.report_path(s.folder, s.ticket)
    key = digest([s.code, s.ticket["day"], "fixture", str(s.directory), s.ticket["armed_at"]])
    write(report, dict(key=key, binding_hash=digest(s.binding), stop_status="PENDING_STOP"))
    report.with_suffix(".md").write_text("# 报告\n\n**结束钩子　等待**\n保留正文", "utf-8")
    s.usage.update(total_tokens=guard.LIMIT + 1)
    assert s.hook() == {}
    result = read(report)
    assert result["stop_status"] == "ACCEPTED" and result["guard"]["total_tokens"] == 300001
    assert "300,001" in report.with_suffix(".md").read_text("utf-8")


def test_original_deadline_has_priority(active):
    s = active
    s.usage["total_tokens"] = guard.LIMIT
    s.clock[0] += timedelta(hours=2)
    assert s.hook()["continue"] is False
    assert read(s.path)["pause_status"] == "PAUSED_TIME_LIMIT"


def test_legacy_unrelated_and_independent_sessions_preserved(monkeypatch):
    monkeypatch.delenv("FUND_DAILY_PROGRESS_GATE", raising=False)
    for extra in ({"day": "2026-12-19"}, {"fund_code": "111111"}, {"independent_rerun": True}):
        t = {"day": "2026-12-20", "fund_code": "008888", "stop_protocol": receipts.PROTOCOL, **extra}
        guard.configure(t)
        assert "work_guard" not in t and guard.mode(t) == "observe"


@pytest.mark.parametrize("action", ["dispatch", "prepare", "publish", "supplement", "resume", "initialize"])
def test_real_commands_observe_pause_before_new_work(active, action, monkeypatch, capsys):
    from app.commands import fund_daily_check, fund_daily_commander, fund_daily_fund, fund_daily_prediction
    from app.services import fund_exposure_common
    from app.services.fund_daily_commander import Commander

    s = active
    incomplete(s)
    s.usage["total_tokens"] = guard.LIMIT
    for mod in (fund_daily_commander, fund_daily_fund, fund_daily_prediction):
        monkeypatch.setattr(mod, "PROJECT", s.directory.parents[1])
        monkeypatch.setattr(mod, "now", lambda: s.clock[0])
    monkeypatch.setattr(fund_exposure_common, "now", lambda: s.clock[0])
    monkeypatch.setattr(fund_daily_check, "read_supplement_work", lambda *args: {})
    monkeypatch.setattr(Commander, "snapshot", lambda *a, **kw: s.snapshot)
    base = ["command", "--run-dir", str(s.directory)]
    if action == "dispatch":
        cmd = fund_daily_commander
        argv = base + ["--action", "dispatch", "--fund-code", s.code, "--worker", "owner"]
    elif action in ("prepare", "publish"):
        cmd = fund_daily_fund
        argv = base + ["--fund-code", s.code] + (["--publish-prepared"] if action == "publish" else [])
    else:
        cmd = fund_daily_prediction
        argv = (["command", "--initialize-only", "--single-fund", s.code] if action == "initialize" else
                base + ["--supplements-only" if action == "supplement" else "--resume-only"])
    monkeypatch.setattr(sys, "argv", argv)
    before = read(s.directory / "commander.json")
    with pytest.raises(SystemExit) as stopped:
        cmd.main()
    assert stopped.value.code == 2
    captured = capsys.readouterr()
    if action == "initialize":
        assert "不重新采集" in captured.err
    else:
        assert json.loads(captured.out)["guard"]["status"] == "PAUSED_TOKEN_LIMIT"
    assert read(s.directory / "commander.json") == before
    assert not (s.directory / "morning-resume.json").exists()


def test_first_missing_counter_defers_only_to_binding(active):
    s = active
    from app.services.fund_daily_guard import _spend

    data = {}
    s.usage.update(status="UNKNOWN", total_tokens=None)
    assert _spend(data, {**s.ticket, "identity": None}, AT, "arm")["status"] == "CONSERVE"
    assert _spend(data, s.ticket, AT, "arm")["status"] == "PAUSED_METER"


def test_stop_cannot_charge_a_continuation_that_was_not_sent(active):
    s = active
    incomplete(s)
    s.usage["total_tokens"] = guard.LIMIT
    assert s.hook()["continue"] is False
    record = read(s.folder / "last-stop-check.json")
    assert "continuation" not in record and record["guard"]["stop_new_work"]
    assert record["status"] == "PAUSED_TOKEN_LIMIT"


def test_first_order_persists_but_new_worker_cannot_reset_attempt(active, monkeypatch):
    from app.services import fund_exposure_common
    from app.services.fund_daily_commander import Commander

    s = active
    incomplete(s)
    s.snapshot["funds"][0]["action"] = "DISPATCH"
    s.snapshot["funds"][0]["remaining"][0].update(receipt_status="NOT_ATTEMPTED", next_source="primary")
    write(s.directory / "commander.json", dict(identity=s.binding, assignments={}, acceptances={},
                                                events=[], status="OPEN"))
    monkeypatch.setattr(fund_exposure_common, "now", lambda: s.clock[0])
    monkeypatch.setattr(Commander, "snapshot", lambda *a, **kw: s.snapshot)
    cmd = Commander(s.directory, s.state, s.clock[0], audit={})
    cmd.change("dispatch", code=s.code, worker="one")
    cmd.change("release", code=s.code, reason="first worker returned without any new material")
    with pytest.raises(guard.WorkStopped) as stopped:
        cmd.change("dispatch", code=s.code, worker="two")
    assert stopped.value.info["status"] == "PAUSED_NO_PROGRESS"
    assert [r["action"] for r in read(cmd.path)["events"]] == ["DISPATCH", "RELEASE"]


def test_invalid_signed_guard_with_empty_summary_fails_closed(active):
    s = active
    path = guard._path(s.folder, s.ticket)
    write(path, {**read(path), "summary": {}})
    assert guard.summary(s.directory)["stop_new_work"]
    assert guard.before_work(s.directory, s.clock[0], "check")["status"] == "PAUSED_METER"
