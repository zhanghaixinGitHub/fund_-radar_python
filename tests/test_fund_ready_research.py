"""隔离校验 008888 的行情入选范围。回执和事实查询由内存替身返回，不读取本机账户。"""

from datetime import date, datetime
from types import SimpleNamespace

import pytest
from app.services import fund_008888_quotes as quotes
from app.services import fund_ready_research as research
from app.services.fund_evidence_index import Scope

CUTOFF = datetime.fromisoformat("2026-12-22T00:30:00+08:00")
DAY = "2026-12-21"
ADDED = "688777.SH"
OLD = quotes.SYMBOLS[1]


@pytest.mark.parametrize("active", [False, True])
def test_approved_companies_follow_original_scope_cutoff_once_per_plan(monkeypatch, tmp_path, active):
    scope = Scope(research.digest("owner"), "008888", "batch", CUTOFF.isoformat())
    calls = []

    def book(at):
        calls.append(at)
        if not active:
            return None
        return dict(as_of="2026-09-30", target="159995", basis="DISCLOSED_ONLY",
                    reports={s: dict(received_at="2026-12-21T15:00:00+08:00") for s in ("008888", "159995")},
                    top10=[dict(code=s) for s in [ADDED, *quotes.SYMBOLS[2:]]])

    monkeypatch.setattr(quotes.documents, "active_book", book)
    monkeypatch.setattr(research, "calendar", lambda: ([date(2026, 12, 18), date(2026, 12, 21)], "test"))
    material, receipts = {}, {}
    store = SimpleNamespace(conn=None, verify=lambda bound, key: receipts[key] if bound == scope else None)
    monkeypatch.setattr(research, "inspect_use", lambda conn, bound, key: (receipts[key], material[key]))
    monkeypatch.setattr(research.repo, "read_node", lambda conn, key, kind: {"data": material[key]["fact"]})

    def pair(symbol):
        receipt = research.digest(symbol)
        field = "CLOSE:" + symbol
        value = {"close": "1.2", "ts_code": symbol}
        fact = dict(field=field, period=DAY, market="CN", kind="QUOTE", basis="PRICE", entity=quotes._entity(symbol),
                    value=value, value_hash=research.digest(value))
        material[receipt] = dict(fact=fact, raw_sha256=research.digest(value), published_at=DAY + "T17:30:00+08:00")
        receipts[receipt] = dict(receipt_id=receipt, fact_version_id=receipt)
        task = dict(fund_code="008888", field=field, required_date=DAY)
        return task, dict(task, status="REUSED_VERIFIED", evidence_index_ref=receipts[receipt])

    accepted, refused = (ADDED, OLD) if active else (OLD, ADDED)
    plan = research._research_plan_from_pairs(tmp_path, scope, {}, store, [pair(quotes.TARGET), pair(accepted)])
    facts, _ = plan.assemble(scope, material)
    assert calls == [CUTOFF] and set(facts["exchange_quotes"]) == {quotes.TARGET, accepted}
    with pytest.raises(ValueError, match="F03_READY_FIELD"):
        research._research_plan_from_pairs(tmp_path, scope, {}, store, [pair(refused)])
