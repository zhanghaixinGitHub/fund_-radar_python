"""固定比较产品 001728 的区间、真实日、授权及取件预算。"""

from datetime import date, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace

import pytest
from app.services import fund_002112_peer_trial as peer

AT = datetime.fromisoformat("2026-12-18T18:45:00+08:00")
DAYS = [str(d) for d in peer.calendar()[0] if peer.START <= str(d) <= peer.END]


def _point(day):
    return SimpleNamespace(nav_date=date.fromisoformat(day), ann_date=date.fromisoformat(day),
                           ts_code=peer.SYMBOL, unit_nav=Decimal("1.20"))


def test_off_calendar_and_missing_month_end_never_fill_gaps():
    other = ["2023-12-31", "2024-03-31", "2024-06-30"]
    ends = set({d[:7]: d for d in DAYS}.values()) - set(peer.OLD_ENDS)
    ordinary = [d for d in DAYS if d not in ends | set(peer.OLD_ENDS)][:179]
    table = {d: _point(d) for d in [*other, *ends, *ordinary]}
    row = peer._summary(table, DAYS, AT)
    assert row["observed"] == 212 and row["missing"] == 514 and row["raw_rows"] == 215
    assert row["off_calendar"] == other and not row["unverified_dates"]
    assert row["observed_month_ends"] == 33 and row["missing_month_ends"] == peer.OLD_ENDS
    assert not row["ready"] and row["interpolated"] == 0


def test_full_history_still_not_rating_approval():
    table = {d: _point(d) for d in DAYS}
    row = peer._summary(table, DAYS, AT)
    assert row["observed"] == 726 and row["observed_month_ends"] == 37
    assert row["old_month_ends_recovered"] == peer.OLD_ENDS
    assert not row["missing"] and not row["ready"]


@pytest.mark.parametrize("announcement", [None, AT.date(), AT.date() + timedelta(days=1), date(2022, 1, 1)])
def test_visibility_requires_valid_announcement_date(announcement):
    table = {d: _point(d) for d in DAYS}
    table[peer.END].ann_date = announcement
    row = peer._summary(table, DAYS, AT)
    assert row["missing"] == 1 and row["unverified_dates"] == row["missing_month_ends"] == [peer.END]


@pytest.fixture
def example(monkeypatch):
    entry = SimpleNamespace(ts_code=peer.SYMBOL, market="O", status="L", management="银华基金",
                            name="银华战略新兴定开混合", found_date=date(2015, 8, 27))
    rows = [_point(peer.START), _point(peer.END)]
    calls = []

    def fake(pages, api, params, *, limit):
        assert params["ts_code"] == peer.SYMBOL
        calls.append(api)
        if api == "fund_basic":
            assert limit == 2
            return [entry]
        assert api == "fund_nav" and limit == 1000
        assert params["start_date"] == "20231130" and params["end_date"] == "20261130"
        return rows

    monkeypatch.setattr(peer, "_ts_rows", fake)
    monkeypatch.setattr(peer, "_to_fund_basic", lambda row: row)
    monkeypatch.setattr(peer, "_to_fund_nav", lambda row: row)
    receipts = [dict(api=api, received_at=AT.isoformat(), receipt_sha256="r", request_sha256="q", sha256="s")
                for api in peer.APIS]
    return SimpleNamespace(entry=entry, rows=rows, calls=calls, receipts=receipts)


@pytest.mark.parametrize(("key", "value"), [
    ("ts_code", "001728.SH"), ("market", "E"), ("status", "D"), ("management", "其他基金"),
    ("name", "银华其他产品"), ("found_date", date(2024, 1, 1)),
])
def test_identity_mismatch_never_fetches_nav(example, key, value):
    setattr(example.entry, key, value)
    with pytest.raises(peer.SourceIssue, match="WRONG_FUND"):
        peer._fetch(example)
    assert example.calls == ["fund_basic"]


@pytest.mark.parametrize("error", ["duplicate", "invalid", "late", "wrong_share", "wrong_pages"])
def test_reject_incomplete_or_invalid_nav(example, error):
    if error == "duplicate":
        example.rows.append(example.rows[-1])
    elif error == "invalid":
        example.rows[0].unit_nav = Decimal("0")
    elif error == "late":
        example.rows[-1].nav_date = date(2026, 12, 1)
    elif error == "wrong_share":
        example.rows[-1].ts_code = "001729.OF"
    else:
        example.receipts.pop()
    with pytest.raises(peer.SourceIssue):
        peer._fetch(example)


def test_only_requested_code_and_period(example):
    table, receipts = peer._fetch(example)
    assert sorted(table) == [peer.START, peer.END]
    assert example.calls == list(peer.APIS) and len(receipts) == 2


@pytest.mark.parametrize("problem", ["scope", "late", "missing", "different", "grant", "owner"])
def test_no_late_mixed_or_wrong_scope_report(monkeypatch, tmp_path, example, problem):
    binding = dict(owner_hash="1")
    grant = SimpleNamespace(verified=AT - timedelta(days=1))
    monkeypatch.setattr(peer, "ROOT", tmp_path)
    monkeypatch.setattr(peer, "now", lambda: AT)
    monkeypatch.setattr(peer, "_owner", lambda: "2" if problem == "owner" else "1")
    monkeypatch.setattr(peer, "_context", lambda at: (grant, binding, DAYS))
    monkeypatch.setattr(peer, "_current_grant", lambda *a: problem != "grant")
    monkeypatch.setattr(peer, "get_engine", lambda: None)
    monkeypatch.setattr(peer, "Pages", lambda *a: example)
    head = dict(binding=binding if problem != "scope" else {}, started_at=AT.isoformat())
    _, proof = peer._fetch(example)
    seal = dict(anchor=peer.digest(head), checked_at=AT.isoformat(), proofs=proof if problem != "different" else [])
    p, q = peer._paths(binding)
    peer.save(p, head, share_materials=False)
    if problem != "missing":
        peer.save(q, seal, share_materials=False)
    result = peer.review(AT - timedelta(seconds=int(problem == "late")))
    assert result["observed"] is None and not result["ready"] and not result["network_requests"]


def test_future_or_wrong_month_cannot_load_dossier(monkeypatch):
    monkeypatch.setattr(peer, "now", lambda: AT)
    monkeypatch.setattr(peer, "dossier", lambda *a: pytest.fail("wrong period"))
    for at in (AT.replace(tzinfo=None), AT - timedelta(days=25), AT + timedelta(minutes=1)):
        assert peer.review(at)["status"] == "WRONG_MONTH"


def test_read_only_no_network():
    with pytest.raises(peer.SourceIssue, match="MISSING_ORIGINAL"):
        peer._no_network()
