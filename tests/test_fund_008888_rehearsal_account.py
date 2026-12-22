"""只在临时目录用样例账本和渠道原件检查预检、原批绑定和交易证据。"""

import json
from copy import deepcopy
from datetime import datetime, timedelta
from hashlib import sha256

import pytest
from app.commands import fund_daily_ready as ready
from app.services import fund_008888_account as chip
from app.services import fund_008888_rehearsal_account as check
from app.services import fund_daily_evidence as evidence
from app.services import fund_ready_account as readers
from app.services import fund_ready_account_execution as trade
from app.services.direction_1d_protocol import digest
from app.services.fund_daily_scope import select_single_holding, single_run_name
from app.services.fund_exposure_common import save
from app.services.fund_f03_preparation import scope_of
from app.services.prediction_window_v2 import window

CODE = "008888"
NOW = datetime.fromisoformat("2026-12-21T01:02:00+08:00")


@pytest.fixture
def original(tmp_path, monkeypatch):
    root = tmp_path / ".local-runs"
    directory = root / single_run_name(NOW, CODE)
    for mod in (check, ready):
        monkeypatch.setattr(mod, "LOCAL", root)
    monkeypatch.setattr(trade, "PROJECT", tmp_path)
    monkeypatch.setattr(evidence, "PYTHON_ROOT", tmp_path)
    monkeypatch.setattr(readers, "_owner", lambda scope: "example")
    held = {CODE: dict(shares="1", version=digest("original"))}
    monkeypatch.setattr(readers, "_holdings", lambda *a: deepcopy(held))
    monkeypatch.setattr(chip, "bind", lambda owner, data, at, **kw: (data, {}))
    monkeypatch.setattr(trade, "exposure", lambda *a: {"watch": [dict(security="X", combined_pct="4")]})
    reader = readers.AccountReaders(directory, clock=lambda: NOW)
    monkeypatch.setattr(reader, "rating_options", lambda scope: {"sessions": [], "available": {}})
    monkeypatch.setattr(reader, "references", lambda scope: {})
    for mod in (check, ready, readers):
        monkeypatch.setattr(mod, "AccountReaders", lambda directory: reader)
    state = dict(owner_user_id="example", checked_at=NOW.isoformat(), window=window(NOW),
                 scope=[CODE], scope_hash=digest([CODE]), scope_selection=select_single_holding(CODE, [CODE]),
                 supplement_run_id="original", research_runtime={"version": "test"})
    task = dict(field="advice_conditions", fund_code=CODE, required_date="2026-12-21")
    return directory, state, task, held


def _create(directory, state, task):
    save(directory / "run.json", state)
    save(directory / "supplement-catalog.json", dict(job_id="original", window=state["window"], tasks=[task]))
    save(directory / "supplement-funds/008888.json",
         dict(job_id="original", window=state["window"], items=[dict(task, status="NOT_ATTEMPTED")]))


def _files(directory):
    return {p.relative_to(directory): (p.stat().st_mtime_ns, p.read_bytes())
            for p in directory.rglob("*") if p.is_file()}


def test_platform_is_a_hint_only_for_new_008888_tickets(original):
    _, state, _, _ = original
    assert chip.template(state, CODE)["trade_review"]["channel"] == ""
    current = NOW + timedelta(days=1)
    updated = dict(state, window=window(current), checked_at=current.isoformat())
    draft = chip.template(updated, CODE)["trade_review"]
    assert draft["channel"] == "支付宝" and not draft["submit"] and not draft["public_sources"]
    assert all(not row["source_ref"] and not row["result"] for row in draft["checks"].values())


def test_reference_uses_same_prospectus_never_approves_trading(monkeypatch, tmp_path):
    cutoff = "2026-12-21T00:30:00+08:00"
    terms = dict(article_id="doc", published_date="2026-12-18", subscription_pct="0",
                 redemption_lt7_pct="1.50", redemption_ge7_pct="0.00", transfer_by_t_plus=7,
                 transfer_is_arrival=False, other_channels_set_limits=True)
    base = dict(field="discovery_basics", fund_code=CODE, information_cutoff=cutoff,
                auto_receipt=True, observations=dict(terms=terms))
    observed = dict(advice_only=True, fee_terms_match=True, registered_bands_match=True, terms_version=digest(base),
                    execution_approved=False, prospectus=deepcopy(terms))
    row = dict(field="advice_conditions", auto_receipt=True, fund_code=CODE, observations=observed)
    ledger = dict(fund_code=CODE, day=cutoff[:10], items=[row, base])
    monkeypatch.setattr(check, "read", lambda _: ledger)
    ref = check.reference_terms(tmp_path, cutoff)
    assert ref["advice_only"] and not ref["execution_approved"]
    assert ref["platform"] == "支付宝" and "1.5%" in ref["fees"] and "不能" in ref["settlement"]
    observed["prospectus"]["transfer_is_arrival"] = True
    with pytest.raises(ValueError, match="TERMS_VERSION"):
        check.reference_terms(tmp_path, cutoff)
    observed["fee_terms_match"] = False
    assert check.reference_terms(tmp_path, cutoff) is None


def test_preview_and_existing_batch_are_read_only(original):
    directory, state, task, _ = original
    scope, preview = ready._account("example", CODE, NOW, state["window"])
    assert scope.batch_id.startswith("preflight-") and not directory.exists()
    assert preview["execution_pending"] == ["advice_conditions"]
    _create(directory, state, task)
    before = _files(directory)
    scope, report = ready._account("example", CODE, NOW, state["window"])
    assert scope.batch_id == "original" and report["execution_pending"] == ["advice_conditions"]
    assert _files(directory) == before


@pytest.mark.parametrize("change", [
    {"owner_user_id": "other"}, {"scope": ["017437"]}, {"scope_hash": "invalid"},
    {"scope_selection": select_single_holding("002112", ["002112"])}, {"window": window(NOW - timedelta(days=1))},
    {"checked_at": (NOW - timedelta(days=1)).isoformat()}, {"checked_at": (NOW + timedelta(seconds=1)).isoformat()},
    {"checklist_day": "2026-12-20"},
])
def test_foreign_context_is_not_rebound(original, change):
    directory, state, _, _ = original
    save(directory / "run.json", dict(state, **change))
    with pytest.raises(ValueError, match="READY_EXISTING_CONTEXT"):
        ready._account("example", CODE, NOW, state["window"])


def test_orphan_ledger_is_not_a_new_batch(original):
    directory, state, _, _ = original
    save(directory / "supplement-catalog.json", {})
    with pytest.raises(ValueError, match="ORPHAN_RECEIPTS"):
        ready._account("example", CODE, NOW, state["window"])


def test_prior_skip_cannot_become_positive_on_preview(original):
    directory, state, _, _ = original
    save(directory / "run.json", dict(state, scope=[], scope_hash=digest([]), status="NO_POSITIVE_POSITION",
                                      scope_selection=select_single_holding(CODE, [])))
    scope, item = ready._account("example", CODE, NOW, state["window"])
    assert scope is None and not item["positive"]


def test_no_proof_no_channel_inference_or_backfill(original):
    directory, state, task, _ = original
    _create(directory, state, task)
    before = _files(directory)
    pending = check.inspect_account(directory, state)
    assert not pending["verified"] and "advice_conditions.channel" in pending["gaps"]
    answer = check.inspect_account(directory, state, channel="支付宝")
    assert answer["missing"] == ["advice_conditions"] and not answer["verified"] and answer["channel_matches"] is None
    assert answer["evidence"]["platform"] == "支付宝" and not answer["evidence"]["sales_institution"]
    assert not answer["evidence"]["checks"] and "advice_conditions.channel" not in answer["gaps"]
    assert all("advice_conditions." + field in answer["gaps"] for field in chip.CONDITIONS)
    assert "example" not in json.dumps(answer)
    with pytest.raises(ValueError, match="ACCOUNT_STATE"):
        check.inspect_account(directory, dict(state, supplement_run_id="different"))
    with pytest.raises(ValueError, match="ACCOUNT_PLATFORM"):
        check.inspect_account(directory, state, channel="other")
    assert _files(directory) == before


@pytest.mark.parametrize("platform", ["支付宝", "其他渠道"])
def test_matching_channel_needs_original_and_current_ledger(original, platform, monkeypatch):
    directory, state, task, held = original
    _create(directory, state, task)
    monkeypatch.setattr(trade, "assert_daily_budget", lambda *a: None)
    source = directory / "sandbox-terms.txt"
    source.write_text("sample 008888 C", encoding="utf-8")
    sha = sha256(source.read_bytes()).hexdigest()
    ref = dict(fund_code=CODE, share_class="C", channel=platform, received_at=NOW.isoformat(),
               raw_path=str(source), raw_sha256=sha, url="https://example.org/008888",
               published_at=scope_of(state).cutoff)
    receipt = dict(identity=trade.identity(state), reviewed_by="test", fund_code=CODE,
                   items=[dict(task, status="REVIEW_REQUIRED")], **chip.template(state, CODE))
    data = receipt["trade_review"]
    data.update(summary="测试原件", public_sources=[ref], channel=platform, submit=True)
    for key, row in data["checks"].items():
        row.update(source_ref=sha, result="测试" + key, checked_at=NOW.isoformat())
    result = chip.prepare(directory, state, receipt)
    save(directory / "supplement-funds/008888.json",
         dict(job_id="original", window=state["window"], items=result["items"]), replace=True)
    before = _files(directory)
    answer = check.inspect_account(directory, state, channel="支付宝")
    assert answer["verified"] is (platform == "支付宝")
    assert not answer["published"] and not answer["formal"]
    held[CODE]["version"] = digest("changed")
    stale = check.inspect_account(directory, state, channel="支付宝")
    assert not stale["verified"] and "advice_ledger" in stale["missing"]
    assert _files(directory) == before
    source.write_text("modified", encoding="utf-8")
    with pytest.raises(ValueError):
        check.inspect_account(directory, state, channel="支付宝")
