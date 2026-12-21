from datetime import datetime
from hashlib import sha256
from types import SimpleNamespace

import pytest
from app.commands import fund_daily_source_audit as audit
from app.services.fund_evidence_index import Scope
from app.services.fund_f03_sources import Unavailable


def test_contract_change_does_not_backfill_or_reclassify_old_dates():
    dates = ["2023-11-30", "2026-11-27", "2026-11-30"]
    assert audit._history(dates) == dict(old_basis_days=2, new_basis_days=1, first_new_day="2026-11-30",
                                         previous_session_to_check="2026-11-27", historical_terms_verified=False)
    assert audit._history(dates[:2])["previous_session_to_check"] is None
    assert audit._history(dates[-1:])["previous_session_to_check"] is None


def test_overlap_and_non_trading_dates_require_mapping():
    days = ["2024-06-28", "2024-06-30"]
    assert audit._cash(days[:1], days) == dict(shared_dates=1, distinct_dates=2, only_008888=[],
                                               only_017437=["2024-06-30"], reuse_approved=False)
    assert audit._mapping(dict(ndx=days, cny_fixing=days))["weekend_dates"] == ["2024-06-30"]


def test_baseline_hash_and_size(tmp_path):
    path = tmp_path / "source.json"
    path.write_bytes(b'{"sample":1}')
    sha = sha256(path.read_bytes()).hexdigest()
    assert audit._pinned(path, sha) == {"sample": 1}
    with pytest.raises(ValueError, match="PATH"):
        audit._pinned(path, sha, limit=1)
    path.write_bytes(b'{"sample":2}')
    with pytest.raises(ValueError, match="BASELINE_CHANGED"):
        audit._pinned(path, sha)


def test_shared_lookup_is_once_and_never_replaces_missing_with_late(monkeypatch):
    calls = []

    def cached(symbol, day, *, cutoff):
        calls.append(symbol)
        if symbol == "000171.SH":
            raise Unavailable("LATE")
        return None

    monkeypatch.setattr(audit, "required_session", lambda instant: "2026-12-16")
    funds = {code: dict(cutoff="2026-12-17T00:30:00+08:00", sources=dict(fields=["000300.SH", symbol]))
             for code, symbol in (("002112", "000171.SH"), ("008888", "980017.SZ"))}
    result = audit._domestic(SimpleNamespace(cached=cached), funds)
    assert calls == ["000300.SH", "000171.SH", "980017.SZ"]
    assert result["000171.SH"]["status"] == "LATE"
    assert result["000300.SH"]["status"] == "NO_CAPTURE"
    assert result["000300.SH"]["funds"] == ["002112", "008888"]
    with pytest.raises(RuntimeError, match="NO_FETCH"):
        audit._no_fetch()


@pytest.mark.parametrize(("change", "expected"), [
    (None, "NO_MATCH"),
    ({"owner_hash": "c" * 64}, "SCOPE_OR_TIME_MISMATCH"),
    ({"valid_from": "2026-12-17T07:00:01+08:00"}, "SCOPE_OR_TIME_MISMATCH"),
    ({"expires_at": "2026-12-17T12:00:00+08:00"}, "SCOPE_OR_TIME_MISMATCH"),
    ({"period": "2026-12-15"}, "SCOPE_OR_TIME_MISMATCH"),
    ({}, "GRANT_ONLY"),
])
def test_permissions_bound_to_cutoff_and_recheck(change, expected):
    scope = Scope("a" * 64, "017437", "audit-test", "2026-12-17T07:00:00+08:00")
    at = datetime.fromisoformat("2026-12-17T12:00:00+08:00")

    def authorize(s, source, fact, purpose):
        assert source["provider"] == "UST" and purpose == "PREDICTION"
        if change is None:
            return None
        grant = dict(**source, **fact, owner_hash=s.owner_hash, fund_code=s.fund_code, purpose=purpose,
                     valid_from=s.cutoff, expires_at="2027-01-01T00:00:00+08:00", version="b" * 64, allowed=True)
        grant.update(change)
        return grant

    access = SimpleNamespace(authorize=authorize)
    assert audit._grant(access, scope, "US_REAL_YIELD", "2026-12-16", at) == expected
