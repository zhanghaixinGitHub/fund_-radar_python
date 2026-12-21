"""002112 的试跑行情和历史评分原件分开验收。"""

import json
from contextlib import nullcontext
from datetime import date, datetime, timedelta
from types import SimpleNamespace

import pytest
from app.services import fund_002112_trial_sources as s

DAY = "2026-12-18"
AT = datetime.fromisoformat(DAY + "T18:40:00+08:00")
END = datetime.fromisoformat("2026-12-19T00:30:00+08:00")
TS = "2026-12-16T02:57:57+00:00"


@pytest.fixture
def case(monkeypatch, tmp_path):
    old_days = [str(day) for day in s.calendar()[0] if "2023-11-30" <= str(day) <= s.LEVELS[0]]
    contract = dict(original=dict(term_found=True, sha256="old"), effective=s.LEVELS[1],
                    weights_pct={s.CSI_KEY: 85, "CBA00203": 15}, levels_required=list(s.LEVELS),
                    term_deposit_after_tax=dict(dates_hash=s.digest(old_days), sessions=len(old_days)),
                    bond=dict(field="CLOSE:CBA00203", metric="QJZS_00", official_mapping_verified=False,
                              written_permission_verified=False, identities=["a", "b"]))
    doc = dict(terms=dict(contracts={s.CODE: contract}, pbc=dict(production_usable=False), proofs=dict(cash_rate={})))
    doc["content_hash"] = s.digest(doc)
    path = tmp_path / "terms.json"
    path.write_text(json.dumps(doc), encoding="utf-8")
    monkeypatch.setattr(s, "DOCUMENT", path)
    monkeypatch.setattr(s, "PIN", s.sha256(path.read_bytes()).hexdigest())
    state = SimpleNamespace(owner="user", position=True, precision="NO_PERMISSION", held={}, first={},
                            at=AT, changes=False, called=[])
    for symbol, period in ([(k, DAY) for k in s.SYMBOLS[s.CODE]] + [(s.CSI_KEY, p) for p in s.LEVELS]):
        query = s.request(symbol, period)
        item = dict(query, received_at=AT.isoformat(), sha256=s.digest(query))
        state.held[symbol, period] = item
        state.first[s.digest(query)] = dict(grant="grant", locator=s.digest(item))

    def cached(symbol, period, *, cutoff):
        state.called.append((symbol, period))
        if state.changes:
            state.owner = "new"
        item = state.held.get((symbol, period))
        if item:
            return {}, item

    def precision(item, at, *, owner_hash, purpose):
        assert owner_hash == s.digest("user")
        assert purpose == ("PREDICTION" if item["params"]["trade_date"] == DAY.replace("-", "") else "RATING")
        return dict(status=state.precision)

    src = SimpleNamespace(conn=object(), provider=None, cached=cached, precision=precision,
                          proofs=SimpleNamespace(path=lambda folder, key: key))
    monkeypatch.setattr(s, "now", lambda: state.at)
    monkeypatch.setattr(s, "owner_id", lambda: state.owner)
    monkeypatch.setattr(s, "_holdings", lambda owner, code: {code: True} if state.position else {})
    monkeypatch.setattr(s, "read", lambda p: state.first[p])
    monkeypatch.setattr(s, "_session", lambda: nullcontext(SimpleNamespace(connection=lambda: src.conn)))
    monkeypatch.setattr(s, "ReadySources", lambda *a, **kw: src)
    monkeypatch.setattr(s, "permission", lambda *a: dict(version="grant", valid_from=TS))
    monkeypatch.setattr(s, "_existing", lambda *a: dict(status="NO_PERMISSION"))
    monkeypatch.setattr(s, "reference", lambda *a: dict(disclosed=TS, valid_from=TS[:10]))
    return state


def test_observation_separate_from_use_and_eligibility(case):
    result = s.review(AT, DAY)
    assert result["expected"] == result["observed"] == 3
    assert result["eligible"] == 2 and result["blocking"] == ["CSI_PRECISION_OR_RIGHTS"]
    assert result["status"] == "DEFER" and not result["dispatch_requested"]
    assert result["rows"][s.CSI_KEY]["provider_symbol"] == "000171.CSI"
    assert result["network_requests"] == result["production_writes"] == 0
    contract = result["benchmark"]
    assert contract["term_deposit_after_tax"]["sessions"] == 725
    assert contract["term_deposit_after_tax"]["eligible_days"] == 0
    assert contract["weights_pct"] == {s.CSI_KEY: 85, "CBA00203": 15}
    assert contract["equity_index"]["price_points"] == 2 and not contract["equity_index"]["eligible"]
    assert not contract["bond_index"]["mapping_verified"] and not contract["bond_index"]["written_permission_verified"]


@pytest.mark.parametrize("precision", ["DENIED", "ROUNDING_REVIEW", "CONFLICT", "PRECISION_REVIEW"])
def test_only_exact_matches_admit_csi(case, precision):
    case.precision = precision
    result = s.review(AT, DAY)
    assert result["eligible"] == 2 and result["rows"][s.CSI_KEY]["reason"] == precision


def test_match_not_whole_benchmark_or_automatic_release(case):
    case.precision = "MATCH"
    result = s.review(AT, DAY)
    assert result["eligible"] == 3 and not result["blocking"]
    assert result["benchmark"]["equity_index"]["eligible"] == 2
    assert not result["benchmark"]["ready"] and not result["dispatch_requested"]


@pytest.mark.parametrize("failure", ["missing", "unbound", "grant", "locator", "old", "late", "wrong_day"])
def test_bad_receipt_blocks_one_row(case, failure):
    symbol = "000300.SH"
    item = case.held[symbol, DAY]
    key = s.digest(s.request(symbol, DAY))
    if failure == "missing":
        del case.held[symbol, DAY]
    elif failure == "unbound":
        del case.first[key]
    elif failure in {"grant", "locator"}:
        case.first[key][failure] = "wrong"
    else:
        if failure == "wrong_day":
            item["params"]["trade_date"] = "20261217"
        else:
            item["received_at"] = (AT - timedelta(hours=2) if failure == "old" else END).isoformat()
        case.first[key]["locator"] = s.digest(item)
    result = s.review(AT, DAY)
    assert result["observed"] == 2 and "INDEX_RECEIPTS" in result["blocking"]
    assert not result["rows"][symbol]["eligible"]


def test_calendar_and_wrong_dates(case):
    with pytest.raises(s.Unavailable):
        s.review(AT.replace(tzinfo=None), DAY)
    with pytest.raises(s.Unavailable):
        s.review(AT + timedelta(seconds=1), DAY)
    with pytest.raises(s.Unavailable):
        s.review(AT, "2026-12-17")
    assert not case.called
    result = s.review(AT.replace(hour=16), DAY)
    assert result["blocking"] == ["WAIT_FOR_CLOSE"]
    assert all(d != DAY for _, d in case.called)


def test_weekend_reuse_keeps_original_collection_limit(case):
    case.at = END + timedelta(hours=1)
    result = s.review(case.at, DAY)
    assert result["cutoff"] == (END + timedelta(days=1)).isoformat()
    assert result["receipt_cutoff"] == END.isoformat()
    first = case.held["000300.SH", DAY]
    first["received_at"] = END.isoformat()
    case.first[s.digest(s.request("000300.SH", DAY))]["locator"] = s.digest(first)
    assert s.review(case.at, DAY)["observed"] == 2


def test_no_position_or_changed_account(case):
    case.position = False
    assert s.review(AT, DAY)["status"] == "NO_POSITIVE_POSITION"
    assert not case.called
    case.position = case.changes = True
    with pytest.raises(s.Unavailable, match="DENIED"):
        s.review(AT, DAY)


def test_benchmark_unknown_month_or_different_contract(case, monkeypatch, tmp_path):
    assert s._benchmark(None, None, "owner", AT.replace(month=11))["status"] == "MONTH_CHANGED"
    dummy = tmp_path / "bad.json"
    dummy.write_text("{}", encoding="utf-8")
    monkeypatch.setattr(s, "DOCUMENT", dummy)
    with pytest.raises(s.Unavailable, match="VERSION_CHANGED"):
        s._terms()


def test_no_network_or_inferred_unknown_calendar(case, monkeypatch):
    with pytest.raises(AssertionError):
        s._no_request()
    monkeypatch.setattr(s, "calendar", lambda: ((date.fromisoformat(DAY),), "test"))
    with pytest.raises(s.Unavailable, match="WRONG_BASIS"):
        s._terms()
