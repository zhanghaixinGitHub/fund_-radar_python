"""计量仅合并当前演练的独立回执。"""

from datetime import datetime, timedelta

import pytest
from app.services import fund_008888_sandbox_usage as usage
from app.services.direction_1d_protocol import digest


@pytest.fixture
def inputs(tmp_path, monkeypatch):
    start = datetime.fromisoformat("2026-12-22T08:00:00+08:00")

    def at(n):
        return (start + timedelta(seconds=n)).isoformat()

    records = dict(start=dict(formal=False, day="2026-12-22", trial=tmp_path.name, started_at=at(0),
                              fund_code="008888", job_id="job"))
    for i, (_, name) in enumerate(usage.STEPS):
        tokens = usage._meter(dict(input_tokens=100 + i, output_tokens=10, cached_input_tokens=80))
        moment = i * 10 + 1
        marker = dict(request=name, formal=False, model_hash="input", job_id="job",
                      started_at=at(moment), at=at(moment), trial=tmp_path.name)
        records[name + "-start"] = marker
        reply = dict(usage=tokens, request_digest=name, provider="codex_exec", requested_model=usage.MODEL,
                     reasoning_effort=usage.EFFORT, model_hash="input",
                     started_at=at(moment + 1), ended_at=at(moment + 2))
        records["model-response" if name == "model" else name] = reply
    review = records["model-response"]
    records["validation"] = dict(trial=tmp_path.name, job_id="job", formal=False, usage=review["usage"],
                                 model_hash=digest(review), finished_at=at(16))
    for name in records:
        (tmp_path / (name + ".json")).touch()
    monkeypatch.setattr(usage, "folder", lambda *_: tmp_path)
    monkeypatch.setattr(usage, "read", lambda path: records[path.stem])
    return tmp_path, records


def test_includes_outer_calls_and_never_adds_cache_or_replayed_meter_twice(inputs):
    root, _ = inputs
    (root / "start-audit.json").touch()
    result = usage.round_usage(root)
    assert result["calls"] == 3 and result["elapsed_seconds"] == 23
    assert result["totals"] == dict(input_tokens=303, cached_input_tokens=240, uncached_input=63, output_tokens=30,
                                    total_tokens=333, warning=False, stop_new_work=False)
    assert not result["formal"] and not result["desktop_meter"]


@pytest.mark.parametrize("fault", ["late", "foreign", "no_close", "repeat", "tamper", "failed"])
def test_incomplete_or_mixed_round_cannot_report_verified_total(inputs, fault):
    root, records = inputs
    if fault == "late":
        records["host-open"]["ended_at"] = records["host-close"]["ended_at"]
    if fault == "foreign":
        records["host-close-start"]["job_id"] = "another"
    if fault == "no_close":
        (root / "host-close.json").unlink()
    if fault == "repeat":
        records["host-close"] = records["host-open"]
    if fault == "tamper":
        records["model-response"]["usage"]["total_tokens"] += 1
    if fault == "failed":
        (root / "host-open-failure.json").touch()
    with pytest.raises(ValueError):
        usage.round_usage(root)
