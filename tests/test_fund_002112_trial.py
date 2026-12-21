"""预检严格区分能读、能用、准许派发。"""

import json
from datetime import datetime, timedelta

import pytest
from app.commands import fund_002112_trial as t
from app.commands import fund_ready_sources as cmds
from app.services import fund_002112_quotes as quotes

AT = datetime.fromisoformat("2026-12-18T19:30:00+08:00")
DAY = str(AT.date())


def sample():
    rows = {symbol: dict(observed=True, eligible=True) for symbol in cmds.SYMBOLS[t.CODE]}
    return dict(task=dict(matches=True, paused=True, model_ok=True, schedule_ok=True, prompt_checks=True,
                          dispatch_count=0, pauses={DAY: True},
                          hook=dict(single=True, exact_command=True, trust_record=True, callback_verified=False)),
                account=dict(positive=True, available=True, pending=[], review=[], funding_verified=True,
                             fee_schedule_matches=True,
                             allocation=dict(scenarios=dict(lower={}, disclosed={}, higher={})),
                             at_execution=[]),
                runtime=dict(healthy=True, current_hash_matches=True, retained_hash_matches=True,
                             rollback_exercised=True,
                             schema=t.REV, guard=True),
                rating=dict(pending_without_action=[], same_month=True, missing=["contract"], as_of="2026-11-30",
                            prior_rating=dict(as_of="2026-11-30")),
                peer=dict(ready=False), quotes=dict(complete=True),
                indices=dict(positive=True, expected=3, observed=3, eligible=3, blocking=[], rows=rows, review=[]))


def test_never_activates_or_releases_even_when_ready():
    case = sample()
    decision = t._decision(case)
    assert not decision["approval_granted"] and decision["status"] == "AWAIT_AUTHORIZATION"
    assert "REAL_STOP_CALLBACK" in decision["at_execution"]
    assert "PEER_HISTORY" in decision["review"] and "CONDITIONAL_RATING_ONLY" in decision["review"]
    case["indices"]["rows"]["000171.SH"]["eligible"] = False
    assert t._decision(case)["blocking"] == ["INDEX_REVIEW"]
    case["indices"]["blocking"] = ["CSI_PRECISION_OR_RIGHTS"]
    assert t._decision(case)["blocking"] == ["CSI_PRECISION_OR_RIGHTS"]


@pytest.mark.parametrize("section,key,value,reason", [
    ("account", "pending", ["ORDER"], "ACCOUNT"), ("account", "funding_verified", False, "ACCOUNT"),
    ("account", "available", False, "POSITION"), ("indices", "observed", 2, "INDEX_RECEIPTS"),
    ("runtime", "healthy", False, "SERVICES"), ("runtime", "rollback_exercised", False, "ROLLBACK"),
    ("task", "matches", False, "ORIGINAL_TASK_REVIEW"), ("task", "dispatch_count", 1, "ORIGINAL_TASK_REVIEW"),
    ("task", "pauses", {DAY: False}, "PAUSE_HISTORY"), ("rating", "prior_rating", {}, "RATING_READBACK"),
    ("rating", "pending_without_action", ["dividend"], "RATING_ACTIONS"),
    ("quotes", "complete", False, "DISCLOSED_STOCKS"),
])
def test_decision_rejects_unverified(section, key, value, reason):
    case = sample()
    case[section][key] = value
    decision = t._decision(case)
    assert reason in decision["blocking"] and decision["status"] == "DEFER"
    assert not decision["approval_granted"]


def test_single_hook_exact_command_and_registered_trust(tmp_path):
    project = tmp_path / "project"
    (project / ".codex").mkdir(parents=True)
    script = project / "fund-single-daily-stop-hook.ps1"
    script.write_text("# test")
    doc = project / ".codex/hooks.json"
    hook = dict(type="command", timeout=60,
                command=f"pwsh.exe -NoProfile -NonInteractive -File {script.as_posix()} -FundCode 002112")
    node = dict(hooks=[hook])
    doc.write_text(json.dumps(dict(hooks=dict(Stop=[node]))))
    cfg = tmp_path / "config.toml"
    body = (f"[projects.'{project}']\ntrust_level='trusted'\n[hooks.state.'{doc}:stop:0:0']\n"
            f"trusted_hash='sha256:{'b' * 64}'\n")
    cfg.write_text(body)
    item = t._hook(tmp_path, project)
    assert item["exact_command"] and item["trust_record"] and not item["callback_verified"]
    cfg.write_text(body + "enabled=false\n")
    assert not t._hook(tmp_path, project)["trust_record"]
    hook["timeout"] = 1
    doc.write_text(json.dumps(dict(hooks=dict(Stop=[node]))))
    assert not t._hook(tmp_path, project)["exact_command"]
    doc.write_text(json.dumps(dict(hooks=dict(Stop=[node, node]))))
    assert not t._hook(tmp_path, project)["single"]


def test_quotes_replay_and_observation_only(monkeypatch):
    rows = {k: dict(status="OBSERVED", received_at=AT.isoformat(), receipt=k) for k in quotes.SYMBOLS}
    result = dict(fund_code=t.CODE, period=DAY, observed=10, network_requests=0, rows=rows, ready_for_recheck=True)
    monkeypatch.setattr(quotes, "run", lambda day: result)
    r = t._quotes(DAY, AT)
    assert r["complete"] and len(r["observation_only"]) == 11
    assert not set(r["observation_only"]).intersection(quotes.SYMBOLS)
    rows[quotes.SYMBOLS[0]]["received_at"] = (AT + timedelta(milliseconds=1)).isoformat()
    assert not t._quotes(DAY, AT)["complete"]
    assert not t._quotes(DAY, AT.replace(hour=16))["complete"]
    rows[quotes.SYMBOLS[0]] = rows[quotes.SYMBOLS[-1]]
    assert not t._quotes(DAY, AT)["complete"]


@pytest.mark.parametrize("issue", ["NO_PERMISSION", "RATE_LIMITED", "UNBOUND"])
def test_precision_is_separate_from_supplier_failure(monkeypatch, issue):
    cutoff = cmds.window(AT, DAY)[1].isoformat()
    rows = [dict(symbol=s, consumers=[t.CODE], period=DAY, observed=True, status="OBSERVED",
                 checks={t.CODE: "OBSERVED"}) for s in cmds.SYMBOLS[t.CODE]]
    rows[-1].update(status="PENDING", precision_status=issue, reason=issue, locator="a")
    if issue == "UNBOUND":
        rows[-1].update(precision_status="NO_PERMISSION", reason="NO_PERMISSION", locator=None)
    monkeypatch.setattr(cmds, "now", lambda: AT)
    monkeypatch.setattr(cmds, "owner_id", lambda: "user")
    monkeypatch.setattr(cmds, "_holdings", lambda *a: {t.CODE: {}})
    monkeypatch.setattr(cmds, "prefetch_held",
                        lambda **kw: dict(items=rows, period=DAY, cutoff=cutoff, status="PENDING"))
    calls = []

    def exchange(code, **kw):
        calls.append(code)
        return dict(fund_code=code, period=DAY, cutoff=cutoff, status="OBSERVED",
                    rows={s: dict(status="OBSERVED") for s in quotes.SYMBOLS})

    monkeypatch.setattr(cmds, "_prefetch_exchange", exchange)
    saved = cmds.prefetch_trial_close(t.CODE)
    assert saved["status"] == "PENDING"
    if issue == "NO_PERMISSION":
        assert calls == [t.CODE] and saved["observed"] == 13 and saved["reason"] == "PRECISION_REVIEW"
        assert saved["review"] == ["000171.SH"]
    else:
        assert not calls
