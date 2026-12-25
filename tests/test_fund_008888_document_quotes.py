"""用隔离的首收原件、模拟供应商和内存索引验证披露换版，禁止访问真实账户或网络。"""

import json
from datetime import date, datetime, timedelta

import httpx
import pytest
from app.commands import fund_008888_trial as trial
from app.services import fund_008888_auto_receipts as auto
from app.services import fund_008888_daily_scope as daily
from app.services import fund_008888_quotes as chip
from app.services import fund_008888_rolling as rolling
from app.services import fund_008888_rolling_source as series
from app.services import fund_close_recovery as close
from app.services import fund_ready_runtime as runtime
from app.services import fund_ready_sources as ready
from app.services.direction_1d_protocol import digest
from app.services.fund_daily_supplements import task_key
from app.services.fund_exposure_common import read
from app.services.fund_exposure_quotes import Provider
from tests.test_fund_008888_auto_quotes import _save, _task
from tests.test_fund_008888_auto_quotes import batch as batch
from tests.test_fund_008888_quotes import AT, CUTOFF, DAY, SCOPE, task
from tests.test_fund_008888_quotes import case as case

OPEN = AT.replace(hour=17)
ADDED, REMOVED = "600001.SH", chip.SYMBOLS[-1]
SYMBOLS = (*chip.SYMBOLS[:-1], ADDED)


@pytest.fixture(autouse=True)
def isolate(tmp_path, monkeypatch):
    monkeypatch.setattr(chip.documents, "HOME", tmp_path / "watch")


@pytest.fixture
def replacement(monkeypatch):
    reports = {c: dict(version=digest(["correction", c]), published_on="2026-12-08",
                       received_at="2026-12-08T12:00:00+08:00") for c in (chip.CODE, "159995")}
    book = dict(as_of="2026-09-30", target="159995", basis="DISCLOSED_ONLY", reports=reports,
                top10=[dict(code=s, combined_pct="5") for s in SYMBOLS[1:]])
    monkeypatch.setattr(chip.documents, "active_book", lambda at: book if at >= OPEN else None)
    return book


def test_new_stock_first_receipt_registration_and_readback(case, replacement, monkeypatch, historical_tushare):
    requested = []

    def response(request):
        query = json.loads(request.content)
        symbol = query["params"]["ts_code"]
        requested.append(symbol)
        data = dict(fields=chip.FIELDS, items=[[symbol, "20261217", 101, 100, 1, 1000]], has_more=False)
        return httpx.Response(200, json=dict(code=0, data=data))

    client = httpx.Client
    monkeypatch.setattr(chip.quotes, "Provider", Provider)
    monkeypatch.setattr(chip.quotes, "initialize", lambda: {"maximum_provider_requests_per_command": 15})
    monkeypatch.setattr(chip.quotes, "permission", lambda: case.row)
    monkeypatch.setattr(chip.quotes, "get_settings", chip.get_settings)
    monkeypatch.setattr(chip.quotes, "now", chip.now)
    monkeypatch.setattr(chip.tushare_access, "require_free", lambda *_: None)
    monkeypatch.setattr(chip.tushare_access, "reserve_free", lambda *_: None)
    monkeypatch.setattr(chip.quotes.httpx, "Client", lambda **kw: client(transport=httpx.MockTransport(response), **kw))
    before = OPEN - timedelta(seconds=1)
    assert tuple(chip._roster(before)["symbols"]) == chip.SYMBOLS
    assert chip.disclosed_book(OPEN) == replacement
    assert tuple(chip.acquire()["rows"]) == SYMBOLS and requested == list(SYMBOLS)
    assert chip.acquire()["network_requests"] == 0
    case.time = CUTOFF + timedelta(minutes=2)
    service = ready.ReadySources(case.conn, directory=case.storage, budget=lambda: None, clock=chip.now)
    consumer = runtime.TransactionalSources(case.conn, service.source_factory(SCOPE), SCOPE, lambda: None)
    assert consumer.supports(chip.CODE, "CLOSE:" + ADDED) and not consumer.supports(chip.CODE, "CLOSE:" + REMOVED)
    row = consumer.consume(task(ADDED), scope=SCOPE)
    proof = row["evidence_index_ref"]
    with case.conn.begin():
        assert service.store.verify(SCOPE, proof["receipt_id"]) == proof
    assert requested == [*SYMBOLS, ADDED]
    assert chip.run(DAY)["observed"] == 11
    # 同样的代码、日期和原件也不能跨披露版本重新签成首收。
    replacement["reports"]["159995"]["version"] = digest("different")
    assert chip.run(DAY)["observed"] == 0 and len(requested) == 12


@pytest.mark.parametrize("problem", ["wrong_fund", "duplicate", "late", "unconfirmed", "incomplete"])
def test_invalid_pair_never_expands_collection(case, replacement, monkeypatch, problem):
    if problem == "wrong_fund":
        replacement["target"] = "002112"
    if problem == "duplicate":
        replacement["top10"][0] = replacement["top10"][1]
    if problem == "late":
        replacement["reports"]["159995"]["received_at"] = CUTOFF.isoformat()
    if problem == "incomplete":
        replacement["reports"].pop("159995")
    if problem == "unconfirmed":
        monkeypatch.setattr(chip.documents, "active_book", lambda at: None)
        monkeypatch.setattr(chip, "_disclosed", lambda at: (replacement, None))
    with pytest.raises(ValueError):
        chip.acquire()
    assert not case.calls


def test_local_auto_receipt_respects_frozen_symbols(batch, replacement, monkeypatch):
    batch.roster.update(symbols=list(SYMBOLS), reports=replacement["reports"])
    path = batch.directory / "fund-profiles.json"
    profile = read(path)[chip.CODE]
    profile["market_references"][ADDED] = chip.URL
    profile["market_portfolio"]["roster_version"] = digest(batch.roster)
    _save(path, {chip.CODE: profile})
    monkeypatch.setattr(daily, "_verified", lambda *_: profile["market_portfolio"])
    batch.write(ADDED)
    item = _task(ADDED)
    result = auto._collect("quotes", batch.directory, batch.state, [item, _task(REMOVED)], quotes={},
                           guard=lambda: None, clock=chip.now)
    assert result[task_key(item)]["status"] == "REUSED_VERIFIED"
    assert result[task_key(_task(REMOVED))]["status"] == "REVIEW_REQUIRED"


def test_audit_matches_original_session_even_after_later_correction(replacement, monkeypatch):
    def observed(symbol):
        return dict(status="OBSERVED", received_at=AT.isoformat(), receipt=digest(symbol))

    idx = {s: observed(s) for s in close.sources.SYMBOLS[chip.CODE]}
    grants = dict.fromkeys(("index_daily", "daily", "fund_daily"), "v")
    monkeypatch.setattr(trial, "_indices", lambda d, at: dict(period=d, rows=idx, grants=grants))
    rows = {s: observed(s) for s in SYMBOLS}
    monkeypatch.setattr(chip, "run", lambda d: dict(period=d, cutoff=CUTOFF.isoformat(), network_requests=0, rows=rows))
    assert len(close._audit(AT.date(), CUTOFF + timedelta(days=5))["receipts"]) == 14
    rows[REMOVED] = rows.pop(ADDED)
    with pytest.raises(ValueError, match="CLOSE_BINDING"):
        close._audit(AT.date(), CUTOFF)


def test_rolling_uses_verified_weights_and_rejects_predisclosure_days(replacement, monkeypatch):
    days = [date(2027, 1, d) for d in (14, 15, 18, 19, 20, 21)]
    at = datetime.combine(days[-1], AT.timetz())
    replacement["as_of"] = "2026-12-31"
    for report in replacement["reports"].values():
        report.update(published_on="2027-01-10", received_at="2027-01-10T19:00:00+08:00")
    monkeypatch.setattr(series, "calendar", lambda: (days, "test"))
    monkeypatch.setattr(series, "required_session", lambda at: str(days[-1]))
    monkeypatch.setattr(series, "_disclosed", lambda at: pytest.fail("不能读旧版报告"))
    monkeypatch.setattr(chip, "_owner", lambda: "owner")
    monkeypatch.setattr(series, "grant_at", lambda at: {"version": "fixture"})
    ctx = series.context(at)
    requests = list(rolling.requests(ctx["days"], stocks=ctx["weights"]))
    assert [q["params"]["ts_code"] for q in requests if q["api"] == "daily"] == list(SYMBOLS[1:])
    assert len(requests) == 22 and ctx["roster"]["as_of"] == "2026-12-31"
    with pytest.raises(ValueError, match="WRONG_SHARE"):
        series.query("daily", REMOVED, ctx["days"])
    rogue = series.query("daily", REMOVED, ctx["days"], stocks=[REMOVED])
    with pytest.raises(ValueError, match="WRONG_SHARE"):
        series._identity(ctx, rogue)
    replacement["reports"]["159995"]["published_on"] = str(days[1])
    with pytest.raises(ValueError, match="WRONG_SHARE"):
        series.context(at)
