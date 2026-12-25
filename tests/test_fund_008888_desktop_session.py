"""仅核隔离入口的顺序、策略、错误传递与结束判定，不启用宿主或外部请求。"""

import json
import threading
from datetime import datetime
from types import SimpleNamespace

import pytest
from app.commands import fund_daily_commander as commander
from app.services import fund_008888_announcement_check as announcement
from app.services import fund_008888_sandbox_identity as scope
from app.services.fund_exposure_common import save


@pytest.fixture
def harness(tmp_path, monkeypatch):
    monkeypatch.setenv("CODEX_APP_RUNTIME_CLI_PATH", "unused")
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    from tests import desktop_008888_session as script

    monkeypatch.setattr(scope, "BASE", tmp_path / "reports")
    obj = script.Desktop.__new__(script.Desktop)
    obj.work, obj.trial = tmp_path / "work", "session"
    obj.root = scope.folder(script.DAY, obj.trial)
    obj.here = obj.work / "03-python"
    obj.here.mkdir(parents=True)
    obj.initial = {"entry": "copy"}
    monkeypatch.setattr(script, "fingerprint", lambda _: {"entry": "copy"})
    obj.check_stage("new")
    return obj, script


@pytest.mark.parametrize("fault", [None, "live", "duplicate", "wrong_stop", "yesterday", "early"])
def test_only_stopped_single_original_dispatch_can_supply_time(harness, fault):
    _, script = harness
    day = "2026-12-25"
    common = dict(day=day, fund_code="008888")
    sent = day + "T00:26:03.958+08:00"
    dispatch = dict(**common, thread_matched=True, dispatched_at=sent, status="DISPATCHED",
                    dispatch_count=2 if fault == "duplicate" else 1)
    armed = day + ("T00:28:00+08:00" if fault == "early" else "T00:30:06+08:00")
    ticket = dict(**common, thread_id="one", armed_at=armed, enabled=fault == "live")
    stop = dict(thread_id="one", invocation_id="wrong" if fault == "wrong_stop" else "stop",
                status="PAUSED_TOKEN_RESERVE", checked_at=day + "T00:50:00+08:00")
    report = dict(**common, phase="STOP", armed_at=armed, planned_at=day + "T00:30:00+08:00",
                  stop_invocation_id="stop", stop_status=stop["status"], dispatch_audit=dict(current=dispatch))
    now = datetime.fromisoformat(day + "T08:20:00+08:00")
    if fault == "yesterday":
        now = now.replace(day=26)
    if fault:
        with pytest.raises(ValueError, match="DESKTOP_ORIGINAL"):
            script.original_dispatch(ticket, report, stop, now)
    else:
        assert script.original_dispatch(ticket, report, stop, now) == datetime.fromisoformat(sent)


@pytest.mark.parametrize("fault", ["archive", "api", "stages", "code", "policy", "used", None])
def test_no_old_prices_or_changed_stage_before_submit(harness, monkeypatch, fault):
    obj, script = harness
    batch = obj.root / "batch"
    policy = "ARCHIVE" if fault == "policy" else script.QUOTE_POLICY
    save(batch / "run.json", dict(sandbox_only=True, formal=False, published=False, quote_policy=policy,
                                  checked_at=script.DAY))
    save(batch / "live-quotes/report.json", dict(rows=[dict(replay=fault == "archive")]))
    save(obj.root / "model-start.json", {})
    if fault == "used":
        save(obj.root / "model-response.json", {})
    if fault == "code":
        monkeypatch.setattr(script, "fingerprint", lambda _: {"entry": "different"})
    for stage in ("initialize", "prepare"):
        request = {"sent": {"fund_daily" if fault == "api" else "daily": 2}, "blocked": {}}
        (obj.here / f"requests-{stage}.json").write_text(json.dumps(request), "utf8")
    steps = script.LAUNCH_STEPS[1:] if fault == "stages" else script.LAUNCH_STEPS
    (obj.here / "log.txt").write_text(" ".join(steps), "utf8")
    if fault:
        with pytest.raises(ValueError, match="DESKTOP_"):
            obj.check_stage("prepared")
    else:
        obj.check_stage("prepared")
        assert obj.audit["requests-prepare"]["sent"] == {"daily": 2}


def test_freeze_rejection_is_terminal_even_if_a_second_call_arrives(harness, monkeypatch):
    obj, script = harness
    code = "DAILY_BUSINESS_UNVERIFIED_CLOSE_159995_SZ"
    obj.calls, obj.errors, obj.failure, obj.tool_lock = [], [], None, threading.Lock()
    obj.last, obj.tid, obj.env, obj.clock = 41000, "test", {}, script.time.monotonic()
    obj.mark = lambda *a, **kw: None
    responses, invoked = [], []
    obj.send = responses.append

    def launch(*args, **kw):
        invoked.append("launch")
        data = dict(stage="joint", error=code, location="fund_008888_daily_business.py:224", before_new_work="STOP")
        return SimpleNamespace(returncode=1, stdout=json.dumps(data).encode("utf8"))

    monkeypatch.setattr(script.subprocess, "run", launch)
    ev = dict(id=1, params=dict(threadId=obj.tid, tool="fund_local",
                                arguments=dict(cmd=r".\daily-start.ps1 -FundCode 008888")))
    obj.local(ev)
    obj.local(ev)
    assert invoked == obj.calls == ["launch"] and obj.failure["stage"] == "joint"
    assert obj.failure["reason"] == code and obj.errors == [code, "DESKTOP_NO_REDISPATCH"]
    assert len(responses) == 2 and not responses[-1]["result"]["success"]


@pytest.mark.parametrize("body,passed,quality,expected", [(False, True, True, False), (True, False, True, False),
                                                         (True, True, False, False), (True, True, True, True)])
def test_shared_announcement_body_and_quality_are_all_required(monkeypatch, tmp_path, body, passed, quality, expected):
    checks = dict(news_checked_today=True, advice_has_current_company_evidence=True)
    review = dict(passed=passed, issues=[], checks=checks)
    monkeypatch.setattr(announcement, "verify", lambda *a, **kw: review)
    result = dict(issues=[])
    code = "008888"
    rows = [dict(fund_code=code, advice_body_current=body, announcement_evidence_current=True)]
    verified = commander.verify_announcement_readback(tmp_path, {}, rows, result, code, "2026-12-24", clock=lambda: 0)
    job = SimpleNamespace(binding={}, snapshot=lambda **kw: {"verification_fingerprint": "current"})
    delivery = dict(rating_delivered=True, predictions_delivered=True, advice_delivered=True)
    receipt = dict(passed=quality, issues=[] if quality else ["QUALITY_GAP"])
    commander.verify_readback(job, result, [code], {code: delivery}, verified, {"status": "PASSED"}, quality=receipt)
    assert result["holdings_results_verified"] is expected
    assert result["daily_quality"] == receipt and result["announcement_review"] == review
    assert expected or result["status"] == "INCOMPLETE" and result["issues"]
