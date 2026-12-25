"""官网日线隔离联测。模拟网络、授权、时钟与持仓，真实运行首收、SQLite 签收、重开和冻结。"""

import json
from datetime import datetime
from types import SimpleNamespace

import pytest
from app.models.fund_evidence_v1 import TABLES, usage
from app.services import fund_008888_free_close as free
from app.services import fund_008888_free_evidence as public
from app.services import fund_008888_freeze_market as freeze
from app.services import fund_daily_evidence as daily
from app.services import fund_evidence_index as index
from app.services import fund_ready_sources as ready
from app.services.direction_1d_protocol import digest
from app.services.fund_f03_preparation import _verified
from app.services.fund_ready_sources_receipts import check
from sqlalchemy import create_engine, func, select

from test_fund_008888_public_quotes import CNI, ETF, HS, ZZ, _cn, _cs, _raw, _sz

DAY = "2026-12-24"
SEEN = datetime.fromisoformat("2026-12-24T17:05:00+08:00")
CUTOFF = datetime.fromisoformat("2026-12-25T00:30:00+08:00")
CHECK = datetime.fromisoformat("2026-12-25T00:35:00+08:00")
OWNER = digest("test-owner")
SCOPE = index.Scope(OWNER, "008888", "test-public-close", CUTOFF.isoformat())


def _samples():
    """沿用发布方字段形态，只将模拟日历平移一日以进入新路径。"""
    docs = {HS: _cs(HS), ZZ: _cs(ZZ), ETF: _sz(), CNI: _cn()}
    for symbol in (HS, ZZ):
        for row, when in zip(docs[symbol]["data"], ("20261223", "20261224"), strict=True):
            row["tradeDate"] = when
    for row in docs[CNI]["data"]["data"]:
        row[0] += 86_400_000
    for row, when in zip(docs[ETF][0]["data"], (DAY, "2026-12-23"), strict=True):
        row["jyrq"] = when
    return docs


def _task(symbol):
    return dict(fund_code="008888", field="CLOSE:" + symbol, required_date=DAY,
                information_cutoff=CUTOFF.isoformat())


@pytest.fixture
def site(tmp_path, monkeypatch):
    state = SimpleNamespace(at=SEEN, calls=[], docs=_samples(), allowed=set(free.public.SOURCES))
    root = tmp_path / ".local-runs"
    monkeypatch.setattr(daily, "PYTHON_ROOT", tmp_path)
    monkeypatch.setattr(free, "HOME", root / "close")
    monkeypatch.setattr(free, "check_storage", lambda: None)
    monkeypatch.setattr(free.chip, "_owner", lambda: OWNER)
    monkeypatch.setattr(free.chip, "_session", lambda: pytest.fail("测试不能打开正式数据库"))
    for module in (free, public):
        monkeypatch.setattr(module, "now", lambda: state.at)

    def grant(symbol, at):
        check(symbol in state.allowed, "NO_PERMISSION")
        return dict(version=digest(["test-grant", symbol]), valid_from=index.stamp("2026-12-01T00:00:00+08:00"),
                    rate=4, retention=7)

    def fetch(q, *, before_send):
        before_send()
        assert q == free.request(q["symbol"], DAY)
        state.calls.append((q["symbol"], state.at))
        raw = _raw(state.docs[q["symbol"]])
        state.at = getattr(state, "received", state.at)
        return raw, state.at

    def reference(code, symbol):
        assert code == "008888" and symbol in (HS, ZZ, CNI)
        return dict(subject="fund:008888", related="index:" + symbol, kind="INDEX", valid_from="2026-10-01",
                    disclosed="2026-10-30T10:00:00+08:00", version=digest(["test-relation", symbol]))

    def roster(at):
        return dict(as_of="2026-09-30", symbols=list(free.chip.SYMBOLS),
                    reports={s: dict(received_at="2026-10-30T10:00:00+08:00") for s in ("008888", "159995")})

    monkeypatch.setattr(free, "grant", grant)
    monkeypatch.setattr(free.public, "fetch", fetch)
    monkeypatch.setattr(public.sources, "reference", reference)
    monkeypatch.setattr(free.chip, "_roster", roster)
    monkeypatch.setattr(free.chip.ChipQuotes, "roster_at", staticmethod(roster))
    db = create_engine("sqlite://")
    try:
        with db.connect() as conn:
            with conn.begin():
                for table in TABLES:
                    table.create(conn)
            state.conn = conn
            state.ready = lambda: ready.ReadySources(conn, directory=root / "ready", budget=lambda: None,
                                                     clock=lambda: state.at)
            yield state
    finally:
        db.dispose()


def _prefetch(s):
    report = free.prefetch(DAY)
    assert report["retry_at"] is None
    assert {k: row["status"] for k, row in report["rows"].items()} == dict.fromkeys(s.docs, "VERIFIED")
    assert len(s.calls) == 4
    assert free.prefetch(DAY) == report and len(s.calls) == 4
    s.at = CHECK
    for symbol, doc in s.docs.items():
        item, raw, grant, expires = free.first(symbol, DAY, CHECK, OWNER, cutoff=CUTOFF)
        assert raw == _raw(doc) and item["received_at"] == SEEN.isoformat() and expires > CHECK
        assert item["grant"] == grant["version"] and digest(item) == report["rows"][symbol]["receipt"]


def _sign(s, symbols):
    source = s.ready().source_factory(SCOPE)
    rows = {}
    with s.conn.begin():
        for symbol in symbols:
            task = _task(symbol)
            row = source.consume(task, scope=SCOPE)
            assert row["status"] == "REUSED_VERIFIED", row["observations"]
            assert row["observations"]["route"] == free.public.SOURCES[symbol][0]
            row.update(information_cutoff=SCOPE.cutoff, attempted_at=CHECK.isoformat())
            rows[symbol] = row
    return rows


@pytest.mark.parametrize("personal", [False, True], ids=["separate-limits", "personal-shared-limits"])
def test_four_issuer_receipts_reopen_in_sqlite_and_freeze(site, monkeypatch, personal):
    if personal:
        allowed = free.grant

        def grant(symbol, at):
            rate = len(free.personal.POLICIES[free.public.SOURCES[symbol][0]][2])
            return dict(allowed(symbol, at), rate=rate, personal=True)

        monkeypatch.setattr(free, "grant", grant)
    _prefetch(site)
    assert not (free.HOME / "checks").exists()
    # 查变时排版可以变化。须重读新响应，并核对同一交易日的全部价格字段。
    site.docs[HS]["msg"] = "Success"
    rows = _sign(site, site.docs)
    assert len(site.calls) == 8
    reopened = site.ready()
    ids = reopened.receipts(SCOPE)
    assert set(ids) == {"CLOSE:" + s for s in site.docs}
    assert site.conn.scalar(select(func.count()).select_from(usage)) == 4
    records = _verified(SimpleNamespace(store=reopened.store, scope=SCOPE, receipts=list(ids.values())))
    quotes = {}
    for row in rows.values():
        key = ids[row["field"]]
        ref, proof = index.inspect_use(site.conn, SCOPE, key)
        assert reopened.store.verify(SCOPE, key) == ref == row["evidence_index_ref"]
        assert proof["published_at"] == proof["received_at"] == index.stamp(SEEN)
        assert proof["checked_at"] == index.stamp(CHECK)
        quotes[key] = row, proof
    market, docs = freeze._current(records, quotes, CUTOFF, DAY)
    assert set(market) == set(site.docs) and len(docs) == 4
    for symbol, doc in site.docs.items():
        values = free.public.parse(free.request(symbol, DAY), _raw(doc))
        quote = market[symbol]
        assert quote["date"] == DAY and quote["close"] == values["close"]
        assert quote["turnover_thousand_cny"] == values["amount"]
        assert json.loads(docs[quote["source_ref"]]["body"]) == values
    daily.validate_reading_evidence(dict(fund_code=SCOPE.fund_code, documents=list(docs.values())),
                                    [dict(kind="DOCUMENT", ref=key) for key in docs], CUTOFF)
    assert len(site.calls) == 8


def test_revoke_grant_blocks_already_signed_quote(site):
    _prefetch(site)
    key = _sign(site, [ETF])[ETF]["evidence_index_ref"]["receipt_id"]
    site.allowed.remove(ETF)
    with pytest.raises(ValueError):
        site.ready().store.verify(SCOPE, key)
    result = site.ready().source_factory(SCOPE).consume(_task(ETF), scope=SCOPE)
    assert result["status"] == "ACCESS_REQUIRED" and "evidence_index_ref" not in result
    assert len(site.calls) == 5


def test_changed_amount_cannot_certify_unchanged_price(site):
    _prefetch(site)
    site.docs[CNI]["data"]["data"][1][8] += 1000
    with site.conn.begin():
        result = site.ready().source_factory(SCOPE).consume(_task(CNI), scope=SCOPE)
    assert result["status"] == "MISMATCH" and result["observations"]["reason"] == "CONFLICT", result["observations"]
    assert "evidence_index_ref" not in result and site.ready().receipts(SCOPE) == {}


def test_late_first_response_creates_no_receipt(site):
    site.received = CUTOFF
    with pytest.raises(ValueError, match="LATE"):
        free.prefetch(DAY)
    assert len(site.calls) == 1
    assert not (free.HOME / "receipts").exists()
    site.at = CHECK
    for symbol in site.docs:
        with pytest.raises((ValueError, FileNotFoundError)):
            free.first(symbol, DAY, CHECK, OWNER, cutoff=CUTOFF)
    assert site.ready().receipts(SCOPE) == {}


def test_revoked_before_prefetch_does_not_send_or_block_other_symbols(site):
    site.allowed.remove(HS)
    rows = free.prefetch(DAY)["rows"]
    assert rows[HS]["status"] == "ACCESS_REQUIRED" and "receipt" not in rows[HS]
    assert {symbol for symbol, _ in site.calls} == site.allowed
    assert all(rows[s]["status"] == "VERIFIED" for s in site.allowed)


@pytest.mark.parametrize("which", ["original", "check", "fresh"])
def test_modified_files_invalidate_a_signed_quote_without_redownloading(site, which):
    _prefetch(site)
    site.docs[HS]["msg"] = "Success"
    row = _sign(site, [HS])[HS]
    key = row["evidence_index_ref"]["receipt_id"]
    _, proof = index.inspect_use(site.conn, SCOPE, key)
    root = free.HOME / "checks"
    if which == "original":
        path = free.raw_path(row["evidence_sha256"])
    elif which == "check":
        path = root / (proof["check_locator"] + ".check")
    else:
        path, = root.glob("*.public")
    assert path.is_file() and path.is_relative_to(free.HOME)
    path.write_bytes(b"{}")
    with pytest.raises((ValueError, KeyError)):
        site.ready().store.verify(SCOPE, key)
    assert len(site.calls) == 5
