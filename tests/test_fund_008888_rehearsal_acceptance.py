"""隔离验收边界。样例只用于测试断言，不向每日任务、业务库或原件目录写入任何结果。"""

from datetime import datetime
from types import SimpleNamespace

import pytest
from app.services import fund_008888_auto_index as index
from app.services import fund_008888_rehearsal_acceptance as acceptance
from app.services.fund_008888_quotes import SYMBOLS
from app.services.fund_daily_analysis import PERIODS
from app.services.fund_daily_topics import TOPICS

CODE = "008888"


def _review():
    analysis = {h: dict(topics=dict.fromkeys(TOPICS[CODE], "已核对应专项，缺项依原证据保留。"),
                        support_ref="signals.market", counter_ref="risk.drawdown",
                        gap_kind="EVIDENCE_GAP", gap_effect="LOWER") for h in PERIODS}
    periods = [dict(horizon=h, direction="UP") for h in PERIODS]
    return dict(analysis=analysis, result=dict(periods=periods)), dict(signals=dict(market=[1]), risk=dict(drawdown=-1))


def _market():
    return [dict(fund_code=CODE, field="CLOSE:" + symbol, required_date="2026-12-18",
                 status="NEW_VERIFIED", evidence_sha256=f"{i:064x}")
            for i, symbol in enumerate((*acceptance.INDICES, *SYMBOLS), start=1)]


def _original(monkeypatch, rows):
    binding = dict(job_id="test-job", day="2026-12-21", window=dict(base_nav_date="2026-12-21"))
    monkeypatch.setattr(acceptance, "identity", lambda _: binding)
    prior = dict(binding, fund_code=CODE, items=rows)
    monkeypatch.setattr(acceptance, "_read", lambda *_: prior)
    return prior


def test_periods_missing_support_and_flip_are_independent():
    review, model = _review()
    review["analysis"]["T1"]["support_ref"] = "account.balance"
    review["analysis"]["T20_V1"].update(gap_kind="FUTURE_RISK", gap_effect="UNKNOWN")
    review["analysis"]["M6_V1"]["gap_effect"] = "REVERSES"
    review["result"]["periods"][-1]["direction"] = "UNRESOLVED"
    checked = acceptance._periods(review, model)
    assert checked["incomplete"] == ["T1"]
    assert checked["flip_risk"] == checked["unresolved"] == ["M6_V1"]


def test_same_value_different_reference_is_not_counter_evidence():
    review, model = _review()
    model["risk"]["drawdown"] = model["signals"]["market"]
    assert acceptance._periods(review, model)["incomplete"] == list(PERIODS)


def test_local_prices_cannot_create_formal_authorization(monkeypatch):
    rows = _market()
    _original(monkeypatch, rows)
    monkeypatch.setattr(index, "verify", lambda *_: pytest.fail("无正式凭据，不能登记或补查"))
    staged = [dict(row, evidence_index_ref={"receipt_id": "untrusted"}) for row in rows]
    result = acceptance._quotes({}, staged, SYMBOLS[1:], None)
    assert result["local"] == result["expected"] == 14
    assert result["verified"] == 0 and len(result["missing"]) == 14


def test_authorizations_must_be_read_back_and_bound_to_same_original(monkeypatch):
    rows = _market()
    prior = _original(monkeypatch, [dict(r, evidence_index_ref={"receipt_id": r["field"]}) for r in rows])
    checked = []
    monkeypatch.setattr(index, "verify", lambda _, refs: checked.extend(refs))
    result = acceptance._quotes({}, rows, SYMBOLS[1:], None)
    assert result["verified"] == 14 and not result["missing"] and checked == prior["items"]
    prior["items"][1]["evidence_sha256"] = "0" * 64
    with pytest.raises(ValueError, match="QUOTE_VERSION_CHANGED"):
        acceptance._quotes({}, rows, SYMBOLS[1:], None)
    prior["job_id"] = "another-job"
    with pytest.raises(ValueError, match="QUOTE_BATCH_CHANGED"):
        acceptance._quotes({}, rows, SYMBOLS[1:], None)


def test_different_stock_or_duplicate_fails_before_database_access():
    rows = _market()
    rows[-1] = rows[0]
    with pytest.raises(ValueError, match="QUOTE_SCOPE"):
        acceptance._quotes({}, rows, SYMBOLS[1:], None)


def test_rejected_binding_stops_and_does_not_disclose_exception(monkeypatch, tmp_path):
    def invalid(*_):
        raise ValueError("sensitive details are not for the report")

    monkeypatch.setattr(acceptance, "_binding", invalid)
    report = acceptance.assess(tmp_path, {}, {}, {}, {})
    assert not report["passed"] and report["blockers"] == ["BINDING_INVALID"]
    assert "sensitive" not in str(report) and not list(tmp_path.iterdir())
    assert report["checks"]["release"]["status"] == "NOT_REACHED"


def test_no_sources_cannot_be_upgraded_by_four_directions(monkeypatch, tmp_path):
    review, model = _review()
    scope = SimpleNamespace(cutoff="2026-12-21T00:30:00+08:00", keys=lambda: {"code": CODE})
    monkeypatch.setattr(acceptance, "_binding", lambda *_: (scope, None, None))
    report = acceptance.assess(tmp_path, {}, dict(model=model), review, dict(verified=True, missing=[]))
    assert report["checks"]["periods"]["passed"]
    assert not report["accepted"] and not report["passed"] and not report["published"]
    assert report["blockers"] == ["STAGED_EVIDENCE_REQUIRED"]
    assert {"freeze", "release", "verify", "finish"} <= set(report["not_reached"])


def test_stops_before_publication_when_same_batch_evidence_missing(monkeypatch, tmp_path):
    review, model = _review()
    scope = SimpleNamespace(cutoff="2026-12-21T00:30:00+08:00", keys=lambda: {"code": CODE})
    monkeypatch.setattr(acceptance, "_binding", lambda *_: (scope, None, {"scope": [CODE]}))
    monkeypatch.setattr(acceptance, "_rating", lambda *_: dict(kind="估算分"))
    monkeypatch.setattr(acceptance, "_ledger", lambda *_: (dict(local_receipts={}, critical_pending=[]), "checked"))
    monkeypatch.setattr(acceptance, "_strict_review", lambda *_: pytest.fail("不能在证据缺失时进入严格审阅"))
    prior = _original(monkeypatch, _market())
    profile = dict(market_portfolio=dict(watch=[dict(security=s) for s in SYMBOLS[1:]]))
    monkeypatch.setattr(acceptance, "_read", lambda _, name: {CODE: profile} if name == "fund-profiles.json" else prior)
    report = acceptance.assess(tmp_path, {}, dict(model=model), review, dict(verified=False, missing=["fees"]),
                               staged_directory=tmp_path)
    assert report["blockers"] == ["ACCOUNT_CONDITIONS_REQUIRED", "QUOTE_AUTHORIZATION_REQUIRED"]
    assert report["checks"]["quotes"]["verified"] == 0
    assert report["not_reached"] == ["freeze", "release", "verify", "finish"]
    assert not list(tmp_path.iterdir())


def test_finish_needs_real_readback_and_bound_fingerprint(monkeypatch):
    binding = dict(scope=[CODE])
    monkeypatch.setattr(acceptance, "identity", lambda _: binding)
    state = dict(status="READY_FOR_DISPATCH", window=dict(deadline_at="2026-12-22T00:00:00+08:00"))
    control = dict(identity=binding, status="SUCCEEDED", events=[dict(action="FINISH", at="2026-12-21T00:42:00+08:00")])
    live = dict(commander_fingerprint="s1", daily_quality={}, checked_at="2026-12-21T00:41:00+08:00")
    snapshot = dict(identity=binding, status="SUCCEEDED", live_verified=True, can_finish=True, daily_quality={},
                    original_storage=dict(status="PASSED"), funds=[dict(fund_code=CODE, action="COMPLETE")],
                    verification_fingerprint="s2", checked_at=control["events"][-1]["at"])
    files = {"commander.json": control, "commander-next.json": snapshot}
    monkeypatch.setattr(acceptance, "_read", lambda _, name: files[name])
    with pytest.raises(ValueError, match="FINISH_READBACK"):
        acceptance._finish(None, state, live)
    snapshot["verification_fingerprint"] = "s1"
    assert acceptance._finish(None, state, live)
    control["work_orders"] = {CODE: {}}
    with pytest.raises(ValueError, match="FINISH_READBACK"):
        acceptance._finish(None, state, live)
    control["work_orders"] = {}
    live["checked_at"] = "2026-12-21T00:32:00+08:00"
    with pytest.raises(ValueError, match="FINISH_READBACK"):
        acceptance._finish(None, state, live)


def test_unreviewed_packet_does_not_become_a_strict_review(tmp_path):
    with pytest.raises(ValueError, match="STRICT_REVIEW_REQUIRED"):
        acceptance._strict_review(tmp_path, {}, None, {}, {})
    assert not list(tmp_path.iterdir())


def test_original_trial_reloads_source_never_transplants_its_success(monkeypatch, tmp_path):
    from app.services import daily_shared_freeze, prediction_trial_v2

    assert acceptance._comparison(tmp_path, {}) is None
    trial = tmp_path / "analysis" / CODE / "old-version" / "trial"
    trial.mkdir(parents=True)
    (trial / "manifest.json").write_text("{}", encoding="utf-8")
    scope = SimpleNamespace(cutoff="2026-12-21T00:30:00+08:00", owner_hash="owner", keys=lambda: {"scope": "test"})
    state = dict(window={"base_nav_date": "2026-12-21"})
    monkeypatch.setattr(acceptance, "scope_of", lambda _: scope)
    monkeypatch.setattr(acceptance, "identity", lambda _: {"job_id": "original-job"})
    entry = {"fund_code": CODE}
    files = {"freeze-summary.json": dict(frozen_count=1, owner_hash=scope.owner_hash, funds=[entry],
                                         window=state["window"]),
             "manifest.json": dict(selection=[entry], inventory=dict(owner_hash=scope.owner_hash))}
    monkeypatch.setattr(acceptance, "_read", lambda _, name: files[name])
    called = []
    monkeypatch.setattr(daily_shared_freeze, "verify_saved", lambda *a, **kw: called.append("frozen"))
    data = dict(fund_code=CODE, batch_id="original-job", window=state["window"], information_cutoff=scope.cutoff,
                f03_research=dict(binding=acceptance.digest(scope.keys())))

    def read_input(path, selected):
        assert path == trial and selected == entry
        called.append("input")
        return dict(periods=dict.fromkeys(PERIODS)), data

    monkeypatch.setattr(prediction_trial_v2, "checked_input", read_input)
    comparison = acceptance._comparison(tmp_path, state)
    assert called == ["frozen", "input"]
    assert comparison["scope"] == "ORIGINAL_BATCH_ONLY" and comparison["counts_for_rehearsal"] is False
    assert comparison["trials"][0]["freeze"] == "CHECKED"
    assert comparison["trials"][0]["review"] == comparison["trials"][0]["finish"] == "NOT_REACHED"
    data["batch_id"] = "different-job"
    changed, = acceptance._comparison(tmp_path, state)["trials"]
    assert changed["freeze"] == "UNVERIFIED" and changed["reason"] == "HISTORY_INPUT_SCOPE"
    assert changed["release"] == "NOT_REACHED"


def test_original_success_does_not_clear_new_rehearsal_blockers(monkeypatch, tmp_path):
    review, model = _review()
    scope = SimpleNamespace(cutoff="2026-12-21T00:30:00+08:00", keys=lambda: {"scope": "test"})
    monkeypatch.setattr(acceptance, "_binding", lambda *_: (scope, datetime.fromisoformat(scope.cutoff), None))
    old = dict(scope="ORIGINAL_BATCH_ONLY", counts_for_rehearsal=False, trials=[dict(finish="CHECKED")])
    monkeypatch.setattr(acceptance, "_comparison", lambda *_: old)
    report = acceptance.assess(tmp_path, {}, dict(model=model), review, dict(verified=False, missing=["fees"]))
    assert not report["passed"] and not report["accepted"]
    assert report["checks"]["binding"]["historical_comparison"] == old
    assert report["checks"]["finish"]["status"] == "NOT_REACHED"
    assert report["blockers"] == ["ACCOUNT_CONDITIONS_REQUIRED", "STAGED_EVIDENCE_REQUIRED"]
