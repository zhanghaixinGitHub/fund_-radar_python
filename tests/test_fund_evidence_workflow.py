"""索引、行情补件、旧冻结入口和按固定版本重放的联合隔离验收。"""

from copy import deepcopy
from dataclasses import replace
from datetime import datetime

import pytest
from app.repositories import fund_evidence_index as repo
from app.services import daily_shared_inputs as shared
from app.services import fund_evidence_index as index
from app.services import fund_evidence_manifest as manifest
from app.services.direction_1d_protocol import digest
from app.services.fund_evidence_manifest import MemoryStore
from app.services.fund_evidence_quotes import parse_index_response
from app.services.fund_evidence_workflow import EvidenceStore, FreezePlan
from app.services.fund_exposure_common import save

from test_fund_evidence_quotes import CHECKED, CODE, CUTOFF, DAY, DOMAIN, SYMBOL, _task
from test_fund_evidence_quotes import sample as sample
from test_fund_prediction_v2_sources import _single_state, command
from test_fund_prediction_v2_sources import isolated as isolated


def packets(data):
    result = {"T1": dict(format="CODEX_FUND_INPUT_V1", input_hash=digest(data), input=data)}
    for key in ("T5_V1", "T20_V1", "M6_V1"):
        content = {"horizon_id": key, "dates": {"horizonId": key}, "data": deepcopy(data)}
        result[key] = dict(format="CODEX_COMPREHENSIVE_MULTI_V1", input_hash=digest(content), input=content)
    return result


@pytest.fixture
def trial(sample):
    s = sample
    consumer = s.consumer
    s.scope = index.Scope(digest("owner"), CODE, "job-" + CODE, CUTOFF)
    s.checks = {}

    def recheck(*args):
        check, raw = consumer.recheck(*args)
        s.checks[check["check_locator"]] = raw
        return check, raw

    s.consumer = replace(consumer, recheck=recheck)
    row = s.make().acquire(_task(), {}, {}, {}, {}, {})
    s.receipt = row["evidence_index_ref"]["receipt_id"]
    s.store = EvidenceStore(s.conn, consumer.read_raw, {("INDEX_DAILY_V1", "PRICE_V1"): parse_index_response},
                            s.checks.get, consumer.read_publication, consumer.authorize, consumer.clock, MemoryStore())
    s.market = {SYMBOL: dict(date=DAY, source_ref=row["public_sources"][0]["id"], close=101, previous_close=100,
                             change_pct=1, turnover_thousand_cny=500)}
    s.packets = packets(dict(fund_code=CODE, information_cutoff=CUTOFF, market=s.market))
    s.result = index.record_result(s.conn, s.scope, receipts=[s.receipt], name="estimate", calculation="v1",
                                   result_hash=digest("computed"))
    s.second = index.record_result(s.conn, s.scope, receipts=[], inputs=[s.result], name="weighted", calculation="v1",
                                   result_hash=digest("weighted"))
    s.args = dict(receipts=[s.receipt], packets=s.packets, published_at=CHECKED, model_version="m1", rule_version="r1",
                  calculation_version="c1", pending=["PENDING_NAV"], results=[s.second])
    s.publish = lambda **changes: s.store.publish(s.scope, **(s.args | changes))
    return s


def test_immutable_pinned_replay_after_exact_revision(trial):
    s = trial
    identity = s.publish()
    assert identity == s.publish()
    with pytest.raises(ValueError, match="CONFLICTING_IMMUTABLE"):
        s.publish(model_version="different")
    old = s.store.replay(s.scope, identity)
    assert old["packets"] == s.packets and old["changed_inputs"] == []
    assert old["pending"] == ["PENDING_NAV"] and old["model_version"] == "m1"
    other = s.register(symbol="000905.SH")
    with pytest.raises(ValueError, match="REVISION_SCOPE"):
        index.correct(s.conn, s.version, other)
    new = s.register(price=102)
    assert set(index.correct(s.conn, s.version, new)) == {s.result, s.second, identity}
    with pytest.raises(ValueError, match="REVISION_CYCLE"):
        index.correct(s.conn, new, s.version)
    again = s.store.replay(s.scope, identity)
    assert again == dict(old, changed_inputs=[s.version])
    with pytest.raises(ValueError, match="SUPERSEDED"):
        s.publish()


@pytest.mark.parametrize("later", [True, False])
def test_relation_correction_is_targeted_without_rewriting_release(trial, later):
    s = trial
    identity = s.publish()
    _, proof = index.inspect_use(s.conn, s.scope, s.receipt)
    index.add_relation(s.conn, domain=DOMAIN, subject="fund:" + CODE, related="index:000905.SH", kind="INDEX",
                       prior=proof["route"][0], valid_from="2026-12-16" if later else DAY,
                       disclosed="2026-12-18T09:30:00+08:00", version=digest("new disclosure"))
    expected = [] if later else proof["route_versions"]
    assert repo.changed_inputs(s.conn, s.second) == expected
    assert s.store.replay(s.scope, identity)["changed_inputs"] == expected


@pytest.mark.parametrize("field,value", [
    ("previous_close", 99), ("date", "2026-12-14"), ("close", 102), ("source_ref", "unrelated"),
    ("change_pct", 1.1), ("turnover_thousand_cny", 400), ("close", True),
])
def test_same_hash_recomputed_over_wrong_quote_cannot_pass(trial, field, value):
    packet = trial.packets["T20_V1"]
    packet["input"]["data"]["market"][SYMBOL][field] = value
    packet["input_hash"] = digest(packet["input"])
    with pytest.raises(ValueError, match="PACKET_QUOTE|PACKET_ORIGIN"):
        trial.publish()
    assert not trial.store.root.manifests


def test_unrelated_or_missing_version_blocked_before_publish(trial):
    p = trial.packets["T1"]
    p["input"]["market"]["000905.SH"] = p["input"]["market"].pop(SYMBOL)
    p["input_hash"] = digest(p["input"])
    with pytest.raises(ValueError, match="UNBOUND_INDEX"):
        trial.publish()
    assert not trial.store.root.manifests


@pytest.mark.parametrize("manipulation", ["owner", "batch", "cutoff", "grant", "proof", "raw", "public", "object"])
def test_replay_no_fallback_to_latest_or_aliased_evidence(trial, manipulation):
    s = trial
    identity = s.publish()
    scope = s.scope
    if manipulation == "owner":
        scope = replace(scope, owner_hash=digest("another"))
    elif manipulation == "batch":
        scope = replace(scope, batch_id="other")
    elif manipulation == "cutoff":
        scope = replace(scope, cutoff="2026-12-16T00:31:00+08:00")
    elif manipulation == "grant":
        s.grant["allowed"] = False
    elif manipulation == "proof":
        s.checks.clear()
    elif manipulation == "raw":
        s.versions[next(iter(s.versions))] = b"wrong"
    elif manipulation == "public":
        s.publication_override = b"wrong"
    else:
        s.store.root.objects.clear()
    with pytest.raises((ValueError, FileNotFoundError)):
        s.store.replay(scope, identity)


def test_only_an_explicit_historic_grant_can_reopen_when_old_access_expires(trial):
    s = trial
    key = s.publish()
    s.grant.update(valid_from="2026-12-20T00:00:00+08:00", version=digest("renewal"))
    with pytest.raises(ValueError, match="PERMISSION_TIME"):
        s.store.replay(s.scope, key)
    store = replace(s.store, clock=lambda: "2026-12-21T00:00:00+08:00")
    assert store.replay(s.scope, key)["packets"] == s.packets
    with pytest.raises(ValueError, match="PERMISSION_TIME"):
        store.publish(s.scope, **s.args)


def test_readback_failure_leaves_no_visible_batch(trial, monkeypatch):
    s = trial
    plan = FreezePlan(s.store, s.scope, (s.receipt,), "m1", "r1", "c1", ())
    monkeypatch.setattr(EvidenceStore, "replay", lambda *_: {"changed_inputs": [], "packets": {}})
    with pytest.raises(ValueError, match="FREEZE_READBACK"):
        plan.freeze(owner_hash=s.scope.owner_hash, fund_code=CODE, batch_id=s.scope.batch_id, packets=s.packets,
                    captured_at=CHECKED, expected_cutoff=CUTOFF)
    assert repo.versions(s.conn, "MANIFEST", s.scope.keys()) == []
    assert index.inspect_use(s.conn, s.scope, s.receipt)[0]["receipt_id"] == s.receipt


@pytest.mark.parametrize("failure", ["F02_FREEZE_BATCH", "F02_SCHEDULED_CUTOFF", None])
@pytest.mark.parametrize("rollback", [False, True])
def test_actual_daily_freeze_checks_run_id_and_roundtrips_four_periods(
    trial, isolated, tmp_path, monkeypatch, failure, rollback,
):
    if rollback:
        monkeypatch.setenv("FUND_DAILY_SHARED_WRITES", "0")
    s = trial
    inventory, data, _ = isolated
    run = tmp_path / ".local-runs" / ("daily-prediction-20261216-fund-" + CODE)
    monkeypatch.setattr(shared, "PROJECT", tmp_path)
    monkeypatch.setattr(shared, "STORE_ROOT", tmp_path / "objects")
    monkeypatch.setattr(manifest, "ROOT", tmp_path / "evidence")
    state = _single_state(CODE)
    state["supplement_run_id"] = "retry" if failure == "F02_FREEZE_BATCH" else s.scope.batch_id
    state["window"]["window_open_at"] = "2026-12-16T00:00:00+08:00"
    monkeypatch.setattr(command, "window", lambda at: state["window"])
    save(run / "run.json", state)
    data.update(market=s.market, window=state["window"], as_of=CHECKED, information_cutoff=CUTOFF)
    store = replace(s.store, root=None)
    scope = replace(s.scope, cutoff=CHECKED) if failure == "F02_SCHEDULED_CUTOFF" else s.scope
    plan = FreezePlan(store, scope, (s.receipt,), "m1", "r1", "c1", ("PENDING_NAV",), (s.result,))
    result = command.freeze_sources(run / "analysis" / CODE / "trial", holdings_provider=lambda: inventory,
                                    clock=datetime.fromisoformat(CHECKED), evidence_plans={CODE: plan})
    row = result["funds"][0]
    if failure:
        assert result["frozen_count"] == result["source_ready_count"] == 0
        assert row["failure"]["code"] == failure and "evidence_manifest" not in row
    else:
        assert result["frozen_count"] == 1, row
        if rollback:
            assert row["input_storage"] == "FULL" and not shared.STORE_ROOT.exists()
            assert row["input_metrics"]["full_created"] == 4
            monkeypatch.delenv("FUND_DAILY_SHARED_WRITES")
        frozen = store.replay(s.scope, row["evidence_manifest"])
        if rollback:
            assert all(v["reference"]["storage_format"] == manifest.FULL_FILE for v in frozen["periods"].values())
            path = run / "analysis" / CODE / "trial/funds" / CODE / "T5_V1/input.json"
            path.write_bytes(b"{}")
            with pytest.raises(ValueError, match="FULL_FILE"):
                store.replay(s.scope, row["evidence_manifest"])
        assert "PENDING_NAV" in frozen["pending"] and set(row["legacy_material_gaps"]) <= set(frozen["pending"])
        assert len(frozen["periods"]) == 4 and frozen["packets"]["T1"]["input"]["market"] == s.market
