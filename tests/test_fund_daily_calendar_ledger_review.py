"""只用临时目录和假查询，验证历史版本与信息截点相互独立。"""

from datetime import datetime
from hashlib import sha256
from unittest.mock import Mock

import pytest
from app.commands import fund_daily_calendar_ledger_review as check

CODE = "002112"
CUTOFF = datetime.fromisoformat("2026-12-16T00:30:00+08:00")
ATTEMPT = "2026-12-16T11:15:00+08:00"


def _save(path, payload):
    path.parent.mkdir(exist_ok=True, parents=True)
    raw = check.canonical({"payload": payload, "hash": check.digest(payload)}).encode()
    path.write_bytes(raw)
    return sha256(raw).hexdigest()


def _item(field, observations, code=CODE):
    return dict(fund_code=code, field=field, observations=observations, required_date=check.DAY,
                attempted_at=ATTEMPT, status="REUSED_VERIFIED")


def _advice(folder, times=("2026-12-16T11:00:00+08:00",)):
    path = folder / "advice-status.json"
    _save(path, {"scope": [CODE], "items": [{"fund_code": CODE, "report_id": "later"}]})
    for stamp in times:
        for flag in (True, False):
            item = dict(checked_at=stamp, generated_at="2026-12-16T11:01:00+08:00", fund_code=CODE,
                        report_id="original", read_back=True, inputs_current=flag, checklist_verified=["advice_ledger"])
            entry = dict(source_file=path.name, value=dict(scope=[CODE], items=[item]))
            _save(folder / "versions" / (check.digest(entry) + ".json"), entry)
    return _item("advice_ledger", {"readback": str(path), "report_id": "original"})


def test_old_pointer_and_conflicting_flags_are_visible_without_exposing_private_data(tmp_path, monkeypatch):
    funding = _item("advice_funding", dict(confirmed_at="2026-12-11T12:00:00+08:00",
                                           review_due="2026-12-30", funding_version="private"))
    receipt = dict(fund_code=CODE, items=[_advice(tmp_path), funding])

    def lookup(conn, params):
        assert params["owner"] == "secret" and params["report"] == "original"
        assert params["attempt"].isoformat() == ATTEMPT and params["cutoff"] == CUTOFF
        return dict(ledger_match=True, report_by_cutoff=False, preference_in_report=True, funding_match=False)

    monkeypatch.setattr(check, "_query", lookup)
    ledger, funds = check._internal(None, tmp_path, receipt, "secret", CUTOFF)
    assert ledger["archive_current_flag"] == "CONFLICT" and ledger["latest_pointer_changed"]
    assert ledger["result"] == "REPORT_SNAPSHOT_MATCH" and ledger["report_by_cutoff"] is False
    assert funds["result"] == "FUNDING_UNRESOLVED" and funds["confirmed_by_cutoff"]
    assert not any(v in check.canonical([ledger, funds]) for v in ("secret", "private", "original", "later"))


def test_later_readback_cannot_replace_original(tmp_path):
    item = _advice(tmp_path, ("2026-12-16T11:59:00+08:00",))
    with pytest.raises(ValueError, match="ORIGINAL_NOT_BOUND"):
        check._archive(tmp_path, CODE, item)


def test_wrong_scope_or_changed_archive_rejected(tmp_path):
    item = _advice(tmp_path)
    path = next((tmp_path / "versions").glob("*.json"))
    _save(path, {"source_file": "different"})
    with pytest.raises(ValueError, match="ARCHIVE_CHANGED"):
        check._archive(tmp_path, CODE, item)
    with pytest.raises(ValueError, match="ROW_MISMATCH"):
        check._row({"fund_code": "008888", "items": [item]}, "advice_ledger")


def test_expired_funding_is_not_replaced_with_newer_data(tmp_path):
    funding = _item("advice_funding", dict(confirmed_at="2026-12-11T12:00:00+08:00",
                                           review_due=check.DAY, funding_version="private"))
    receipt = dict(fund_code=CODE, items=[_advice(tmp_path), funding])
    with pytest.raises(ValueError, match="FUNDING_TIME"):
        check._internal(None, tmp_path, receipt, "secret", CUTOFF)


def test_no_scan_or_actual_query_if_index_unavailable():
    conn = Mock()
    conn.execute.return_value.scalar_one.return_value = [{"Plan": {"Node Type": "Seq Scan"}}]
    with pytest.raises(ValueError, match="INDEX_REQUIRED"):
        check._query(conn, {})
    assert conn.execute.call_count == 1
    assert str(conn.execute.call_args.args[0]).startswith("EXPLAIN (FORMAT JSON)")


def test_calendar_requires_the_bound_version_and_profile(tmp_path):
    profile = dict(template="domestic", valuation_policy=check.DOMESTIC)
    window = check.window(CUTOFF)
    row = _item(check.CALENDAR, dict(profile=check.DOMESTIC, calendar_version=window["calendar_version"]))
    receipt = dict(fund_code=CODE, items=[row], window=window)
    assert check._calendar(tmp_path, receipt, profile, {}, CUTOFF)["result"] == "CN_WINDOW_MATCH"
    row["observations"]["calendar_version"] = "wrong"
    assert check._calendar(tmp_path, receipt, profile, {}, CUTOFF)["result"] == "CN_UNRESOLVED"


def test_cross_market_estimate_stays_pending_and_requires_the_exact_receipt(tmp_path):
    code = "017437"
    path = tmp_path / "worker-evidence/017437/derived/cutoff-source-and-business-review.json"
    binding = dict(fund_code=code, job_id="sample", cutoff=CUTOFF.isoformat())
    details = dict(status="REVIEW_REQUIRED", summary="待核", public_sources=[], next_source="日历")
    checksum = _save(path, dict(**binding, results_by_field={check.CALENDAR: details}))
    row = _item(check.CALENDAR, dict(**binding, field=check.CALENDAR, record=str(path)), code)
    row.update(**details, evidence_ref=str(path), evidence_sha256=checksum)
    receipt = dict(fund_code=code, job_id="sample", items=[row])
    profile = dict(template="overseas", valuation_policy=check.POLICY)
    business = dict(periods=[dict(status="ESTIMATED_SAVED", counts_as_dated_forecast=False,
                                  horizon="T20_V1", estimated_end_date="2027-01-15")])
    result = check._calendar(tmp_path, receipt, profile, business, CUTOFF)
    assert result["result"] == "CROSS_MARKET_PENDING" and result["recorded_estimates"] == {"T20_V1": "2027-01-15"}
    row["evidence_sha256"] = "0" * 64
    with pytest.raises(ValueError, match="CROSS_MARKET_EVIDENCE"):
        check._calendar(tmp_path, receipt, profile, business, CUTOFF)
