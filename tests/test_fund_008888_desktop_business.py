"""临时目录中的联合提交凭据。无真实模型、网络或正式数据写入。"""

import json
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest
from app.services import fund_008888_desktop_business as desktop
from app.services import fund_008888_joint as joint
from app.services import fund_008888_sandbox_run as flow
from app.services.direction_1d_protocol import digest
from app.services.fund_exposure_common import save

AT = datetime.fromisoformat("2026-12-23T09:00:00+08:00")


def when(seconds):
    return (AT + timedelta(seconds=seconds)).isoformat()


@pytest.fixture
def sample(tmp_path, monkeypatch):
    monkeypatch.setattr(desktop.start, "DAY", AT.date())
    monkeypatch.setattr(desktop, "now", lambda: AT + timedelta(seconds=250))
    monkeypatch.setattr(flow, "now", desktop.now)
    monkeypatch.setattr(joint, "question", lambda context: "joint-" + context["batch"])
    monkeypatch.setattr(flow.review, "prompt", lambda context: "old-" + context["batch"])
    monkeypatch.setattr(flow.review, "schema", lambda *a, **kw: {"type": "object"})
    monkeypatch.setattr(flow.model, "run_model", lambda *a, **k: pytest.fail("禁止额外调用模型"))
    root = tmp_path / "trial"
    root.mkdir()
    work = tmp_path / "work"
    work.mkdir()
    thread = "isolated-session"
    monkeypatch.setenv("CODEX_THREAD_ID", thread)
    monkeypatch.setenv("DISPATCH_EPOCH", str(AT.timestamp()))
    ticket = dict(thread_id=thread, identity={"scope": ["008888"]}, day="2026-12-23", armed_at=when(12),
                  run_dir=str(work / "run"))
    receipt = dict(trial=root.name, formal=False, day=ticket["day"], fund_code="008888", started_at=when(15),
                   job_id="batch-a", window={"deadline_at": when(7200)}, prompt_version=4)
    context = dict(batch="frozen-batch-a")
    marker = dict(provider=desktop.PROVIDER, trial=root.name, job_id=receipt["job_id"], start_hash=digest(receipt),
                  binding=joint._binding(ticket), session_hash=digest(thread), started_at=when(100),
                  batch=context["batch"], request=digest(joint.question(context)))
    answer = dict(batch=context["batch"], classification="隔离检查")
    packet = dict(binding=marker["binding"], context=context, question_hash=marker["request"])
    claim = dict(binding=marker["binding"], at=when(210), packet_hash=digest(packet), answer_hash=digest(answer))
    # 仅用于单测的四条独立计数。最后一条是等待，不能将前三条累计或第四条用量记到审阅。
    records = [dict(at=when(t), usage=dict(input_tokens=10 * i, cached_input_tokens=i, output_tokens=i,
                                           total_tokens=11 * i), cumulative=11 * i * (i + 1) // 2)
               for i, t in enumerate((2, 8, 200, 205), 1)]
    raw = dict(thread_id=thread, model=flow.model.MODEL, effort=flow.model.EFFORT, records=records)
    (work / "review-index.txt").write_text("3")
    (work / "usage.json").write_text(json.dumps(raw))
    info = dict(delivery_allowed=True, meter="OBSERVED", stop_new_work=False, events=4, total_tokens=110)
    meter = desktop._usage(work, ticket, lambda: info)
    evidence = dict(submission=claim, marker_hash=digest(marker), usage=meter)
    result = desktop._response(root, receipt, context, marker, evidence, answer)
    frozen = dict(context=context, request_hash=digest(flow.review.prompt(context) + flow.ADVICE_RULE),
                  schema_hash=digest(flow.review.schema(context, compact=True)))
    return SimpleNamespace(root=root, work=work, info=info, raw=raw, ticket=ticket, evidence=evidence,
                           result=result, marker=marker, receipt=receipt, context=context, frozen=frozen)


@pytest.mark.parametrize("bad", ["none", "model", "reasoning", "answer", "session", "old", "batch",
                                 "request", "source", "counter", "index", "start", "submission", "limit"])
def test_native_response_must_replay_identically_without_extra_call(sample, bad):
    case = sample
    meter = case.evidence["usage"]
    assert case.result["usage"]["total_tokens"] == 33 and case.result["ended_at"] == when(200)
    if bad == "model":
        case.result["requested_model"] = "changed"
    elif bad == "reasoning":
        meter["effort"] = "low"
    elif bad == "answer":
        case.result["answer"]["classification"] = "改写"
    elif bad == "session":
        meter["session_hash"] = digest("other")
    elif bad == "old":
        meter["records"][0]["at"] = when(-60)
    elif bad == "batch":
        case.marker["job_id"] = "batch-b"
    elif bad == "request":
        case.marker["request"] = digest("other")
    elif bad == "source":
        case.result["provider"] = "codex_exec"
    elif bad == "counter":
        meter["records"][1]["cumulative"] += 1
    elif bad == "index":
        meter["review_index"] = 2
    elif bad == "start":
        case.marker["started_at"] = when(201)
    elif bad == "submission":
        case.evidence["submission"]["binding"] = digest("other")
    elif bad == "limit":
        meter["total_tokens"] = flow.LIMIT
    for name, data in (("model-start", case.marker), ("review-input", case.frozen),
                       ("model-response", case.result), ("desktop-review", case.evidence)):
        save(case.root / f"{name}.json", data, share_materials=False)
    if bad == "none":
        assert flow._model_answer(case.root, case.receipt, case.context, create=True) == case.result
    else:
        with pytest.raises(ValueError, match="DESKTOP"):
            flow._model_answer(case.root, case.receipt, case.context, create=False)


@pytest.mark.parametrize("bad", ["missing_index", "thread", "model", "events", "total", "paused", "closed"])
def test_native_file_cannot_override_guard_or_origin(sample, bad):
    case = sample
    if bad == "missing_index":
        (case.work / "review-index.txt").unlink()
    elif bad == "thread":
        case.raw["thread_id"] = "other"
    elif bad == "model":
        case.raw["model"] = "changed"
    elif bad == "events":
        case.info["events"] = 3
    elif bad == "total":
        case.info["total_tokens"] += 1
    elif bad == "paused":
        case.info["stop_new_work"] = True
    else:
        case.info["delivery_allowed"] = False
    (case.work / "usage.json").write_text(json.dumps(case.raw))
    with pytest.raises(ValueError, match="DESKTOP"):
        desktop._usage(case.work, case.ticket, lambda: case.info)


def test_submission_before_pending_wait_uses_third_measurement(sample):
    case = sample
    (case.work / "review-index.txt").unlink()
    case.raw["records"].pop()
    case.info.update(events=3, total_tokens=66)
    (case.work / "usage.json").write_text(json.dumps(case.raw))
    meter = desktop._usage(case.work, case.ticket, lambda: case.info)
    assert desktop._review_event(meter, case.marker) == case.raw["records"][-1]
