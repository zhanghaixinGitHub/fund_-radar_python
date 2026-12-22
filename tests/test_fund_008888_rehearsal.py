"""只测程序边界。模拟输入不能生成真实演练文件或凭证。"""

import json
from copy import deepcopy
from datetime import timedelta
from types import SimpleNamespace

import pytest
from app.commands import fund_008888_rehearsal as cli
from app.services import fund_008888_rehearsal as flow
from app.services import fund_008888_rehearsal_model as model
from app.services.fund_daily_analysis import PERIODS
from app.services.fund_daily_topics import TOPICS


def _sample():
    source = dict(scope="ISOLATED_REPLAY", fund_code="008888", published=False, batch_key="batch",
                  signals={"market": [1]}, risk={"max_drawdown_pct": "-5.1"}, account={})
    basis = {name: dict(status="VERIFIED" if name == "breadth" else "LIMITED", summary=name)
             for name in TOPICS["008888"]}
    row = dict(direction="UP", confidence="LOW", support="已核样本偏强", against="回撤幅度较高",
               reason="观察市场覆盖", persistence="需要持续性", flip="样本下跌", gap="证据不全降低把握",
               support_ref="signals.market", counter_ref="risk.max_drawdown_pct", gap_effect="LOWER",
               gap_kind="EVIDENCE_GAP", topics={k: k for k in basis},
               gap_cases={k: dict(effect="LOWER", reason="降低把握") for k in basis if k != "breadth"})
    answer = dict(batch_key="batch", periods={h: deepcopy(row) for h in PERIODS},
                  advice=dict(decision="AVOID", new_funds="PAUSE", reason="待核", missing=["费用原件"],
                              reassessment_conditions=["补齐费用原件"]))
    return source, basis, answer


def test_full_topic_contract_and_confirmed_platform_cannot_be_prediction_reference():
    source, basis, answer = _sample()
    schema = model.schema(source, basis)
    assert set(schema["properties"]["periods"]["required"]) == set(PERIODS)
    assert "account" not in model.sources(source)
    result, analysis = model.validate(source, answer, basis)
    assert [r["horizon"] for r in result["periods"]] == list(PERIODS)
    assert set(analysis["T1"]["gap_cases"]) == {"risk", "operations", "flows"}
    assert "支付宝" in model.prompt_for(source, "支付宝", basis)
    assert all("account" not in r for r in model.sources(source))
    assert model.prompt_for(source, None, basis) != model.prompt_for(source, "支付宝", basis)


@pytest.mark.parametrize("bad", ["periods", "topics", "reverse", "missing", "counter", "duplicate", "approval"])
def test_required_evidence_and_direction(bad):
    source, basis, answer = _sample()
    row = answer["periods"]["M6_V1"]
    if bad == "periods":
        answer["periods"].pop("T1")
    elif bad == "topics":
        row["topics"].pop("risk")
    elif bad == "reverse":
        row["gap_cases"]["flows"]["effect"] = "REVERSES"
    elif bad == "missing":
        row["gap_cases"].pop("risk")
    elif bad == "counter":
        row["counter_ref"] = "account.cash"
    elif bad == "duplicate":
        row["counter_ref"] = row["support_ref"]
    else:
        answer["advice"]["verified"] = True
    with pytest.raises(ValueError):
        model.validate(source, answer, basis)


def test_unresolved_stays_unresolved():
    source, basis, answer = _sample()
    item = answer["periods"]["M6_V1"]
    item.update(direction="UNRESOLVED", gap_effect="REVERSES")
    item["gap_cases"]["risk"]["effect"] = "UNKNOWN"
    result, _ = model.validate(source, answer, basis)
    assert model._validate(source, result)["conditional_periods"] == 3
    assert not model._validate(source, result)["accepted"]


def _events(*, usage=None, extra=()):
    rows = [dict(type="thread.started"), dict(type="turn.started"), *extra,
            dict(type="item.completed", item=dict(type="agent_message", text='{"ok":true}')),
            dict(type="turn.completed", usage=usage or dict(input_tokens=18000, cached_input_tokens=12345,
                                                            output_tokens=891))]
    return b"\n".join(json.dumps(r).encode() for r in rows)


def test_measure_once_including_cache():
    answer, measured = model._events(_events())
    assert answer["ok"] and measured["total_tokens"] == 18891
    assert not measured["stop_new_work"] and not measured["warning"]
    for amount in (200000, 300000):
        _, measured = model._events(_events(usage=dict(input_tokens=amount - 1, cached_input_tokens=10,
                                                     output_tokens=1)))
        assert measured["warning"] and measured["stop_new_work"] is (amount == 300000)


@pytest.mark.parametrize("event", [dict(type="item.started", item=dict(type="command_execution")),
                                   dict(type="turn.failed"), dict(type="turn.completed", usage={}),
                                   dict(type="item.completed", item=dict(type="agent_message", text="{}"))])
def test_unexpected_events_cannot_be_used(event):
    with pytest.raises(ValueError):
        model._events(_events(extra=[event]))


@pytest.mark.parametrize("counts", [(1, 2, 3), (4, 3, 0), (-1, 0, 1), (4, False, 3)])
def test_unverified_usage(counts):
    with pytest.raises(ValueError, match="METER"):
        keys = ("input_tokens", "cached_input_tokens", "output_tokens")
        model._events(_events(usage=dict(zip(keys, counts, strict=True))))


def test_cli_does_not_report_blocked_as_passed(monkeypatch, capsys):
    def blocked(*args):
        return dict(passed=False, published=False)

    monkeypatch.setattr(cli, "run", blocked)
    monkeypatch.setattr(cli, "brief", lambda x: x)
    assert cli.main(["run", "--day", "2026-12-21"]) == 3
    assert not json.loads(capsys.readouterr().out)["passed"]


def test_verify_never_calls_model(monkeypatch, tmp_path):
    monkeypatch.setattr(flow.trial, "folder", lambda *a: tmp_path)
    monkeypatch.setattr(model, "invoke", lambda *a, **kw: pytest.fail("复验不能调用模型"))
    monkeypatch.setattr(flow, "_evaluate", lambda day, name, create: dict(created=create))
    assert not flow.verify("2026-12-21", "unique-id")["created"]


@pytest.mark.parametrize("name", flow.STEPS)
def test_every_missing_step_blocks_even_if_external_flag_true(name):
    statuses = {k: dict(passed=True, status="PASSED") for k in flow.STEPS}
    statuses[name] = dict(passed=False, status="NOT_REACHED")
    check = flow._conclusion(dict(checks=statuses, passed=True, blockers=[]), dict(total_tokens=42000), 80, 22)
    assert not check["passed"] and check["not_reached"] == [name]


def test_budgets_use_whole_rehearsal_and_cannot_mask_missing_receipts():
    business = dict(checks={k: dict(passed=True, status="PASSED") for k in flow.STEPS}, passed=True, blockers=[])
    assert flow._conclusion(business, dict(total_tokens=299999), 1800, 1799)["passed"]
    check = flow._conclusion(business, dict(total_tokens=300000), 7200, 1800)
    assert set(check["blockers"]) == {"TOKEN_LIMIT", "SUPPLEMENT_TIMEOUT", "RUNTIME_LIMIT", "NORMAL_DAY_TIME"}


def test_sandbox_model_invocation_no_user_content_in_args(tmp_path, monkeypatch):
    if tmp_path.drive.upper() != "D:":
        pytest.skip("只允许 D 盘暂存")
    source, basis, _ = _sample()
    monkeypatch.setattr(model, "PROJECT", tmp_path / "03-python")
    monkeypatch.setattr(model.shutil, "which", lambda exe: exe)
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))

    def run(args, **opts):
        assert "--ephemeral" in args and args[args.index("--sandbox") + 1] == "read-only"
        assert args[args.index("-m") + 1] == model.MODEL
        assert "支付宝" not in str(args) and "支付宝" in opts["input"].decode()
        assert opts["cwd"].parent == tmp_path and "CODEX_THREAD_ID" not in opts["env"]
        return SimpleNamespace(returncode=0, stdout=_events())

    monkeypatch.setattr(model.subprocess, "run", run)
    result = model.invoke(source, channel="支付宝", timeout=60, basis=basis)
    assert result["usage"]["total_tokens"] == 18891


DAY = "2026-12-21"


def _forbidden(*args, **kwargs):
    pytest.fail("不应发生调用或写入")


@pytest.mark.parametrize("ready, account", [(False, False), (False, True), (True, False), (True, True)])
def test_precheck_uses_both_real_gates_without_model(monkeypatch, capsys, ready, account):
    original = iter(["version", "version"])
    monkeypatch.setattr(flow, "_original", lambda d: ({}, {}, next(original)))
    monkeypatch.setattr(flow, "_plan", lambda *a: dict(ready=ready, expected=14, verified=14 if ready else 0))
    monkeypatch.setattr(flow, "inspect_account", lambda *a, **kw: dict(
        verified=account, gaps={} if account else {"advice_conditions.fees": "缺实际费率"}))
    monkeypatch.setattr(model, "invoke", _forbidden)
    monkeypatch.setattr(flow.trial, "start", _forbidden)
    assert cli.main(["precheck", "--day", DAY]) == (0 if account and ready else 3)
    output = json.loads(capsys.readouterr().out)
    assert output["model_calls"] == 0 and not output["accepted"] and not output["passed"]
    assert bool(output["reasons"]) is not (ready and account)
    assert output["prerequisites_met"] == (account and ready)


def test_blocked_run_does_not_open_directory_or_consume_tokens(tmp_path, monkeypatch):
    monkeypatch.setattr(flow.trial, "folder", lambda name, day: tmp_path / name)
    monkeypatch.setattr(flow, "precheck", lambda day: dict(prerequisites_met=False, passed=False, model_calls=0))
    monkeypatch.setattr(flow.trial, "start", _forbidden)
    monkeypatch.setattr(model, "invoke", _forbidden)
    assert flow.run(DAY, "blocked")["model_calls"] == 0
    assert not list(tmp_path.iterdir())


def test_diagnostic_model_is_once_and_precheck_bound(tmp_path, monkeypatch):
    root = tmp_path / "fresh"
    calls = []
    before = dict(prerequisites_met=False, original="same")
    packet = dict(original="same", model=dict(cutoff=DAY), started_at=flow.now().isoformat())
    monkeypatch.setattr(flow, "precheck", lambda day: before)
    monkeypatch.setattr(flow.trial, "folder", lambda name, day: root)
    monkeypatch.setattr(flow.trial, "start", lambda *a, **kw: root.mkdir())
    monkeypatch.setattr(flow, "_bound", lambda *a: (root, packet, tmp_path))
    monkeypatch.setattr(model, "basis_for", lambda stage: {"risk": "limited"})
    monkeypatch.setattr(flow, "reference_terms", lambda *a: None)
    monkeypatch.setattr(model, "invoke", lambda *a, **kw: calls.append(kw) or {})
    monkeypatch.setattr(flow, "_save", lambda path, name, data: calls.append((path, name, data)))
    monkeypatch.setattr(flow, "_evaluate", lambda *a, **kw: calls.append(kw) or dict(passed=False))
    assert not flow.run(DAY, "fresh", review_blocked=True)["passed"]
    assert len(calls) == 3 and calls[0]["channel"] == "支付宝" and calls[0]["timeout"] <= 7200
    assert calls[1] == (root, "model-response.json", {"precheck": before}) and calls[2] == dict(create=True)
    with pytest.raises(ValueError, match="DUPLICATE_RUN"):
        flow.run(DAY, "fresh", review_blocked=True)
    assert len(calls) == 3


@pytest.mark.parametrize("state", ["waiting", "missing", "expired", "finished"])
def test_complete_saved_cannot_retry_or_reset_clock(tmp_path, monkeypatch, state):
    fixed = flow.now()
    start = fixed - timedelta(seconds=7200 if state == "expired" else 100)
    monkeypatch.setattr(flow, "now", lambda: fixed)
    monkeypatch.setattr(flow, "_bound", lambda *args: (tmp_path, {"started_at": start.isoformat()}, None))
    monkeypatch.setattr(model, "invoke", _forbidden)
    monkeypatch.setattr(flow.trial, "start", _forbidden)
    if state != "missing":
        (tmp_path / "model-response.json").touch()
    if state == "finished":
        (tmp_path / "validation.json").touch()
    if state == "waiting":
        monkeypatch.setattr(flow, "_evaluate", lambda *args, create: create)
        assert flow.complete_saved(DAY, "test")
    else:
        monkeypatch.setattr(flow, "_evaluate", _forbidden)
        with pytest.raises(ValueError, match="RUNTIME_LIMIT" if state == "expired" else "NOT_PENDING"):
            flow.complete_saved(DAY, "test")


def test_archived_topic_order_and_changed_source(monkeypatch, tmp_path):
    source, _, answer = _sample()
    # 输入来自原清单，存盘后 JSON 会把键名排序。只能容忍键顺序差异。
    rows = [dict(fund_code="008888", field="analysis_" + key, summary=key, attempted_at="time",
                 evidence_sha256="a" * 64,
                 status=next(iter(model.VERIFIED_SOURCE_RESULTS)) if key == "breadth" else "REVIEW_REQUIRED")
            for key in ("risk", "breadth", "operations", "flows")]
    monkeypatch.setattr(model, "read", lambda path: {"items": rows})
    basis = model.basis_for(tmp_path)
    stamp = flow.now().isoformat()
    packet = dict(model=source, ready_at=stamp)
    response = dict(model_hash=flow.digest(source), channel="支付宝", requested_model=model.MODEL,
                    provider="codex_exec", reasoning_effort=model.EFFORT, started_at=stamp, ended_at=stamp,
                    request_digest=flow.digest(model.prompt_for(source, "支付宝", basis)),
                    usage=model._events(_events())[1],
                    answer=answer, topic_basis=json.loads(json.dumps(basis, sort_keys=True)))
    assert list(response["topic_basis"]) != list(basis)
    assert flow._review(packet, response, tmp_path)[0]["batch_key"] == "batch"
    source["cutoff"] = DAY
    terms = dict(platform="支付宝", advice_only=True, execution_approved=False)
    monkeypatch.setattr(flow, "reference_terms", lambda *a: terms)
    response.update(advice_reference=json.loads(json.dumps(terms, sort_keys=True)), model_hash=flow.digest(source),
                    request_digest=flow.digest(model.prompt_for(source, "支付宝", basis, terms)))
    assert flow._review(packet, response, tmp_path)[0]["batch_key"] == "batch"
    response["advice_reference"]["execution_approved"] = True
    with pytest.raises(ValueError, match="TERMS_CHANGED"):
        flow._review(packet, response, tmp_path)
    response["topic_basis"]["risk"]["summary"] = "被替换"
    with pytest.raises(ValueError, match="TOPIC_VERSION"):
        flow._review(packet, response, tmp_path)


def test_verify_refuses_changed_report_without_writing(monkeypatch, tmp_path):
    monkeypatch.setattr(flow.trial, "folder", lambda *a: tmp_path)
    stage = tmp_path / "stage"
    stamp = flow.now().isoformat()
    packet = dict(original="source", evidence_hash="proof", started_at=stamp, timing={"through_supplement_seconds": 0},
                  model=dict(cutoff=stamp))
    result, analysis = {"result": "saved"}, {}
    checks = {k: dict(passed=False, status="BLOCKED") for k in flow.STEPS}
    business = dict(passed=False, blockers=["INCOMPLETE"], checks=checks)
    files = {"model-response.json": dict(usage=dict(total_tokens=1), seconds=0, requested_model=model.MODEL,
                                         reasoning_effort=model.EFFORT, ended_at=stamp),
             "review.json": dict(result=result, reviewed_at=stamp), "run.json": {}}
    monkeypatch.setattr(flow, "now", lambda: flow.datetime.fromisoformat(stamp))
    monkeypatch.setattr(flow, "_bound", lambda *a: (tmp_path, packet, stage))
    monkeypatch.setattr(flow, "_review", lambda *a: (result, analysis))
    monkeypatch.setattr(flow, "read", lambda path: files[path.name])
    monkeypatch.setattr(flow.trial, "verify", lambda *a, **kw: dict(original_unchanged=True))
    monkeypatch.setattr(flow.trial, "_original_for", lambda day: "source")
    monkeypatch.setattr(flow.trial, "retained_evidence", lambda *a, **kw: stage)
    monkeypatch.setattr(flow.trial, "finish", _forbidden)
    monkeypatch.setattr(model, "invoke", _forbidden)
    monkeypatch.setattr(flow, "inspect_account", lambda *a, **kw: dict(checked_at=stamp))
    monkeypatch.setattr(flow, "assess", lambda *a, **kw: business)
    monkeypatch.setattr(flow, "_save", lambda root, name, data: files.update({name: deepcopy(data)}))
    (tmp_path / "review.json").touch()
    report = flow._evaluate(DAY, "test", create=True)
    monkeypatch.setattr(flow, "_save", _forbidden)
    assert not report["passed"] and flow.verify(DAY, "test") == report
    for field, value in (("published", True), ("passed", True), ("orders", 1), ("checks", {}), ("usage", {})):
        files["validation.json"] = dict(report, **{field: value})
        with pytest.raises(ValueError, match="STALE|DECISION_CHANGED"):
            flow.verify(DAY, "test")


def test_strict_input_uses_only_current_frozen_sources(monkeypatch, tmp_path):
    from app.services import daily_shared_freeze, prediction_trial_v2

    directory = tmp_path / "original"
    scope = SimpleNamespace(owner_hash="owner", batch_id="job")
    data = {"analysis_hash": "same"}
    restored = dict(batch_id="job", f03_research=data)
    state = dict(window={"date": DAY})
    plan = SimpleNamespace(replay=lambda _: (None, None, restored))
    assert flow._frozen_source(directory, state, scope, plan, data) is None
    base = directory / "analysis" / "008888" / "version" / "sources"
    base.mkdir(parents=True)
    (base / "freeze-summary.json").touch()
    frozen = dict(window=state["window"], frozen_count=1, owner_hash="owner",
                  selection_path=str(base / "selection.json"),
                  funds=[dict(fund_code="008888", evidence_manifest="proof", packet_hashes=dict.fromkeys(PERIODS))])
    manifest = dict(selection=[dict(fund_code="008888")], inventory=dict(owner_hash="owner"),
                    production_publication=False)
    files = {"freeze-summary.json": frozen, "run.json": state, "manifest.json": manifest}
    monkeypatch.setattr(flow, "read", lambda path: files[path.name])
    monkeypatch.setattr(flow, "scope_of", lambda _: scope)
    monkeypatch.setattr(flow, "directory_for", lambda _: directory)
    monkeypatch.setattr(daily_shared_freeze, "verify_saved", lambda *args, **kw: None)
    proof = flow._frozen_source(directory, state, scope, plan, data)
    output = tmp_path / "rehearsal"
    calls = []
    monkeypatch.setattr(flow, "check_storage", lambda: None)
    monkeypatch.setattr(prediction_trial_v2, "current_holdings", lambda: dict(
        owner_hash="owner", scope=["008888", "017437"], profiles=[dict(fund_code=k) for k in ("017437", "008888")]))
    monkeypatch.setattr(prediction_trial_v2, "prepare_trial", lambda path, src, holdings: calls.append(
        (path, src, holdings["scope"])))
    packet = dict(source_ready=True, source_path=str(base / "funds" / "008888" / "T1/input.json"),
                  periods=dict.fromkeys(PERIODS))
    monkeypatch.setattr(prediction_trial_v2, "checked_input", lambda *args: (packet, restored))
    value = flow._strict_input(output, DAY, proof, create=True)
    assert calls == [(output / "analysis" / "008888" / flow.digest(frozen) / "trial",
                      base / "selection.json", ["008888"])]
    assert flow._strict_input(output, DAY, proof, create=False) == value and len(calls) == 1
    packet["source_path"] = str(directory / "different.json")
    with pytest.raises(ValueError, match="STRICT_INPUT"):
        flow._strict_input(output, DAY, proof, create=False)
    restored["batch_id"] = "other-job"
    with pytest.raises(ValueError, match="SOURCE_PLAN"):
        flow._frozen_source(directory, state, scope, plan, data)


def test_failed_model_keeps_meter_but_never_tool_args_or_answer(tmp_path, monkeypatch):
    event = dict(type="item.completed", item=dict(type="command_execution", arguments="secret", output="private"))
    data = _events(extra=[event])
    with pytest.raises(ValueError, match="UNEXPECTED_TOOL"):
        model._events(data)
    failure = model.failure_receipt(data, "REHEARSAL_MODEL_UNEXPECTED_TOOL", {})
    assert failure["usage_verified"] and failure["usage"]["total_tokens"] == 18891
    assert failure["unexpected"] == ["command_execution"] and failure["stop_new_work"]
    assert not any(word in str(failure) for word in ("secret", "private", "answer"))
    for invalid in (b"", data + b"\nbroken", data + b"\n" + data):
        other = model.failure_receipt(invalid, "FAILED", {})
        assert other["usage"] is None and not other["usage_verified"] and other["stop_new_work"]
    monkeypatch.setattr(flow.trial, "folder", lambda *a: tmp_path)
    monkeypatch.setattr(flow, "_bound", lambda *a: (tmp_path, dict(original="old", model_hash=flow.digest({})), None))
    monkeypatch.setattr(flow, "_evaluate", _forbidden)
    monkeypatch.setattr(model, "invoke", _forbidden)
    failure.update(trial="err", day=DAY, original="old")
    (tmp_path / "model-failure.json").touch()
    monkeypatch.setattr(flow, "read", lambda path: failure)
    assert flow.verify(DAY, "err")["model_failure"]
    failure["passed"] = True
    with pytest.raises(ValueError, match="FAILURE_BINDING"):
        flow.verify(DAY, "err")
