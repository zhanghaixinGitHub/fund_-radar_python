"""只在 D 盘空目录内联测，不使用真实账户、回调或任何在线数据。"""

from copy import deepcopy

import pytest
from app.services import fund_stage6_close as close
from app.services import fund_stage6_release as release
from app.services.direction_1d_protocol import digest

from test_fund_stage6_pipeline import case as case
from test_fund_stage6_pipeline import collect
from test_fund_stage6_pipeline import controlled as controlled
from test_fund_stage6_pipeline import linked as linked
from test_fund_stage6_pipeline import sample as sample


@pytest.fixture
def prepared(linked, tmp_path_factory):
    source = collect(linked)["positive"]
    keys = {k: source[k] for k in ("owner_hash", "batch_id", "cutoff")}
    handoff = release.handoff(linked.code, inputs=source, **keys)
    args = dict(code=linked.code, **keys, handoff=handoff, verified=True,
                release_hash=handoff["summary"]["release_hash"], release_id=handoff["summary"]["release_id"])

    def run(**changes):
        return close.run(**{**args, "directory": tmp_path_factory.mktemp("t"), **changes})

    return run, handoff


def test_same_release_verify_finish_and_callback(prepared):
    run, handoff = prepared
    before = deepcopy(handoff)
    got = run()
    assert got["status"] == "SIMULATED_CONFIRMED", got
    assert got["verify"] and got["finish"] and got["final"] and got["model"] == "MATCH"
    assert got["timely"] and got["configured"] and got["event_confirmed"] and not got["blockers"]
    assert got["callback"] == "ACCEPTED" and got["before_finish"] != "ACCEPTED"
    assert got["binding"] == before["summary"]["binding"] and got["release_hash"] == before["summary"]["release_hash"]
    assert got["simulation"] and not got["real_end_verified"] and not got["evidence_eligible"]
    assert got["production_accepted"] == 0 and handoff == before


def test_no_release_no_finish_even_after_repeat(prepared):
    run, _ = prepared
    got = run(verified=False, release_id=None, release_hash=None, handoff=None, scenario="no_progress")
    assert got["status"] == "BLOCKED" and not got["verify"] and not got["finish"] and not got["final"]
    assert got["callback"] == "PAUSED_NO_PROGRESS", got


def test_release_binding_cannot_be_asserted_by_caller(prepared):
    run, handoff = prepared
    altered = deepcopy(handoff)
    altered["pages"] = []
    for changes in ({"handoff": None}, {"release_hash": digest("different")}, {"handoff": altered}):
        got = run(**changes)
        assert got["status"] == "BLOCKED" and not got["verify"] and not got["finish"] and not got["final"]


def test_alerts_do_not_rewrite_the_business_fact(prepared):
    run, _ = prepared
    for scenario, reason in (("delay", "START_DELAY"), ("config", "CONFIG_MODEL_CHANGED")):
        got = run(scenario=scenario)
        assert got["event_confirmed"] and got["verify"] and got["finish"] and not got["final"], got
        assert got["timely"] == (scenario != "delay") and got["configured"] == (scenario != "config")
        assert reason in got["blockers"]


def test_final_audit_catches_aborted_or_changed_turn_and_wrapper(prepared):
    run, _ = prepared
    for scenario, reason in (("model", "MODEL_DIFFERENT"), ("aborted", "TURN_ABORTED"),
                             ("callback_missing", "STOP_WRAPPER_UNCONFIRMED"),
                             ("wrong_invocation", "STOP_WRAPPER_UNCONFIRMED"),
                             ("callback_timeout", "STOP_WRAPPER_TIMEOUT"), ("duplicate", "DISPATCH")):
        got = run(scenario=scenario)
        assert got["status"] == "BLOCKED" and not got["event_confirmed"] and not got["final"], got
        assert got["verify"] and got["finish"], got
        assert reason in got["blockers"], got


def test_no_dispatch_and_late_or_modified_receipts(prepared):
    run, _ = prepared
    got = run(scenario="missing_dispatch")
    assert not got["verify"] and not got["finish"] and not got["final"] and got["callback"] is None
    assert "NO_DISPATCH" in got["blockers"]
    for scenario in ("expired", "changed", "stale"):
        got = run(scenario=scenario)
        assert got["verify"] and got["finish"] and not got["event_confirmed"] and not got["final"], got
        assert got["callback"] != "ACCEPTED"


def test_reject_nonempty_or_long_path_before_writing(tmp_path_factory):
    base = tmp_path_factory.mktemp("r")
    (base / "kept").touch()
    args = dict(code="002112", owner_hash=digest("owner"), batch_id="batch", verified=False,
                release_id=None, release_hash=None, cutoff="2026-12-17T00:30:00+08:00")
    for path in (base, base / ("x" * 100)):
        with pytest.raises(ValueError, match="ISOLATED_DIRECTORY_REQUIRED"):
            close.run(**args, directory=path)
    assert [x.name for x in base.iterdir()] == ["kept"]
