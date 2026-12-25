"""只读复验当日 008888 正式原批的查变回包。仅供独立演练，不补签正式回执。"""

import json
from datetime import datetime
from hashlib import sha256

from app.integrations import tushare_access
from app.services import fund_008888_daily_scope as daily
from app.services import fund_008888_quotes as chip
from app.services import fund_evidence_index as idx
from app.services import fund_ready_sources_receipts as indices
from app.services.direction_1d_protocol import ZONE, digest
from app.services.fund_008888_sandbox_identity import bound
from app.services.fund_daily_profiles import VERIFIED_SOURCE_RESULTS
from app.services.fund_daily_scope import single_run_name
from app.services.fund_evidence_index import stamp
from app.services.fund_exposure_common import PROJECT, now, read
from app.services.fund_f03_preparation import scope_of
from app.services.fund_ready_sources_receipts import check


def _original(path, acceptance):
    check(path.resolve() == path and path.is_file()
          and sha256(path.read_bytes()).hexdigest() == acceptance["originals"].get(str(path.relative_to(PROJECT))),
          "VERSION_CHANGED")
    return read(path)


def _ledger(root, binding):
    state = bound(root.parent)
    check(not state.get("quote_policy"), "PAID_API_DISABLED")
    local = scope_of(state)
    day = datetime.fromisoformat(binding["cutoff"]).astimezone(ZONE).date()
    check(root.name == "live-quotes" and root == root.resolve() and state.get("formal") is False
          and state.get("sandbox_only") is True and local.keys() == binding and local.fund_code == chip.CODE
          and now().date() == day and chip._owner() == local.owner_hash, "DENIED")
    base = PROJECT / ".local-runs"
    receipt = base / "daily-recovery" / "reports" / day.isoformat() / "008888-acceptance.json"
    check(receipt.resolve() == receipt and receipt.is_file(), "PAID_API_DISABLED")
    audit = read(receipt, resolve_shared=False, resolve_history=False)
    check(audit["formal"] is True and audit["day"] == day.isoformat() and audit["fund_code"] == chip.CODE
          and binding["cutoff"] <= stamp(audit["ended_at"]) <= stamp(now()), "DENIED")
    directory = base / single_run_name(day, chip.CODE)
    run = _original(directory / "run.json", audit)
    original = scope_of(run)
    check(not run.get("sandbox_008888") and not run.get("independent_rerun")
          and original.batch_id != local.batch_id and original.keys() == dict(binding, batch_id=original.batch_id)
          and run["window"] == state["window"], "DENIED")
    ledger = _original(directory / "supplement-funds" / "008888.json", audit)
    check(ledger["fund_code"] == chip.CODE and ledger["day"] == day.isoformat()
          and ledger["job_id"] == original.batch_id and ledger["window"] == run["window"], "VERSION_CHANGED")
    return original, ledger, audit


def resolve(root, source, binding, first, grant):
    """逐次从只读正式索引验签。只在演练目录记引用，不复制原件或推定请求起始时间。"""
    symbol = first["params"]["ts_code"]
    api = "index_daily" if symbol in daily.INDICES else "fund_daily"
    check(source is not None and symbol in (*daily.INDICES, chip.TARGET)
          and first["api"] == api and not tushare_access.is_free(api), "DENIED")
    original, ledger, audit = _ledger(root, binding)
    period = daily.trading_day(ledger["window"], datetime.fromisoformat(original.cutoff))
    query = (indices.request(symbol, period) if api == indices.API
             else chip._query(symbol, period, (chip.TARGET,)))
    check(all(first[k] == v for k, v in query.items()), "WRONG_BASIS")
    rows = [row for row in ledger["items"] if row["field"] == "CLOSE:" + symbol]
    check(len(rows) == 1, "AMBIGUOUS")
    row = rows[0]
    check(row["fund_code"] == chip.CODE and row["required_date"] == period
          and row["status"] in VERIFIED_SOURCE_RESULTS and row["information_cutoff"] == original.cutoff
          and row["evidence_sha256"] == first["sha256"]
          and row["observations"]["local_check"]["first_receipt"] == digest(first)
          and row["observations"]["local_check"]["grant"] == grant, "VERSION_CHANGED")
    ref = row["evidence_index_ref"]
    check(source.store.verify(original, ref["receipt_id"], publishing=now()) == ref, "VERSION_CHANGED")
    stored, proof = idx.inspect_use(source.conn, original, ref["receipt_id"])
    signed = json.loads(source._read_check(proof["check_locator"]))
    check(stored == ref and signed["binding"] == original.keys() and signed["purpose"] == "PREDICTION"
          and signed["status"] == "UNCHANGED" and signed["grant"] == proof["grant"] == grant
          and signed["original_receipt"] == digest(first) and signed["raw_sha256"] == first["sha256"]
          and stamp(first["received_at"]) == signed["received_at"] < binding["cutoff"]
          <= signed["observed_at"] <= signed["checked_at"] <= stamp(audit["ended_at"]), "VERSION_CHANGED")
    fresh = indices.receipt(signed["observation"])
    check(all(fresh[k] == v for k, v in query.items()) and fresh["sha256"] == signed["observed_sha256"]
          and stamp(fresh["received_at"]) == signed["observed_at"] and stamp(now()) < stamp(fresh["expires_at"]),
          "VERSION_CHANGED")
    replay = dict(kind="FORMAL_ARCHIVE_REPLAY", batch_id=original.batch_id, receipt_id=ref["receipt_id"],
                  check_locator=proof["check_locator"], observation=signed["observation"],
                  checked_at=signed["checked_at"], acceptance=digest(audit))
    record = dict(**query, sha256=fresh["sha256"], received_at=signed["observed_at"],
                  binding=binding, grant=grant, first=digest(first), replay=replay)
    path = indices.path_for(fresh["sha256"])
    check(0 < path.stat().st_size <= chip.LIMIT, "TRUNCATED")
    return record, chip.original_bytes(path, expected_hash=fresh["sha256"])
