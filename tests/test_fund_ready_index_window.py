"""阶段 4 境内预取和 T11。原件、账号、许可、时钟、传输和业务事务全部隔离。"""

import json
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from datetime import datetime, timedelta
from threading import Barrier
from types import SimpleNamespace

import httpx
import pytest
from app.commands import fund_ready_sources as command
from app.repositories import fund_evidence_index as repo
from app.services import fund_exposure_quotes as quotes
from app.services import fund_ready_index_precision as precision
from app.services import fund_ready_sources_receipts as receipts
from app.services.direction_1d_protocol import canonical, digest
from app.services.fund_evidence_index import Scope
from app.services.fund_evidence_quotes import CSI_CODE, CSI_KEY
from app.services.fund_exposure_common import blob, save
from app.services.fund_f03_sources import Unavailable
from app.services.fund_ready_index_window import query_lock, window

from test_fund_ready_sources import CUTOFF, DAY, EARLY, LATER, SYMBOL, consume, official, reason, scope, stage
from test_fund_ready_sources import case as case


@pytest.fixture
def run(case, monkeypatch):
    case.held = ["002112", "008888"]
    monkeypatch.setattr(command, "owner_id", lambda: "owner")
    monkeypatch.setattr(command, "_holdings", lambda owner, code: {code: 1} if code in case.held else {})
    monkeypatch.setattr(command, "storage_check", lambda start: None)
    conn = SimpleNamespace(execute=lambda sql: pytest.fail() if str(sql) != "SET TRANSACTION READ ONLY" else None)
    monkeypatch.setattr(command, "get_engine", lambda: SimpleNamespace(begin=lambda: nullcontext(conn)))
    monkeypatch.setattr(command, "ReadySources", lambda *_args, **_kwargs: case.open_sources())
    return lambda **kwargs: command.prefetch_held(clock=lambda: case.time, **kwargs)


def test_dynamic_scope_same_day_shared_once_per_symbol_and_authorization_per_fund(run, case):
    first = run()
    assert first["status"] == "PENDING" and first["period"] == DAY and first["cutoff"] == CUTOFF
    rows = {item["symbol"]: item for item in first["items"]}
    assert set(rows) == {SYMBOL, "000905.SH", "980017.SZ", CSI_KEY}
    assert rows[SYMBOL]["checks"] == dict.fromkeys(case.held, "OBSERVED")
    assert rows[CSI_KEY]["provider_symbol"] == CSI_CODE and rows[CSI_KEY]["reason"] == "NO_PERMISSION"
    assert rows[CSI_KEY]["observed"] and rows[CSI_KEY]["consumers"] == ["002112"]
    assert len(case.calls) == len(list(case.raw.glob("*.json"))) == 4
    assert run() == first and len(case.calls) == 4
    official(case)
    assert run()["status"] == "OBSERVED" and len(case.calls) == 4
    case.held = ["008888"]
    second = run()
    assert len(second["items"]) == 3 and all(r["consumers"] == ["008888"] for r in second["items"])
    case.held = []
    assert run()["status"] == "NO_POSITIVE_POSITION" and len(case.calls) == 4


@pytest.mark.parametrize("when,period", [
    ("2026-12-16T16:59:59", None), ("2026-12-16T17:00:00", DAY),
    ("2026-12-17T00:00:00", DAY), ("2026-12-17T00:29:59", DAY),
    ("2026-12-17T00:30:00", None), ("2026-12-19T00:29:59", "2026-12-18"),
    ("2026-12-19T17:00:00", None), ("2026-12-20T00:01:00", None),
])
def test_bjt_window_excludes_non_sessions_and_cutoff(run, case, when, period):
    case.time = datetime.fromisoformat(when + "+08:00")
    if period:
        assert window(case.time)[0] == period
        assert run(code="008888", symbol=SYMBOL)["status"] == "OBSERVED"
    else:
        assert run()["status"] == "OUTSIDE_WINDOW" and not case.calls


def test_reject_delayed_response_and_clock_override(run, case):
    case.time = datetime.fromisoformat(CUTOFF)
    assert run(at=EARLY)["status"] == "OUTSIDE_WINDOW" and not case.calls
    case.time -= timedelta(seconds=1)
    call = case.provider.query

    def delayed(**kw):
        case.time += timedelta(seconds=2)
        return call(**kw)

    case.provider.query = delayed
    assert run(code="008888", symbol=SYMBOL)["items"][0]["reason"] == "LATE"
    assert reason(consume(case, scope("008888"))) == "LATE" and len(case.calls) == 1


@pytest.mark.parametrize("issue,wait", [("empty", 60), ("throttled", 90), ("timeout", 5), ("denied", None)])
def test_once_only_retry_honors_backoff_across_restarts(run, case, issue, wait):
    attempts = []

    def failed(**kw):
        attempts.append(kw)
        if issue == "empty":
            return dict(code=0, data=dict(fields=kw["fields"], items=[], has_more=False)), None
        if issue == "timeout":
            raise TimeoutError
        response = httpx.Response(429 if issue == "throttled" else 403, headers={"Retry-After": "5400"})
        raise httpx.HTTPStatusError("sensitive", request=httpx.Request("POST", "https://example.invalid"),
                                    response=response)

    case.provider.query = failed
    result = run(symbol=SYMBOL)
    assert result["status"] == "PENDING" and "sensitive" not in canonical(result)
    assert result["retry_at"] == ((EARLY + timedelta(minutes=wait)).isoformat() if wait else None)
    assert run(symbol=SYMBOL) == result and len(attempts) == 1
    case.time += timedelta(minutes=wait or 100)
    assert run(symbol=SYMBOL)["retry_at"] is None
    case.time += timedelta(hours=1)
    assert run(symbol=SYMBOL)["status"] == "PENDING"
    assert len(attempts) == (2 if wait else 1)


def test_one_temporary_symbol_never_refetches_the_others(run, case):
    official(case)
    call = case.provider.query

    def limited(**kw):
        if kw["params"]["ts_code"] == SYMBOL:
            raise TimeoutError
        return call(**kw)

    case.provider.query = limited
    assert run()["status"] == "PENDING" and len(case.calls) == 3
    case.provider.query = call
    case.time += timedelta(minutes=5)
    assert run()["status"] == "OBSERVED" and len(case.calls) == 4
    assert run()["status"] == "OBSERVED" and len(case.calls) == 4


def test_source_backoff_blocks_other_symbols_but_never_blocks_verified_local_replay(run, case):
    official(case)
    assert run(symbol=SYMBOL)["status"] == "OBSERVED"
    query = case.provider.query
    calls = []

    def throttled(**kw):
        calls.append(kw["params"]["ts_code"])
        raise httpx.HTTPStatusError("limited", request=httpx.Request("POST", "https://example.invalid"),
                                    response=httpx.Response(429, headers={"Retry-After": "1800"}))

    case.provider.query = throttled
    first = run()
    assert first["items"][0]["status"] == "OBSERVED"
    assert [item["attempts"] for item in first["items"][1:]] == [1, 0, 0]
    assert all(item["reason"] == "RATE_LIMITED" for item in first["items"][1:])
    assert run() == first and calls == ["000905.SH"]
    case.provider.query = query
    case.time += timedelta(minutes=30)
    assert run()["status"] == "OBSERVED" and len(case.calls) == 4


def test_one_receipt_for_two_independent_workers(case):
    gate = Barrier(2)
    sources = [case.source, case.open_sources()]

    def work(index):
        gate.wait(timeout=5)
        return sources[index].observe(("002112", "008888")[index], SYMBOL, DAY)

    with ThreadPoolExecutor(max_workers=2) as pool:
        left, right = pool.map(work, range(2))
    assert left == right and len(case.calls) == 1
    assert len(list(case.raw.glob("*.json"))) == 1


def test_lock_excludes_another_process_and_releases_on_exit(case):
    query = receipts.request(SYMBOL, DAY)
    probe = """
import sys, os
with open(sys.argv[1], 'a+b') as f:
    try:
        if os.name == 'nt':
            import msvcrt
            f.seek(0)
            msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except (BlockingIOError, PermissionError):
        sys.exit(13)
"""
    path = case.source.proofs.path("locks", digest(query)).with_suffix(".lock")
    args = [sys.executable, "-I", "-B", "-c", probe, str(path)]
    with query_lock(case.source.proofs, query):
        assert subprocess.run(args, timeout=5).returncode == 13
    assert subprocess.run(args, timeout=5).returncode == 0


@pytest.mark.parametrize("issue,expected", [("missing", "PRECISION_REVIEW"), ("rounded", "ROUNDING_REVIEW"),
                                           ("conflict", "CONFLICT"), ("late", "LATE"), ("purpose", "DENIED")])
def test_csi_precision_stops_before_issuing_or_checking(issue, expected, case):
    if issue == "rounded":
        case.close = 101.003
    first = stage(case, symbol=CSI_KEY)
    case.time = LATER if issue == "late" else EARLY
    official(case, store=issue != "missing", close="102" if issue == "conflict" else "101.00",
             pct="2" if issue == "conflict" else "1.00", purpose="RATING" if issue == "purpose" else "PREDICTION")
    case.time = LATER
    report = case.source.precision(receipts.receipt(first["locator"]), CUTOFF, purpose="PREDICTION")
    assert report["status"] == expected
    assert reason(consume(case, scope(), CSI_KEY)) == expected and len(case.calls) == 1
    with case.conn.begin():
        assert case.source.receipts(scope()) == {}


def test_csi_replay_binds_original_code_business_key_precision_and_authorization(case):
    reference = official(case)
    initial = stage(case, symbol=CSI_KEY)
    row = consume(case, scope(), CSI_KEY)
    assert row["field"] == "CLOSE:" + CSI_KEY
    assert json.loads(row["public_sources"][0]["body"])["ts_code"] == CSI_CODE
    assert row["observations"]["quote"]["source_ref"] == "reference-quote:" + CSI_KEY + ":" + initial["raw_sha256"]
    assert row["observations"]["independent_sources"] == 1
    ref = row["evidence_index_ref"]
    with case.conn.begin():
        data = repo.read_node(case.conn, ref["fact_version_id"], "FACT")["data"]
        assert data["value"]["ts_code"] == CSI_CODE and data["entity"] == "index:" + CSI_KEY
        fresh = case.open_sources()
        assert fresh.store.verify(scope(), ref["receipt_id"]) == ref
        case.csindex["source_id"] = "reissued"
        with pytest.raises(Unavailable, match="DENIED"):
            fresh.store.verify(scope(), ref["receipt_id"])
        case.csindex["source_id"] = "official"
        (case.raw / (reference["sha256"] + ".json")).write_bytes(b"{}")
        with pytest.raises(ValueError):
            fresh.store.verify(scope(), ref["receipt_id"])


def test_unversioned_early_official_quote_never_suppresses_newer_correction(case):
    official(case)
    precision.originals.fetch_original(precision.PAGES[CSI_KEY], "json", precision.LIMIT, lambda: b'{"new":true}',
                                       version="changed", params=dict(indexCode="000171", startDate="20261215",
                                                                     endDate="20261216"))
    stage(case, symbol=CSI_KEY)
    assert reason(consume(case, scope(), CSI_KEY)) == "VERSION_CHANGED"
    assert len(case.calls) == 1


@pytest.mark.parametrize("symbol", [SYMBOL, "000905.SH"])
def test_t11_008888_to_002112_version_account_and_changed_grant(case, symbol):
    stage(case, "008888", symbol)
    a = consume(case, scope("008888"), symbol)["evidence_index_ref"]
    b = consume(case, scope("002112"), symbol)["evidence_index_ref"]
    assert a["fact_version_id"] == b["fact_version_id"] and a["receipt_id"] != b["receipt_id"]
    with case.conn.begin():
        foreign = Scope(digest("another"), "002112", "batch", CUTOFF)
        with pytest.raises(ValueError, match="RECEIPT_SCOPE"):
            case.source.store.verify(foreign, b["receipt_id"])
        case.grant["source_id"] = "reissued"
        with pytest.raises(Unavailable, match="DENIED"):
            case.source.store.verify(scope(), b["receipt_id"])
    assert reason(consume(case, scope(batch="another"), symbol)) == "DENIED" and len(case.calls) == 3


@pytest.mark.parametrize("period", ["2026-11-27", "2026-11-30"])
def test_history_collect_now_never_supplies_past_cutoff(case, period):
    args = ("002112", CSI_KEY, period)
    case.time = LATER
    with pytest.raises(Unavailable, match="EMPTY"):
        case.source.rating_level(*args, cutoff=CUTOFF)
    assert not case.calls
    with pytest.raises(Unavailable, match="LATE"):
        case.source.rating_level(*args, cutoff=CUTOFF, acquire=True)
    with pytest.raises(Unavailable, match="LATE"):
        case.source.rating_level(*args, cutoff=CUTOFF)
    item = case.source.rating_level(*args, cutoff=LATER + timedelta(hours=1))
    assert item["params"]["ts_code"] == CSI_CODE and item["received_at"] == LATER.isoformat()
    assert len(case.calls) == 1


@pytest.mark.parametrize("symbol", [SYMBOL, "000905.SH"])
@pytest.mark.parametrize("issue", ["ok", "cutoff", "revoked", "changed", "late_disclosure"])
def test_t11_december_15_clues_only_promote_when_fully_proven(case, monkeypatch, symbol, issue):
    day = "2026-12-15"
    cutoff = "2026-12-16T00:30:00+08:00"
    first, second = (Scope(digest("owner"), code, "sample15", cutoff) for code in ("008888", "002112"))
    case.time = EARLY - timedelta(days=1)
    if issue == "cutoff":
        case.time = datetime.fromisoformat(cutoff)
        case.provider.query(**receipts.request(symbol, day))
    else:
        case.source.observe("008888", symbol, day)
    case.time = LATER - timedelta(days=1)
    left = consume(case, first, symbol, day)
    if issue == "revoked":
        case.grant["enabled"] = False
    elif issue == "changed":
        case.close += 1
    elif issue == "late_disclosure":
        from app.services import fund_ready_sources

        reference = fund_ready_sources.reference
        monkeypatch.setattr(fund_ready_sources, "reference",
                            lambda *args: dict(reference(*args), disclosed=case.time.isoformat()))
    right = consume(case, second, symbol, day)
    if issue == "ok":
        a, b = left["evidence_index_ref"], right["evidence_index_ref"]
        assert a["receipt_id"] != b["receipt_id"] and a["fact_version_id"] == b["fact_version_id"]
    else:
        assert reason(right) == {"revoked": "NO_PERMISSION", "cutoff": "LATE", "changed": "VERSION_CHANGED",
                                 "late_disclosure": "LATE"}[issue]
        with case.conn.begin():
            assert case.source.receipts(second) == {}
    if issue == "cutoff":
        assert reason(left) == "LATE" and len(case.calls) == 1


def _isolated_index_provider(case, monkeypatch, transport):
    """按历史指数规则验证真实解析和重试，强制走内存传输。"""
    client = httpx.Client
    monkeypatch.setattr(quotes.httpx, "Client", lambda **kw: client(transport=transport, **kw))
    monkeypatch.setattr(quotes.tushare_access, "require_free", lambda *_: None)
    monkeypatch.setattr(quotes.tushare_access, "reserve_free", lambda *_: None)
    real = quotes.Provider.__new__(quotes.Provider)
    real.source, real.limit, real.count, real.before_send = case.grant, 2, 0, None
    cfg = SimpleNamespace(tushare_api_url=receipts.URL,
                          tushare_token=SimpleNamespace(get_secret_value=lambda: "isolated"))
    monkeypatch.setattr(quotes, "get_settings", lambda: cfg)
    monkeypatch.setattr(quotes, "now", lambda: case.time)
    return real


def test_real_provider_rechecks_minutes_old_quote_with_mock_transport(case, monkeypatch):
    case.time = datetime.fromisoformat(CUTOFF) - timedelta(minutes=1)
    first = stage(case)
    payload = json.loads(receipts.original(receipts.receipt(first["locator"])))
    payload["request_id"] = "isolated-recheck"
    transport = httpx.MockTransport(lambda r: httpx.Response(200, request=r, json=payload))
    real = _isolated_index_provider(case, monkeypatch, transport)
    case.source.provider = real
    assert consume(case, scope())["status"] == "REUSED_VERIFIED" and real.count == 1
    assert consume(case, scope("008888"))["status"] == "REUSED_VERIFIED" and real.count == 1


def test_real_provider_disabled_index_recheck_keeps_unverified_gap(case, monkeypatch):
    stage(case)
    real = quotes.Provider.__new__(quotes.Provider)
    real.source, real.limit, real.count, real.before_send = case.grant, 2, 0, None
    monkeypatch.setattr(quotes, "now", lambda: case.time)
    monkeypatch.setattr(quotes.httpx, "Client", lambda **kw: pytest.fail("不应发包"))
    case.source.provider = real
    result = consume(case, scope("008888"))
    assert result["status"] == "ACCESS_REQUIRED" and reason(result) == "PAID_API_DISABLED"
    assert not real.count and "evidence_index_ref" not in result


def test_recheck_lost_rights_during_provider_call_never_pins_or_uses(case):
    query = case.provider.query

    def revoked(**kw):
        result = query(**kw)
        case.grant["enabled"] = False
        return result

    case.provider.query = revoked
    with pytest.raises(Unavailable, match="NO_PERMISSION"):
        case.source.observe("002112", SYMBOL, DAY)
    assert not (case.directory / "first").exists()
    case.time = LATER
    assert reason(consume(case, scope())) == "NO_PERMISSION"


@pytest.mark.parametrize("initial", ["empty", "429", "legacy_empty"])
def test_real_provider_empty_or_rate_limit_shared_and_recovered_once(run, case, monkeypatch, initial):
    query = receipts.request(SYMBOL, DAY)
    payload = dict(code=0, data=dict(fields=query["fields"], items=[], has_more=False))
    latest = quotes.ROOT / "quote-receipts" / (digest(query) + ".json")
    if initial == "legacy_empty":
        checksum, name = blob(canonical(payload).encode(), "json")
        item = dict(query, file=name, sha256=checksum, received_at=EARLY.isoformat(),
                    expires_at=(EARLY + timedelta(days=7)).isoformat())
        save(quotes.ROOT / "quote-receipt-versions" / (digest(item) + ".json"), item)
        save(latest, item)

    def response(request):
        if initial == "429" and real.count == 1:
            return httpx.Response(429, request=request, headers={"Retry-After": "3600"})
        if real.count == 2:
            payload["data"]["items"] = [[SYMBOL, "20261216", 101, 100, 1, 400]]
        return httpx.Response(200, request=request, json=payload)

    real = case.provider = _isolated_index_provider(case, monkeypatch, httpx.MockTransport(response))
    first = run(symbol=SYMBOL)
    assert first["status"] == "PENDING" and first["retry_at"] == (EARLY + timedelta(hours=1)).isoformat()
    assert first["items"][0]["checks"] == dict.fromkeys(case.held, "RATE_LIMITED" if initial == "429" else "EMPTY")
    assert latest.exists() == (initial == "legacy_empty") and not (case.directory / "first").exists()
    assert run(symbol=SYMBOL) == first and real.count == 1
    case.time += timedelta(hours=1)
    second = run(symbol=SYMBOL)
    assert second["status"] == "OBSERVED" and run(symbol=SYMBOL) == second and real.count == 2
    assert latest.exists() and len(list((case.directory / "first").glob("*.json"))) == 1
