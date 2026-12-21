"""真实入口与模型对照之间的边界，全部写隔离目录。"""

import json
from copy import deepcopy
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest
from app.commands import fund_daily_ready, fund_stage5_review
from app.services import fund_f04_brief, fund_ready_runtime
from app.services.direction_1d_protocol import canonical, digest
from app.services.fund_daily_review import prepare_daily_review
from app.services.fund_exposure_common import read, save
from app.services.fund_f04_archive import size
from app.services.fund_f04_brief import LEGACY
from app.services.fund_stage5_context import project_ordinary, safe_output, verify_ordinary
from app.services.fund_stage5_preview import preview

from test_fund_evidence_quotes import sample as sample
from test_fund_ready_overseas import controlled as controlled
from test_fund_ready_sources import case as case
from test_fund_stage5_funds import RAW_TEXT, WINDOW, _TrialConnection
from test_fund_stage5_funds import linked as linked


@pytest.fixture
def live(linked, tmp_path, monkeypatch):
    """只替换外部连接、时钟与持仓读者，复用真实入口、试读、独立同版核对和查找。"""
    s = linked
    store = s.plan.plan.store
    monkeypatch.setattr(fund_ready_runtime, "LOCAL", tmp_path / ".local-runs")
    service = fund_ready_runtime.ReadyPreparation(s.directory, clock=store.clock)
    service.scope, service.window = s.scope, WINDOW
    service.opened_scope, service.shadow = s.scope.keys(), s.reader
    service.adapters = SimpleNamespace(store=store)
    service.conn = _TrialConnection(store.conn)
    service.guard = lambda: None
    s.service = service
    s.prepare = lambda: service.prepare_review(s.code, s.request)
    return s


def test_numbered_preview_roundtrip_and_readback_no_extra_copy(live):
    s = live
    first = s.prepare()
    info = first["f04_comparison"]
    packet, check = read(Path(info["path"])), read(Path(info["check_path"]))
    assert digest(check) == info["check_hash"] and check["equivalence"]["exact"]
    assert check["equivalence"]["counts"]["effects"] == 21
    assert "equivalence" not in info and "packet" not in info
    assert check["packet_hash"] == info["packet_hash"] == digest(packet)
    assert check["brief_bytes"] == size(packet)
    assert "ordinary" in packet["changes"]["sections"]["added"]
    view = s.service.lookup(s.code, info["path"], model_preview=True, packet_hash=info["packet_hash"])
    assert size(view) == info["preview_bytes"] < info["brief_bytes"]
    assert digest(view) == info["preview_hash"] and not view["decision"]["switch_approved"]
    assert RAW_TEXT not in canonical(view) and not view["evidence_eligible"]
    assert "ordinary" in view and "sections" not in view["ordinary"]
    assert "BASELINE_NOT_READY" in view["decision"]["blockers"]
    assert {v[0] for v in view["items"].values()} == set(packet["details"])
    for key, item in view["items"].items():
        identity, field, template, event, number = item
        assert packet["details"][identity][:2] == [template, event]
        if number:
            assert view["evidence"][number]["field"] == field
        else:
            assert packet["gaps"][identity] == dict(field=field, template=template)
            assert int(key) in view["pending"]
    for key in ("targets", "metrics", "specialty_gaps", "previous", "holding", "needs_review", "rating"):
        assert view[key] == packet[key]
    paths = [Path(info[k]) for k in ("path", "check_path")] + [Path(first["prepared_input"])]
    times = [p.stat().st_mtime_ns for p in paths]
    assert s.prepare()["f04_comparison"] == info
    assert times == [p.stat().st_mtime_ns for p in paths]
    assert set(s.trial.parent.glob("comparison*.json")) == set(paths[:2])
    with pytest.raises(ValueError, match="PACKET_CHANGED"):
        s.service.lookup(s.code, info["path"], model_preview=True, packet_hash=digest("other"))
    with pytest.raises(ValueError):
        s.service.lookup(s.code, info["path"], model_preview=True, number=1, reason="CONFLICT")
    save(paths[1], dict(check, preview_hash=digest("other")), replace=True)
    with pytest.raises(ValueError, match="PREVIEW_CHANGED"):
        s.service.lookup(s.code, info["path"], model_preview=True)
    with pytest.raises(ValueError, match="COMPARISON_READBACK"):
        s.prepare()


def test_oversize_and_disabled_keep_full_checks(live, monkeypatch):
    s = live
    monkeypatch.setattr(fund_f04_brief, "LIMIT", 256)
    first = s.prepare()
    assert first["f04_comparison"]["decision"]["blockers"] == ["F04_EXPANSION_REQUIRED"]
    assert Path(first["prepared_input"]).is_file() and not (s.trial.parent / "comparison.json").exists()
    assert not s.reader.archive.root.exists()
    s.service.compare_input = False
    full = s.prepare()
    assert full["f04_comparison"]["decision"]["blockers"] == ["F04_DISABLED"]
    assert full["prepared_input"] == first["prepared_input"] and "prepared_input" in full["next_action"]
    s.remove()
    with pytest.raises((ValueError, FileNotFoundError, KeyError)):
        s.prepare()


def test_trial_path_and_changed_original_cannot_be_replayed(live):
    s = live
    info = s.prepare()["f04_comparison"]
    p = s.trial / "inputs" / (s.code + ".json")
    record = read(p)
    record["periods"]["T5_V1"]["source_path"] = str(s.directory / "private.json")
    save(p, record, replace=True)
    manifest = read(s.trial / "manifest.json")
    manifest["selection"][0]["packet_hash"] = digest(record)
    save(s.trial / "manifest.json", manifest, replace=True)
    with pytest.raises(ValueError, match="TRIAL_PATH"):
        s.service.lookup(s.code, info["path"], number=1, reason="CONFLICT")
    with pytest.raises(ValueError, match="TRIAL_PATH"):
        prepare_daily_review(s.directory, s.request, research=s.plan, shadow=s.reader, compare_input=False)


def test_trial_date_change_is_caught_even_with_rehashed_wrapper(live):
    s = live
    info = s.prepare()["f04_comparison"]
    path = s.trial / "inputs" / (s.code + ".json")
    trial = read(path)
    trial["periods"]["M6_V1"]["end_date"] = "2027-12-31"
    save(path, trial, replace=True)
    manifest = read(s.trial / "manifest.json")
    manifest["selection"][0]["packet_hash"] = digest(trial)
    save(s.trial / "manifest.json", manifest, replace=True)
    with pytest.raises(ValueError, match="TRIAL_WINDOW"):
        s.service.lookup(s.code, info["path"], model_preview=True)


@pytest.mark.parametrize("off", [False, True])
def test_shadow_switch_is_independent_and_keeps_original_mode(tmp_path, monkeypatch, off):
    from app.services.fund_evidence_index import Scope

    scope = Scope(digest("owner"), "002112", "job-002112", "2026-12-18T00:30:00+08:00")
    monkeypatch.setattr(fund_ready_runtime, "LOCAL", tmp_path)
    monkeypatch.setattr(fund_ready_runtime, "scope_of", lambda _: scope)
    monkeypatch.setenv("FUND_DAILY_SHARED_WRITES", "1")
    monkeypatch.setenv("FUND_DAILY_RESEARCH_WRITES", "1")

    def bind(self, state):
        state.update(f03_preparation={"binding": "fixed"}, f03_rating={"002112": {}})

    monkeypatch.setattr(fund_ready_runtime.Preparation, "bind", bind)
    state = {"window": WINDOW}
    for switch in (off, not off):
        monkeypatch.setenv("FUND_DAILY_F04_COMPARE", "0" if switch else "1")
        service = fund_ready_runtime.ReadyPreparation(tmp_path)
        service.opened_scope, service.guard = scope.keys(), lambda: None
        service.bind(state)
        assert service.compare_input is not off
        assert "full_inputs" not in state["research_runtime"]
        assert state["research_runtime"].get("comparison_off", False) is off
        assert state["f03_preparation"]["binding"] == "fixed"


def test_legacy_profile_is_readable_but_cannot_be_promoted(live):
    s = live
    fields, info, _, audit = s.reader._build(s.plan, s.frozen, legacy=True)
    assert info["version"] == LEGACY and audit is None
    identity, changes = s.reader.archive.save(s.scope, info["manifest"], fields, info)
    old = dict(info, profile=identity, changes=changes)
    assert s.reader.compare(s.plan, s.frozen, old, trial=s.trial)["equivalence"] is None
    assert s.reader.expand(s.plan, s.frozen, old, 1, "MISSING_TERM")["comparison_only"]
    with pytest.raises(ValueError, match="PREVIEW_SCOPE"):
        preview(old, trial_checked=True)
    result = s.prepare()
    assert result["f04_comparison"]["decision"]["blockers"] == ["F04_BATCH_CHANGED"]
    assert s.reader.compare(s.plan, s.frozen, old)["exact"]


def test_private_text_and_wrong_owner_never_cross_into_preview(live):
    s = live
    s.reports["previous"]["periods"]["T1"]["support"] = "https://example.invalid/?token=private"
    assert s.prepare()["f04_comparison"]["decision"]["blockers"] == ["F04_PRIVATE_OUTPUT"]
    assert not s.reader.archive.root.exists()
    record = s.reader.positions(s.scope)
    s.service.shadow = replace(s.reader, positions=lambda _: dict(record, owner_hash=digest("foreign")))
    s.service.compare_input = False
    with pytest.raises(ValueError, match="HOLDING_OWNER"):
        s.prepare()


@pytest.mark.parametrize("value", [
    {"prior": {"accessToken": "no"}}, ["API_KEY=hidden"], {"key": "d:/local/file"},
    {"note": "https://example.invalid"}, {"log": "not here"}, {"body": "x"},
    {"value": "<script>text</script>"}, {"note": "Authorization: Bearer demo"},
    {"owner_user_id": 13}, {"nested": ["file:///some.txt"]}, {"a": "\\\\computer\\share\\field"},
])
def test_full_output_checked_before_slicing(value):
    with pytest.raises(ValueError, match="PRIVATE_OUTPUT"):
        safe_output(value)


def test_time_cutoff_does_not_promote_document_or_nav_or_unknown_section():
    at = "2026-12-17T07:00:00+08:00"
    data = dict(information_cutoff=at, documents=[dict(available_at=t, body="not shown") for t in
                (at, "2026-12-17T07:00:01+08:00", "2026-12-17", None)],
                nav=[dict(observed_at=at, nav_date=d) for d in ("2026-12-16", "2026-12-18", "-", "")],
                report={"endDate": "2026-09-30", "publishedDate": "2026-12-17"},
                facts={"a": dict(required_in_analysis=True)}, forecast_calendar_verified=False,
                market={"a": dict(source_ref="unbound")}, newly_added={"private": "not shown"})
    value = project_ordinary(data)
    assert value["nav_known"] == 1 and "report" not in value
    assert value["document_times"] == dict(before_or_at=1, unproved_or_late=3)
    assert value["required_facts"] == 1 and "not shown" not in canonical(value)
    assert "RECONCILE_DATES" in value["blockers"] and "RECONCILE_MARKET" in value["blockers"]
    assert verify_ordinary(data, value)["unmapped"] == 1
    for key in ("document_times", "required_facts", "counts", "sections", "blockers", "unmapped_hash"):
        bad = deepcopy(value)
        bad[key] = {} if isinstance(bad[key], dict) else []
        with pytest.raises(ValueError):
            verify_ordinary(data, bad)


def test_cli_controls(monkeypatch, capsys, tmp_path):
    import sys
    calls = []
    monkeypatch.setattr(fund_daily_ready, "lookup", lambda *a, **kw: calls.append(kw) or {"preview": True})
    args = ["test", "--comparison", str(tmp_path / "comparison.json"), "--fund-code", "002112"]
    monkeypatch.setattr(sys, "argv", args + ["--model-preview", "--packet-hash", digest("first")])
    fund_daily_ready.main()
    assert json.loads(capsys.readouterr().out) == {"preview": True}
    assert calls[0]["model_preview"] and calls[0]["packet_hash"] == digest("first")
    for invalid in (["test", "--model-preview"], args + ["--model-preview", "--number", "1", "--reason", "CONFLICT"]):
        monkeypatch.setattr(sys, "argv", invalid)
        with pytest.raises(SystemExit):
            fund_daily_ready.main()
    assert len(calls) == 1


def test_item_roundtrip_preserves_unrelated_risk_and_rejects_changed_reason(monkeypatch):
    from app.commands.fund_daily_f03_review import gap

    rows = [gap("coverage", "OCCURRED", {"T1": "UNKNOWN"}), gap("terms", "OCCURRED", {"rating": "LOWER"})]
    assert fund_stage5_review.replay_gaps("002112", rows)["effects"] == 14

    def changed(*args, **kwargs):
        value = preview(*args, **kwargs)
        value["templates"]["1"]["effects"]["T1"][2] = "改动"
        return value

    monkeypatch.setattr(fund_stage5_review, "preview", changed)
    with pytest.raises(ValueError, match="REPLAY_DIFFERENCE"):
        fund_stage5_review.replay_gaps("002112", rows)


def test_fixed_history_does_not_accept_other_inventory_or_missing_reviews(monkeypatch):
    with pytest.raises(ValueError, match="REPLAY_INCOMPLETE"):
        fund_stage5_review.compare({}, {}, dict(status="INCOMPLETE"))
    monkeypatch.setattr(fund_stage5_review, "load", lambda *args: {})
    with pytest.raises((KeyError, ValueError)):
        fund_stage5_review._fixed_inputs()
