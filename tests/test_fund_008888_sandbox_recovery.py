"""故障续接只限原批次的纯策略失败，旧报告与三条存档必须逐项匹配。"""

from datetime import timedelta

import pytest
from app.services import fund_008888_sandbox_recovery as recovery
from app.services import fund_008888_sandbox_release_store as store
from app.services import fund_008888_sandbox_run as run
from app.services.direction_1d_protocol import digest
from app.services.fund_exposure_common import now


def _fixture(tmp_path, monkeypatch):
    start = dict(formal=False, job_id="isolated", fund_code="008888", trial="abc", day="2026-12-22",
                 started_at=(now() - timedelta(minutes=1)).isoformat())
    prepared = dict(state=dict(sandbox_only=True))
    validation = dict(start, passed=False, published=False, execution_approved=False, orders=0, read_back=True,
                      prepared_hash=digest(prepared), finished_at=now().isoformat(), model_hash=digest({"a": 1}),
                      blockers=["FRESH_JAVA_POLICY_FAILED"], stages=dict(
                          rating="PASSED", publication="PASSED", advice="BLOCKED", page="NOT_REACHED",
                          business="NOT_REACHED", verify="NOT_REACHED", finish="NOT_REACHED"))
    data = dict(passed=False, published=False, formal=False, execution_approved=False, receipt_hashes={},
                blockers=validation["blockers"], steps={k: dict(status=x) for k, x in validation["stages"].items()},
                store_hashes=dict(rating="r", forecast="f", presentation="p"))
    data["steps"]["advice"]["issue"] = data["blockers"][0]
    data["binding_hash"] = digest([prepared["state"], data])
    validation["verification_hash"] = digest(dict(data, read_back=True))
    for name, value in [("model-response", {"a": 1}), ("delivery", data), ("validation", validation)]:
        run._record(tmp_path / (name + ".json"), value)
    monkeypatch.setattr(run, "binding", lambda *_: (start, prepared, prepared["state"]))
    monkeypatch.setattr(run, "guard", lambda *_: None)
    return start, prepared, data


def test_resume_is_once_and_binds_archived_rows(tmp_path, monkeypatch):
    start, prepared, data = _fixture(tmp_path, monkeypatch)
    assert recovery.artifact(tmp_path, "validation.json") == tmp_path / "validation.json"
    recovery.begin(tmp_path)
    assert recovery.artifact(tmp_path, "validation.json") == tmp_path / "validation-after-advice.json"
    assert recovery.prior(tmp_path, start, prepared, None) == data
    with pytest.raises(ValueError, match="RECOVERY_USED"):
        recovery.begin(tmp_path)
    new = dict(data, recovered_from=digest(data), store_hashes=dict(data["store_hashes"], advice="a"))
    assert recovery.prior(tmp_path, start, prepared, new) == data
    new["store_hashes"]["forecast"] = "replacement"
    with pytest.raises(ValueError, match="RECOVERY_ROWS"):
        recovery.prior(tmp_path, start, prepared, new)


@pytest.mark.parametrize("change", ["job", "published", "model", "blocker", "stage", "extra", "receipt", "order"])
def test_reject_other_interruptions(tmp_path, monkeypatch, change):
    start, prepared, data = _fixture(tmp_path, monkeypatch)
    validation = recovery.read(tmp_path / "validation.json")
    if change == "job":
        start["job_id"] = "other"
    elif change == "published":
        data["published"] = True
    elif change == "model":
        validation["model_hash"] = "new"
    elif change == "blocker":
        validation["blockers"] = data["blockers"] = ["FRESH_HOLDING_CHANGED"]
    elif change == "stage":
        data["steps"]["page"]["status"] = validation["stages"]["page"] = "PASSED"
    elif change == "extra":
        data["store_hashes"]["advice"] = "exists"
    elif change == "receipt":
        data["receipt_hashes"]["commander.json"] = "exists"
    else:
        validation["orders"] = 1
    data.pop("binding_hash")
    data["binding_hash"] = digest([prepared["state"], data])
    validation["verification_hash"] = digest(dict(data, read_back=True))
    files = {"delivery.json": data, "validation.json": validation, "model-response.json": {"a": 1}}
    monkeypatch.setattr(recovery, "read", lambda p: files[p.name])
    with pytest.raises(ValueError, match="RECOVERY_(BINDING|STAGE)"):
        recovery.begin(tmp_path)
    assert not (tmp_path / recovery.MARKER).exists()


def test_advice_append_preserves_read_only_rows(tmp_path, monkeypatch):
    monkeypatch.setattr(store, "bound", lambda *_: None)
    monkeypatch.setattr(store, "identity", lambda _: {"job_id": "this-run"})
    original = store.Storage(tmp_path, {})
    for key in ("rating", "forecast", "presentation"):
        original.insert(key, {"v": key})
    same = store.Storage(tmp_path, {}, expected=original.hashes)
    with pytest.raises(ValueError, match="STORE_READ_ONLY"):
        same.insert("advice", {})
    same.allow_advice = True
    with pytest.raises(ValueError, match="STORE_READ_ONLY"):
        same.insert("presentation", {})
    assert same.insert("advice", {"v": "ok"}) == {"v": "ok"}
    with pytest.raises(ValueError, match="STORE_READ_ONLY"):
        same.insert("advice", {})
    assert all(same.load(k) == original.load(k) for k in original.hashes)


def test_closed_replay_uses_checked_state_and_original_preparation(tmp_path, monkeypatch):
    original = {"status": "READY_FOR_DISPATCH"}
    current = dict(original, status="CLOSED", commander_status="SUCCEEDED")
    prepared = dict(state=original, sources=dict(verified=True, total=14, checked=14))
    receipt = dict(prompt_version=2)

    def binding(root, *, closed):
        assert closed
        return receipt, prepared, current

    def comparisons(batch, copy, context):
        assert copy["state"] == current and prepared["state"] == original
        return {"proof": True}

    monkeypatch.setattr(run, "binding", binding)
    monkeypatch.setattr(run.sources, "verify", lambda batch, state: prepared["sources"])
    monkeypatch.setattr(run, "freeze", lambda *a, **kw: (tmp_path, {}, {}))
    monkeypatch.setattr(run.review, "comparisons", comparisons)
    monkeypatch.setattr(run.review, "review_input", lambda *a: {})
    monkeypatch.setattr(run.review, "schema", lambda *a, **kw: {})
    monkeypatch.setattr(run.review, "prompt", lambda context: "review")
    expected = dict(context=dict(comparisons=dict(proof=True)), request_hash=digest("review" + run.ADVICE_RULE),
                    schema_hash=digest({}), start_hash=digest(receipt), prepare_hash=digest(prepared),
                    packet_hash=digest({}))
    run._record(tmp_path / "review-input.json", expected)
    assert run.strict(tmp_path, create=False, closed=True)[-1] == expected["context"]
    assert prepared["state"] == original
