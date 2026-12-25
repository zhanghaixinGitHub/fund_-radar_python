"""仅用临时演练仓和合成原批验收记录，验证停用接口的原证据复验。"""

from datetime import datetime, timedelta
from hashlib import sha256
from types import SimpleNamespace

import pytest
from app.services import fund_008888_sandbox_identity as identity
from app.services import fund_008888_sandbox_replay as replay
from app.services import fund_008888_sandbox_sources as source
from app.services import fund_008888_sandbox_sources_remote as remote
from app.services.direction_1d_protocol import canonical, digest
from app.services.fund_008888_auto_index import QUOTE_POLICY
from app.services.fund_evidence_index import stamp
from app.services.fund_exposure_common import read, save
from app.services.fund_f03_preparation import scope_of
from app.services.fund_f03_sources import Unavailable

from test_fund_008888_sandbox_sources import AT, DAY, INDEX, SCOPE, _raw
from test_fund_008888_sandbox_sources import case as case


@pytest.fixture
def archived(case, tmp_path, monkeypatch):
    assert not replay.tushare_access.is_free(case.first["api"])
    monkeypatch.setattr(replay, "PROJECT", tmp_path)
    monkeypatch.setattr(replay, "now", lambda: AT)
    monkeypatch.setattr(identity, "BASE", tmp_path / ".local-runs/daily-recovery/reports")
    monkeypatch.setattr(remote, "fetch", lambda *_: pytest.fail("禁用接口不能联网"))
    monkeypatch.setattr(remote, "sign", lambda *a, **kw: pytest.fail("历史回包不得重新签收"))
    cutoff = datetime.fromisoformat(SCOPE.cutoff)
    day = cutoff.date().isoformat()
    code = source.chip.CODE
    batch = identity.folder(day, "offline") / "batch"
    root = batch / "live-quotes"
    root.mkdir(parents=True)
    original = tmp_path / ".local-runs" / replay.single_run_name(cutoff, code)
    run = dict(owner_user_id="owner", scope=[code], scope_hash=digest([code]), checked_at=cutoff.isoformat(),
               scope_selection=dict(policy="SINGLE_HOLDING", fund_code=code),
               window=source.window(cutoff), supplement_run_id="original-batch")
    formal = scope_of(run)
    save(batch / "run.json", dict(run, sandbox_008888="FRESH_V1", sandbox_only=True, formal=False,
                                  supplement_run_id=SCOPE.batch_id))
    save(original / "run.json", run)
    grant = case.local["observations"]["local_check"]["grant"]
    fresh_raw = canonical(_raw(case.query, rid="observed")).encode()
    checksum = sha256(fresh_raw).hexdigest()
    fresh = dict(case.first, received_at=(cutoff + timedelta(minutes=3)).isoformat(),
                 sha256=checksum, file=f"raw/{checksum}.json")
    (case.shared / fresh["file"]).write_bytes(fresh_raw)
    save(case.shared / "quote-receipt-versions" / (digest(fresh) + ".json"), fresh)
    signed = dict(binding=formal.keys(), original_receipt=digest(case.first), grant=grant, purpose="PREDICTION",
                  status="UNCHANGED", raw_sha256=case.first["sha256"], received_at=stamp(case.first["received_at"]),
                  checked_at=stamp(cutoff + timedelta(minutes=4)), observed_at=stamp(fresh["received_at"]),
                  observation=digest(fresh), observed_sha256=checksum)
    ref = dict(receipt_id=digest("old"), source_version_id=digest("source"), fact_version_id=digest("fact"))
    receipt = dict(grant=grant, check_locator=digest(signed))
    line = dict(case.local, fund_code=code, field="CLOSE:" + INDEX, required_date=DAY, information_cutoff=SCOPE.cutoff,
                evidence_index_ref=ref)
    ledger = original / "supplement-funds/008888.json"
    save(ledger, dict(day=day, fund_code=code, job_id=formal.batch_id, window=run["window"], items=[line]))
    hashes = {str(p.relative_to(tmp_path)): sha256(p.read_bytes()).hexdigest() for p in (ledger, original / "run.json")}
    audit = identity.BASE / day / "008888-acceptance.json"
    save(audit, dict(day=day, formal=True, fund_code=code, ended_at=(cutoff + timedelta(minutes=20)).isoformat(),
                     originals=hashes))
    uses = []
    stored = dict(ref)

    def verify(scope, key, **kw):
        assert scope == formal and key == ref["receipt_id"] and kw == {"publishing": AT}
        uses.append(key)
        return ref

    def inspect(conn, scope, key):
        assert conn is ready.conn and scope == formal and key == ref["receipt_id"]
        return stored, receipt

    def check(key):
        assert key == receipt["check_locator"]
        return canonical(signed).encode()

    ready = SimpleNamespace(conn=object(), store=SimpleNamespace(verify=verify), _read_check=check)
    monkeypatch.setattr(replay.idx, "inspect_use", inspect)
    return SimpleNamespace(root=root, ledger=ledger, audit=audit, signed=signed, ref=ref, fresh=fresh, stored=stored,
                           source=ready, grant=grant, receipt=receipt, uses=uses, raw=fresh_raw)


def test_replay_keeps_original_signature_time_and_rechecks_underlying_ledger(case, archived):
    a = archived
    def snapshot():
        return {p: p.read_bytes() for p in replay.PROJECT.rglob("*") if p.is_file()}

    before = snapshot()
    result, raw = replay.resolve(a.root, a.source, SCOPE.keys(), case.first, a.grant)
    assert a.uses == [a.ref["receipt_id"]] and raw == a.raw
    assert result["first"] == digest(case.first) and result["binding"] == SCOPE.keys()
    assert result["grant"] == a.grant and result["sha256"] == sha256(raw).hexdigest()
    assert result["received_at"] == a.signed["observed_at"] < stamp(AT) and "started_at" not in result
    assert result["replay"] == dict(kind="FORMAL_ARCHIVE_REPLAY", receipt_id=a.ref["receipt_id"],
                                    batch_id="original-batch", check_locator=digest(a.signed),
                                    observation=digest(a.fresh), checked_at=a.signed["checked_at"],
                                    acceptance=digest(read(a.audit)))
    report = source._report(SCOPE, DAY, [dict(result, field="CLOSE:" + INDEX)])
    assert report["replayed"] == ["CLOSE:" + INDEX] and not report["verified"]
    assert snapshot() == before and not list(a.root.iterdir())
    a.ledger.write_bytes(b"{}")
    with pytest.raises(Unavailable, match="VERSION_CHANGED"):
        replay.resolve(a.root, a.source, SCOPE.keys(), case.first, a.grant)


def test_free_only_rejects_even_a_verified_original_archive(case, archived):
    a = archived
    assert QUOTE_POLICY == "LIVE_FREE_ONLY_V1"
    state = a.root.parent / "run.json"
    save(state, dict(read(state), quote_policy=QUOTE_POLICY), replace=True)
    with pytest.raises(Unavailable, match="PAID_API_DISABLED"):
        replay._ledger(a.root, SCOPE.keys())
    with pytest.raises(Unavailable, match="PAID_API_DISABLED"):
        replay.resolve(a.root, a.source, SCOPE.keys(), case.first, a.grant)
    assert not a.uses and not list(a.root.iterdir())


@pytest.mark.parametrize("bad", ["formal", "hash", "scope", "grant", "first", "changed", "late", "missing",
                                 "source_version_id", "fact_version_id", "observed_sha256"])
def test_unsigned_changed_or_other_batch_cannot_be_admitted(case, archived, bad):
    a = archived
    if bad == "formal":
        save(a.audit, dict(read(a.audit), formal=False), replace=True)
    if bad == "hash":
        a.ledger.write_bytes(b"{}")
    if bad == "scope":
        a.signed["binding"] = SCOPE.keys()
    if bad == "grant":
        a.receipt["grant"] = digest("other")
    if bad == "first":
        a.signed["original_receipt"] = digest("other")
    if bad == "changed":
        a.signed["status"] = "CONFLICT"
    if bad == "late":
        a.signed["checked_at"] = stamp(AT)
    if bad == "missing":
        a.audit.unlink()
    if bad in {"source_version_id", "fact_version_id"}:
        a.stored[bad] = digest("other")
    if bad == "observed_sha256":
        a.signed["observed_sha256"] = digest("other")
    with pytest.raises(Unavailable):
        replay.resolve(a.root, a.source, SCOPE.keys(), case.first, a.grant)
    assert not list(a.root.iterdir())
