"""隔离验证 008888 单日首收、独立查变、回执复用和拒绝条件。"""

import json
from contextlib import nullcontext
from datetime import datetime, timedelta
from hashlib import sha256
from types import SimpleNamespace

import httpx
import pytest
from app.commands import fund_ready_sources as command
from app.models.fund_evidence_v1 import TABLES
from app.services import fund_008888_quotes as chip
from app.services import fund_daily_evidence as evidence
from app.services import fund_exposure_common as common
from app.services import fund_ready_runtime as runtime
from app.services import fund_ready_sources as ready
from app.services import fund_ready_sources_receipts as receipts
from app.services.direction_1d_protocol import canonical, digest
from app.services.fund_daily_quality import check_ledger
from app.services.fund_evidence_index import Scope
from app.services.fund_exposure_quotes import Provider as ExchangeProvider
from app.services.fund_ready_research import research_plan
from sqlalchemy import create_engine

DAY = "2026-12-17"
AT = datetime.fromisoformat(DAY + "T18:00:00+08:00")
CUTOFF = datetime.fromisoformat("2026-12-18T00:30:00+08:00")
SCOPE = Scope(digest("owner"), "008888", "test-current", CUTOFF.isoformat())


def task(symbol):
    return dict(fund_code="008888", field="CLOSE:" + symbol, required_date=DAY, information_cutoff=SCOPE.cutoff)


@pytest.fixture
def case(tmp_path, monkeypatch):
    db = create_engine("sqlite://")
    root = tmp_path / ".local-runs" / "shared"
    storage = tmp_path / ".local-runs" / "proofs"
    monkeypatch.setattr(evidence, "PYTHON_ROOT", tmp_path)
    monkeypatch.setattr(chip.quotes, "ROOT", root)
    monkeypatch.setattr(common, "ROOT", root)
    monkeypatch.setattr(chip, "DEFAULT_DIRECTORY", storage)
    monkeypatch.setattr(chip, "storage_check", lambda since: None)
    common.save(root / "plan.json", {"maximum_provider_requests_per_command": 15})
    monkeypatch.setattr(chip, "get_settings", lambda: SimpleNamespace(
        tushare_api_url=chip.URL, tushare_token=SimpleNamespace(get_secret_value=lambda: "test-only")))
    row = dict(source_code=chip.TS, license_scope=chip.LICENSE, source_id="fixture", authorized_api_names=[
        "daily", "fund_daily"], authorization_verified_at=AT - timedelta(days=1), retention_days=7,
        enabled=True, rate_limit_per_minute=120)
    state = SimpleNamespace(time=AT, row=row, calls=[], slots=[], close=101, positive=True, owner="owner",
                            reports={"008888": dict(version=digest("fund"),
                                                    received_at=(AT - timedelta(days=8)).isoformat()),
                                     "159995": dict(version=digest("etf"),
                                                    received_at=(AT - timedelta(days=9)).isoformat())},
                            bad=None, root=root, storage=storage)
    monkeypatch.setattr(chip, "registry", lambda conn: row)
    monkeypatch.setattr(chip, "_session", lambda: nullcontext(SimpleNamespace(connection=lambda: None)))
    monkeypatch.setattr(chip, "owner_id", lambda: state.owner)
    monkeypatch.setattr(chip, "_holdings", lambda owner, code: {"008888": True} if state.positive else {})
    monkeypatch.setattr(chip, "_disclosed", lambda at: (
        dict(as_of="2026-09-30", target="159995", basis="DISCLOSED_ONLY", reports=state.reports,
             top10=[dict(code=s) for s in chip.SYMBOLS[1:]]), None))
    monkeypatch.setattr(chip, "now", lambda: state.time)
    monkeypatch.setattr(chip, "wait_for_tushare_slot", lambda rate: state.slots.append(rate))

    class Provider:
        source, limit, count = row, 15, 0

        def query(self, api, params, fields, recheck_since=None):
            assert self.count < self.limit and fields == chip.FIELDS
            assert params.keys() == {"ts_code", "trade_date"} and params["trade_date"] == "20261217"
            symbol = params["ts_code"]
            if api == "index_daily":
                assert symbol in command.SYMBOLS["008888"] and api in row["authorized_api_names"]
            else:
                assert symbol in chip.SYMBOLS and api == ("fund_daily" if symbol == chip.TARGET else "daily")
            state.calls.append((api, symbol, recheck_since))
            self.count += 1
            if state.bad == "timeout":
                raise TimeoutError
            if state.bad == "empty_" + symbol:
                return dict(code=0, data=dict(fields=fields, items=[], has_more=False)), None
            last = state.close
            data = dict(fields=fields, items=[[symbol, "20261217", last, 100, last - 100, 1000]], has_more=False)
            if state.bad == "wrong_day":
                data["items"][0][1] = "20261216"
            if state.bad == "change":
                data["items"][0][4] = 7
            if state.bad == "truncated":
                data["has_more"] = True
            if state.bad == "duplicate":
                data["items"] *= 2
            value = dict(request_id=str(len(state.calls)), code=0, data=data)
            checksum, path = common.blob(canonical(value).encode(), "json")
            query = dict(api=api, params=params, fields=fields)
            got = CUTOFF if state.bad == "late" else state.time
            item = dict(**query, sha256=checksum, file=path, received_at=got.isoformat(),
                        expires_at=(got + timedelta(days=7)).isoformat())
            common.save(root / "quote-receipt-versions" / (digest(item) + ".json"), item)
            common.save(chip._latest(query), item, replace=True)
            if state.bad == "revoked":
                row["enabled"] = False
            return value, item

    monkeypatch.setattr(chip.quotes, "Provider", Provider)
    with db.connect() as conn:
        state.conn = conn
        with conn.begin():
            for table in TABLES:
                table.create(conn)
        state.service = ready.ReadySources(conn, directory=storage, budget=lambda: None, clock=lambda: state.time)
        state.client = runtime.TransactionalSources(conn, state.service.source_factory(SCOPE), SCOPE, lambda: None)
        yield state
    db.dispose()


@pytest.mark.parametrize("mode", ["consistent", "revoked", "changed", "expired", "other_batch"])
def test_live_auto_enrollment_preserves_cutoff_and_verifies_index(case, tmp_path, monkeypatch, mode, request):
    from app.services import fund_008888_auto_index as signing
    from app.services import fund_008888_auto_quotes as prices
    from app.services.fund_daily_supplements import task_key

    if mode == "consistent":
        assert command.main(request.getfixturevalue("trial_close")) == 0
        monkeypatch.setattr(ready, "reference", lambda code, symbol: dict(
            domain=ready.DOMAIN, subject="fund:" + code, related="index:" + symbol, kind="INDEX",
            valid_from=DAY, disclosed=(AT - timedelta(days=1)).isoformat(), version=digest([code, symbol])))
        symbols = [*command.SYMBOLS["008888"], *chip.SYMBOLS]
    else:
        chip.acquire()
        symbols = [chip.TARGET]
    captured = len(case.calls)
    case.time = CUTOFF + timedelta(minutes=2)
    tasks = [task(s) for s in symbols]
    scope = SCOPE
    state = dict(window={}, research_runtime=dict(version=signing.BINDING, schema=signing.REV,
                                                binding=digest([scope.keys(), {}])))
    monkeypatch.setattr(signing, "scope_of", lambda state: scope)
    monkeypatch.setattr(signing, "now", lambda: case.time)
    monkeypatch.setattr(signing, "PROJECT", tmp_path)
    monkeypatch.setattr(signing, "ReadySources", lambda *a, **kwargs: case.service)
    session = SimpleNamespace(connection=lambda: case.conn)
    monkeypatch.setattr(chip, "_session", lambda: nullcontext(session))
    service = SimpleNamespace(open=lambda scope: None, _sources=lambda scope: case.client, close=lambda: None)
    monkeypatch.setattr(signing, "ReadyPreparation", lambda directory: service)
    directory = tmp_path / ".local-runs/daily-prediction-20261218-fund-008888"

    def local(directory, state, tasks, *, guard):
        result = {}
        for t in tasks:
            symbol = t["field"].split(":")[1]
            if symbol in chip.SYMBOLS:
                record = prices._security(case.conn, case.service.proofs, symbol, DAY, CUTOFF,
                                          case.time, scope.owner_hash, chip._roster(CUTOFF))
            else:
                record = prices._index(case.conn, case.service.proofs, symbol, DAY, CUTOFF, case.time)
            result[task_key(t)] = prices._close(record, symbol, DAY)
        return result

    monkeypatch.setattr(prices, "collect", local)
    local_only = local(directory, state, tasks, guard=lambda: None)
    signed = signing.enroll(directory, state, tasks, local_only, lambda: None)
    rows = [dict(r, fund_code=code, field=field, required_date=day, attempted_at=case.time.isoformat())
            for (code, field, day), r in signed.items()]
    assert len(rows) == len(tasks) and all(r.get("evidence_index_ref") for r in rows)
    assert len(case.calls) == captured + len(tasks)
    for key, row in signed.items():
        assert row["evidence_sha256"] == local_only[key]["evidence_sha256"]
    with case.conn.begin():
        signing.verify(state, rows)
        market = {"base_nav_date": DAY}
        common.save(directory / "supplement-catalog.json", dict(window=market, job_id=scope.batch_id, tasks=tasks))
        common.save(directory / "supplement-funds/008888.json", dict(window=market, items=rows,
                    job_id=scope.batch_id, day="2026-12-18", fund_code=chip.CODE))
        plan = research_plan(directory, scope, market, case.service.store)
        payload, facts = plan.build()
        assert len(facts) == len(tasks) and "exchange_quotes" in canonical(payload)
        if mode == "consistent":
            assert len(facts) == 14 and "index_points" in canonical(payload)
            return
        if mode == "revoked":
            case.row["enabled"] = False
        if mode == "expired":
            case.time += timedelta(days=8)
        if mode == "changed":
            rows[0]["evidence_sha256"] = "0" * 64
        if mode == "other_batch":
            scope = Scope(scope.owner_hash, scope.fund_code, "other", scope.cutoff)
        with pytest.raises((ValueError, LookupError)):
            signing.verify(state, rows)
        assert len(case.calls) == captured + len(tasks)


@pytest.mark.parametrize(("reason", "status"), [("DENIED", "ACCESS_REQUIRED"), ("NETWORK_ERROR", "REVIEW_REQUIRED"),
                                              ("CONFLICT", "MISMATCH"), ("VERSION_CHANGED", "MISMATCH")])
def test_auto_index_failure_keeps_gap_and_never_promotes_late_prices(reason, status):
    from app.services.fund_008888_auto_index import _compare

    old = dict(observations={}, status="REUSED_VERIFIED", evidence_sha256="first")
    new = dict(status="REVIEW_REQUIRED", observations=dict(reason=reason))
    result = _compare(("008888", "CLOSE:159995.SZ", DAY), old, old, new)
    assert result["status"] == status and result["observations"]["gap_effect"] == "BLOCK"
    assert result["evidence_sha256"] == "first" and "evidence_index_ref" not in result


def test_live_scoped_shared_and_cutoff(case):
    assert chip.run()["missing"] == list(chip.SYMBOLS)
    assert not case.calls and not case.storage.exists()
    first = chip.acquire()
    assert first["observed"] == first["network_requests"] == 11 and first["ready_for_recheck"]
    assert not first["prediction_approved"] and not first["target"]["price_replaces_report"]
    assert first["target"]["status"] == "DISCLOSURE_AND_RIGHTS_REVIEW"
    assert len(case.calls) == len(case.slots) == 11 and set(case.slots) == {45}
    assert chip.run(DAY)["network_requests"] == chip.acquire()["network_requests"] == 0
    assert [s for _, s, _ in case.calls] == list(chip.SYMBOLS)
    assert "test-only" not in canonical(first)


@pytest.mark.parametrize("symbol", [chip.TARGET, chip.SYMBOLS[1]])
def test_real_route_rechecks_one_time_and_freezes_exchange_price(case, symbol, tmp_path, monkeypatch):
    chip.acquire()
    case.time = CUTOFF + timedelta(minutes=2)
    data = task(symbol)
    result = case.client.consume(data, scope=SCOPE)
    assert result["status"] == "REUSED_VERIFIED", result
    proof = result["evidence_index_ref"]
    assert case.client.consume(data, scope=SCOPE)["evidence_index_ref"] == proof
    assert len(case.calls) == 12 and case.calls[-1][2] >= CUTOFF
    assert result["public_sources"][0]["received_at"] == chip.stamp(AT)
    directory = tmp_path / "batch"
    market = dict(base_nav_date="2026-12-17", target_nav_date="2026-12-18")
    common.save(directory / "supplement-catalog.json", dict(window=market, job_id=SCOPE.batch_id, tasks=[data]))
    common.save(directory / "supplement-funds/008888.json",
                dict(window=market, job_id=SCOPE.batch_id, day="2026-12-18", fund_code="008888", items=[result]))
    with case.conn.begin():
        assert case.service.store.verify(SCOPE, proof["receipt_id"]) == proof
        plan = research_plan(directory, SCOPE, market, case.service.store)
        payload, records = plan.build()
        assert records[proof["receipt_id"]]["fact"]["kind"] == "QUOTE"
        assert "exchange_quotes" in canonical(payload)
        assert len(records) == 1
    assert len(case.calls) == 12
    # 结束台账须从首收路径重新读回实际价格。其他三个必查项保留各自的真实缺口状态。
    monkeypatch.setattr(common, "PROJECT", tmp_path)
    terminal = tmp_path / "terminal"
    checked = case.time.isoformat()
    pending = ["advice_ledger", "advice_conditions", "prediction_exposure"]
    tasks = [data] + [dict(fund_code=chip.CODE, field=field) for field in pending]
    rows = [dict(result, attempted_at=checked, next_source="核实下一交易日")]
    for item in tasks[1:]:
        path = tmp_path / (item["field"] + ".json")
        path.write_bytes(canonical(dict(reason="REVIEW_REQUIRED", task=item)).encode())
        rows.append(dict(item, status="REVIEW_REQUIRED", attempted_source="fixture", attempted_at=checked,
                         next_source="待核", summary="本例待核", observations=dict(reason="UNVERIFIED"),
                         evidence_ref=str(path), evidence_sha256=sha256(path.read_bytes()).hexdigest()))
    state = dict(window=market, supplement_run_id=SCOPE.batch_id, checked_at=checked)
    common.save(terminal / "supplement-catalog.json", dict(window=market, job_id=SCOPE.batch_id, tasks=tasks))
    common.save(terminal / "supplement-funds/008888.json", dict(window=market, job_id=SCOPE.batch_id, items=rows))
    audit = check_ledger(terminal, state, chip.CODE, CUTOFF, {}, company_symbols=[symbol])
    assert audit["pending"] == pending and audit["company_price_checks"]["checked"] == 1
    chip.path_for(result["evidence_sha256"]).write_bytes(b"{}")
    with pytest.raises(ValueError, match="DAILY_PROOF_CHANGED"):
        check_ledger(terminal, state, chip.CODE, CUTOFF, {}, company_symbols=[symbol])


@pytest.mark.parametrize("bad", ["wrong_day", "change", "truncated", "duplicate", "late", "timeout", "revoked"])
def test_invalid_or_unlicensed_capture_is_not_bound(case, bad):
    case.bad = bad
    result = chip.acquire()
    assert not result["ready_for_recheck"] and not result["observed"]
    assert not chip.run()["observed"]
    assert not chip.acquire()["network_requests"]
    assert len(case.calls) == 1


@pytest.mark.parametrize("bad", ["no_position", "scope", "no_license", "no_api"])
def test_no_requests_without_positive_position_and_valid_grant(case, bad):
    if bad == "no_position":
        case.positive = False
    elif bad == "scope":
        case.row["license_scope"] = "unverified"
    elif bad == "no_api":
        case.row["authorized_api_names"] = ["index_daily"]
    else:
        case.row["enabled"] = False
    assert not chip.acquire()["network_requests"] and not case.calls


@pytest.mark.parametrize("bad", ["before", "changed", "no_holdings", "expired", "wrong_day", "missing"])
def test_recheck_never_substitutes_new_price_for_first_receipt(case, bad):
    if bad != "missing":
        chip.acquire()
    case.time = CUTOFF + timedelta(minutes=1)
    data = task(chip.TARGET)
    if bad == "before":
        case.time = AT
    elif bad == "changed":
        case.close = 103
    elif bad == "no_holdings":
        case.positive = False
    elif bad == "expired":
        case.row["retention_days"] = 1
    elif bad == "wrong_day":
        data["required_date"] = "2026-12-16"
    response = case.client.consume(data, scope=SCOPE)
    assert "evidence_index_ref" not in response
    assert len(case.calls) == (0 if bad == "missing" else 12 if bad == "changed" else 11)
    if bad == "changed":
        assert response["status"] == "MISMATCH"
        assert chip.run(DAY)["rows"][chip.TARGET]["status"] == "CONFLICT"


def test_scope_is_limited_and_other_funds_still_use_original_routes(case):
    profiles = {"008888": dict(target_funds=["159995"], market_references={chip.TARGET: chip.URL})}
    a = runtime.ReadyPreparation.additional_tasks(SimpleNamespace(scope=SCOPE, adapters=case.service), profiles)
    assert {x["field"] for x in a} == {"CLOSE:" + sym for sym in (*chip.SYMBOLS, "000300.SH", "000905.SH", "980017.SZ")}
    assert all(x["required_date"] == DAY for x in a)
    other = Scope(digest("owner"), "002112", "other", SCOPE.cutoff)
    assert not case.service.source_factory(other).supports(other.fund_code, "CLOSE:" + chip.TARGET)
    assert not case.client.supports(chip.CODE, "CLOSE:600001.SH")
    assert not case.client.supports(chip.CODE, "TARGET:159995")


def test_old_cutoff_keeps_three_indices_even_if_resumed_later(case):
    old = Scope(digest("owner"), chip.CODE, "old", (CUTOFF - timedelta(days=1)).isoformat())
    profiles = {"008888": dict(target_funds=["159995"], market_references={chip.TARGET: chip.URL})}
    tasks = runtime.ReadyPreparation.additional_tasks(SimpleNamespace(scope=old, adapters=case.service), profiles)
    assert {r["field"] for r in tasks} == {"CLOSE:000300.SH", "CLOSE:000905.SH", "CLOSE:980017.SZ"}
    assert not case.service.source_factory(old).supports(chip.CODE, "CLOSE:" + chip.TARGET)
    case.time = AT - timedelta(days=1)
    with pytest.raises(ValueError, match="LATE"):
        chip.acquire()
    assert not case.calls


@pytest.mark.parametrize("bad", ["target", "report", "watch", "cutoff"])
def test_unmatched_disclosure_cannot_dispatch_or_use_old_symbols(case, bad):
    profile = dict(target_funds=["159995"], market_references={chip.TARGET: chip.URL}, market_cutoff=SCOPE.cutoff,
                   market_portfolio=dict(reports={k: dict(id=r["version"], endDate="2026-09-30")
                                                  for k, r in case.reports.items()},
                                         watch=[dict(security=s) for s in chip.SYMBOLS[1:]]))
    assert case.service.chip.task_symbols(SCOPE, profile) == chip.SYMBOLS
    if bad == "target":
        profile["target_funds"] = ["000001"]
    elif bad == "report":
        profile["market_portfolio"]["reports"]["159995"]["id"] = digest("replaced")
    elif bad == "watch":
        profile["market_portfolio"]["watch"][0]["security"] = "600001.SH"
    else:
        profile["market_cutoff"] = AT.isoformat()
    assert not case.service.chip.task_symbols(SCOPE, profile)
    case.time = CUTOFF + timedelta(minutes=1)
    assert "evidence_index_ref" not in case.client.consume(task(chip.TARGET), scope=SCOPE)
    assert not case.calls


@pytest.mark.parametrize("time", [AT.replace(hour=16, minute=59), CUTOFF, CUTOFF + timedelta(days=1, hours=18)])
def test_window_is_not_extended_to_earlier_later_or_weekend(case, time):
    case.time = time
    with pytest.raises(ValueError):
        chip.acquire()
    assert not case.calls


def test_explicit_exchange_cli_reuses_held_positions_and_one_budget(case, monkeypatch, capsys):
    monkeypatch.setattr(command, "now", chip.now)
    monkeypatch.setattr(command, "owner_id", chip.owner_id)
    monkeypatch.setattr(command, "_holdings", chip._holdings)
    monkeypatch.setattr(command, "storage_check", lambda at: None)
    args = ["--exchange", "--fund-code", "008888", "--date", DAY]
    case.positive = False
    assert command.main(args) == 0 and "NO_POSITIVE_POSITION" in capsys.readouterr().out
    case.positive = True
    assert command.prefetch_exchange("002112")["reason"] == "WRONG_SHARE"
    assert command.prefetch_exchange("008888", period="2026-12-16")["status"] == "OUTSIDE_WINDOW"
    for extra in (["--held"], ["--symbol", "980017.SZ"]):
        with pytest.raises(SystemExit):
            command.main(args + extra)
    assert not case.calls
    assert command.main(args) == 0 and '"network_requests": 11' in capsys.readouterr().out
    assert command.main(args) == 0 and '"network_requests": 0' in capsys.readouterr().out
    assert len(case.calls) == 11


def test_exchange_budget_stops_midway_without_looping(case, monkeypatch):
    monkeypatch.setattr(command, "now", chip.now)
    monkeypatch.setattr(command, "owner_id", chip.owner_id)
    monkeypatch.setattr(command, "_holdings", chip._holdings)
    monkeypatch.setattr(command, "storage_check", lambda at: None)
    monkeypatch.setattr(command, "monotonic", lambda: 46 if case.calls else 0)
    result = command.prefetch_exchange("008888")
    assert result == dict(status="PENDING", reason="WINDOW_OR_BUDGET")
    assert len(case.calls) == 1
    assert chip.run()["observed"] == 1
    monkeypatch.setattr(command, "monotonic", lambda: 0)
    assert command.prefetch_exchange("008888")["observed"] == 11
    assert len(case.calls) == 11


@pytest.mark.parametrize("failure,delay", [("empty", 60), ("timeout", 5), ("limited", 30), ("truncated", 5)])
@pytest.mark.parametrize("at_index", [0, 3])
def test_exchange_retry_uses_real_provider_and_only_resumes_due_symbol(case, monkeypatch, failure, delay, at_index):
    requested = []
    target = chip.SYMBOLS[at_index]

    def respond(request):
        body = json.loads(request.content)
        symbol = body["params"]["ts_code"]
        requested.append(symbol)
        fail = symbol == target and requested.count(symbol) == 1
        if fail and failure == "limited":
            return httpx.Response(429, headers={"Retry-After": "1800"})
        if fail and failure == "timeout":
            raise httpx.ReadTimeout("isolated")
        items = [] if fail and failure == "empty" else [[symbol, "20261217", 101, 100, 1, 1000]]
        data = dict(fields=chip.FIELDS, items=items, has_more=fail and failure == "truncated")
        return httpx.Response(200, json=dict(code=0, data=data))

    client = httpx.Client
    monkeypatch.setattr(chip.quotes, "Provider", ExchangeProvider)
    monkeypatch.setattr(chip.quotes, "initialize", lambda: {"maximum_provider_requests_per_command": 15})
    monkeypatch.setattr(chip.quotes, "permission", lambda: case.row)
    monkeypatch.setattr(chip.quotes, "get_settings", chip.get_settings)
    monkeypatch.setattr(chip.quotes, "now", chip.now)
    monkeypatch.setattr(chip.quotes, "time", SimpleNamespace(monotonic=lambda: 1, sleep=lambda _: None))
    monkeypatch.setattr(chip.quotes.httpx, "Client", lambda **kw: client(transport=httpx.MockTransport(respond), **kw))
    first = chip.acquire()
    assert first["observed"] == (len(chip.SYMBOLS) - 1 if failure == "empty" else at_index)
    assert first["rows"][target]["retry_at"] == (AT + timedelta(minutes=delay)).isoformat()
    assert not chip._latest(chip._query(target, DAY)).exists()
    case.time += timedelta(minutes=delay, seconds=-1)
    assert chip.acquire()["network_requests"] == 0
    case.time += timedelta(seconds=1)
    assert chip.acquire()["observed"] == len(chip.SYMBOLS)
    expected = ([*chip.SYMBOLS, target] if failure == "empty"
                else [*chip.SYMBOLS[:at_index + 1], *chip.SYMBOLS[at_index:]])
    assert requested == expected
    assert chip.acquire()["network_requests"] == 0


def test_exchange_retry_limit_does_not_reset_on_restart(case):
    case.bad = "timeout"
    assert chip.acquire()["rows"][chip.TARGET]["attempts"] == 1
    case.time += timedelta(minutes=5)
    failed = chip.acquire()["rows"][chip.TARGET]
    assert failed["attempts"] == 2 and failed["retry_at"] is None
    case.time += timedelta(hours=1)
    case.bad = None
    assert chip.acquire()["network_requests"] == 0 and len(case.calls) == 2


def test_exchange_retry_never_resigns_unbound_receipt(case):
    case.bad = "timeout"
    chip.acquire()
    case.time += timedelta(minutes=5)
    case.bad = None
    chip.quotes.Provider().query(**chip._query(chip.TARGET, DAY))
    result = chip.acquire()
    assert result["rows"][chip.TARGET]["status"] == "UNBOUND_RECEIPT"
    assert result["network_requests"] == 0 and len(case.calls) == 2


@pytest.fixture
def trial_close(case, monkeypatch):
    case.row["authorized_api_names"].append("index_daily")
    monkeypatch.setattr(command, "now", chip.now)
    monkeypatch.setattr(command, "owner_id", chip.owner_id)
    monkeypatch.setattr(command, "_holdings", chip._holdings)
    monkeypatch.setattr(command, "storage_check", lambda at: None)
    monkeypatch.setattr(receipts, "registry", lambda conn: case.row)
    monkeypatch.setattr(ready, "reference", lambda code, symbol: dict(
        valid_from=DAY, disclosed=(AT - timedelta(days=1)).isoformat()))
    conn = SimpleNamespace(execute=lambda sql: pytest.fail() if str(sql) != "SET TRANSACTION READ ONLY" else None)
    monkeypatch.setattr(command, "get_engine", lambda: SimpleNamespace(begin=lambda: nullcontext(conn)))
    monkeypatch.setattr(command, "ReadySources", lambda _, **kw: ready.ReadySources(
        case.conn, directory=case.storage, **kw))
    return ["--trial-close", "--fund-code", "008888", "--date", DAY]


def test_trial_close_collects_exactly_14_and_reuses_all_files(trial_close, case, capsys):
    for requests in (11, 0):
        assert command.main(trial_close) == 0
        result = json.loads(capsys.readouterr().out)
        assert result["observed"] == result["expected"] == 14
        assert result["exchange"]["network_requests"] == requests
        assert result["cutoff"] == CUTOFF.isoformat()
        assert all(r["consumers"] == ["008888"] for r in result["indices"]["items"])
        assert len(case.calls) == 14
        assert {s for _, s, _ in case.calls} == set(chip.SYMBOLS) | set(command.SYMBOLS["008888"])


@pytest.mark.parametrize("symbol", ["980017.SZ", chip.TARGET, chip.SYMBOLS[6]])
def test_one_empty_close_never_blocks_the_other_thirteen(trial_close, case, capsys, symbol):
    case.bad = "empty_" + symbol
    assert command.main(trial_close) == 2
    result = json.loads(capsys.readouterr().out)
    assert result["status"] == "PENDING" and result["missing"] == [symbol] and result["observed"] == 13
    assert result["retry_at"] == (case.time + timedelta(hours=1)).isoformat()
    assert len(case.calls) == 14
    case.bad = None
    case.time += timedelta(minutes=59)
    assert command.main(trial_close) == 2 and len(case.calls) == 14
    capsys.readouterr()
    case.time += timedelta(minutes=1)
    assert command.main(trial_close) == 0
    final = json.loads(capsys.readouterr().out)
    assert final["observed"] == 14 and final["missing"] == [] and final["status"] == "OBSERVED"
    assert len(case.calls) == 15 and case.calls[-1][1] == symbol
    assert command.main(trial_close) == 0 and len(case.calls) == 15


@pytest.mark.parametrize("extra", [["--held"], ["--exchange"], ["--symbol", "000905.SH"],
                                   ["--fund-code", "002112"]])
def test_trial_close_cannot_expand_scope(trial_close, case, extra):
    with pytest.raises(SystemExit):
        command.main(trial_close + extra)
    assert not case.calls


@pytest.mark.parametrize("when", [AT.replace(hour=16, minute=59), CUTOFF, CUTOFF + timedelta(days=1)])
def test_trial_close_clock_guards_both_parts(trial_close, case, when, capsys):
    case.time = when
    assert command.main(trial_close) == 2
    result = json.loads(capsys.readouterr().out)
    assert result["status"] == "OUTSIDE_WINDOW"
    if when < AT:
        assert result["reason"] == "WAIT_FOR_CLOSE" and result["cutoff"] == CUTOFF.isoformat()
        assert result["opens_at"] == AT.replace(hour=17).isoformat()
    else:
        assert result["reason"] == "LATE"
    assert not case.calls


def test_trial_close_rejects_missing_holdings_permissions_or_incomplete_responses(trial_close, case, capsys):
    case.positive = False
    assert command.main(trial_close) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "NO_POSITIVE_POSITION"
    assert not case.calls
    case.positive = True
    case.row["authorized_api_names"].remove("index_daily")
    assert command.main(trial_close) == 2
    assert json.loads(capsys.readouterr().out)["reason"] == "INDEX_RECEIPTS" and not case.calls
    case.row["authorized_api_names"].append("index_daily")
    case.bad = "truncated"
    assert command.main(trial_close) == 2
    assert json.loads(capsys.readouterr().out)["status"] == "PENDING"
    assert all(api == "index_daily" for api, _, _ in case.calls)


@pytest.mark.parametrize("failure", ["account", "time", "budget", "index", "exchange"])
def test_trial_close_never_passes_partial_or_mixed_results(trial_close, case, monkeypatch, failure):
    collect = command.prefetch_held

    def finish_indices(**kwargs):
        result = collect(**kwargs)
        if failure == "account":
            case.owner = "someone-else"
        elif failure == "time":
            case.time = CUTOFF
        elif failure == "index":
            result["items"][1]["symbol"] = "000171.SH"
        elif failure == "exchange":
            case.bad = "wrong_day"
        return result

    monkeypatch.setattr(command, "prefetch_held", finish_indices)
    if failure == "budget":
        monkeypatch.setattr(command, "monotonic", lambda: 45 if len(case.calls) >= 3 else 0)
    result = command.prefetch_trial_close("008888")
    assert result["status"] in ("PENDING", "OUTSIDE_WINDOW")
    assert len(case.calls) == (4 if failure == "exchange" else 3)
