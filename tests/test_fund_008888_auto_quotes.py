"""008888 自动核价只访问隔离的首收原件、最新登记和本轮冻结档案。"""

import json
from contextlib import nullcontext
from datetime import datetime, timedelta
from hashlib import sha256
from types import SimpleNamespace

import pytest
from app.services import fund_008888_auto_quotes as auto
from app.services import fund_008888_auto_receipts as receipts
from app.services import fund_008888_sequences as sequences
from app.services import fund_008888_valuation as valuation
from app.services import fund_daily_evidence as evidence
from app.services.direction_1d_protocol import canonical, digest
from app.services.fund_daily_refresh import validate_reuse

chip, daily = auto.chip, auto.daily
DAY = "2026-12-18"
SEEN = datetime.fromisoformat(DAY + "T17:00:00+08:00")
CUTOFF = datetime.fromisoformat("2026-12-21T00:30:00+08:00")
OWNER = digest("owner")


def _save(path, payload):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(canonical(dict(payload=payload, hash=digest(payload))), encoding="utf-8")


def _task(symbol):
    field = auto.TARGET_FIELD if symbol == "target" else "CLOSE:" + symbol
    return dict(fund_code=chip.CODE, field=field, check_key=field, required_date=DAY,
                information_cutoff=CUTOFF.isoformat(), timing=auto.MARKET_AT_CUTOFF,
                refresh_plan={"action": "DAILY"}, next_source=chip.URL, target_fund="159995")


@pytest.fixture
def batch(tmp_path, monkeypatch):
    root = tmp_path / ".local-runs"
    directory = root / "batch"
    shared = root / "shared"
    monkeypatch.setattr(chip.quotes, "ROOT", shared)
    monkeypatch.setattr(evidence, "PYTHON_ROOT", tmp_path)
    monkeypatch.setattr(chip, "DEFAULT_DIRECTORY", root / "proofs")
    monkeypatch.setattr(chip, "_owner", lambda: OWNER)
    monkeypatch.setattr(chip, "_session", lambda: nullcontext(SimpleNamespace(connection=lambda: None)))
    monkeypatch.setattr(chip, "now", lambda: CUTOFF + timedelta(minutes=4))
    monkeypatch.setattr(chip.quotes, "Provider", lambda *args, **kwargs: pytest.fail("禁止请求供应商"))
    registry = dict(source_code=chip.TS, license_scope=chip.LICENSE, enabled=True, source_id="fixture",
                    authorized_api_names=["index_daily", "daily", "fund_daily"], rate_limit_per_minute=10,
                    retention_days=10, authorization_verified_at=SEEN - timedelta(days=1))
    monkeypatch.setattr(chip, "registry", lambda conn: registry)
    monkeypatch.setattr(auto.indices, "registry", lambda conn: registry)
    reports = {code: dict(published_on="2026-10-26", received_at="2026-10-26T19:00:00+08:00")
               for code in (chip.CODE, "159995")}
    roster = dict(as_of="2026-09-30", symbols=list(chip.SYMBOLS), reports=reports)
    portfolio = dict(roster_version=digest(roster))
    monkeypatch.setattr(chip, "_roster", lambda cutoff: roster)
    monkeypatch.setattr(daily, "_verified", lambda profile, cutoff: portfolio)
    state = dict(owner_user_id="owner", supplement_run_id="quotes-test-01", scope=[chip.CODE],
                 scope_hash=digest([chip.CODE]), scope_selection=dict(fund_code=chip.CODE, policy="SINGLE_HOLDING"),
                 checked_at=chip.now().isoformat(), window=daily.planned_window(CUTOFF))
    _save(directory / "run.json", state)
    symbols = (*daily.INDICES, *chip.SYMBOLS)
    profile = dict(market_references=dict.fromkeys(symbols, chip.URL), market_cutoff=CUTOFF.isoformat(),
                   market_portfolio=portfolio)
    _save(directory / "fund-profiles.json", {chip.CODE: profile})
    proofs = auto.Proofs(chip.DEFAULT_DIRECTORY)

    def write(symbol, *, seen=SEEN, first=True, close=101, raw_day="20261218"):
        index = symbol in daily.INDICES
        query = auto.indices.request(symbol, DAY) if index else chip._query(symbol, DAY)
        data = dict(fields=query["fields"], items=[[symbol, raw_day, close, 100, 1, 200]], has_more=False)
        raw = canonical(dict(code=0, data=data)).encode()
        key = sha256(raw).hexdigest()
        path = auto.path_for(key)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(raw)
        item = dict(**query, sha256=key, file=f"raw/{key}.json", received_at=seen.isoformat(),
                    expires_at=(seen + timedelta(days=10)).isoformat())
        _save(shared / "quote-receipt-versions" / (digest(item) + ".json"), item)
        _save(chip._latest(query), item)
        if first and index:
            grant = auto.indices.permission(None, CUTOFF)
            _save(proofs.path("first", digest(query)), dict(locator=digest(item), grant=grant["version"]))
        elif first:
            grant = chip._grant(None, query["api"], CUTOFF)
            binding = chip._binding(query, grant, OWNER, roster)
            _save(proofs.path(chip.SECTION, digest(binding)), dict(
                binding=binding, receipt=digest(item), started_at=SEEN.isoformat(), checked_at=seen.isoformat()))
        return path

    def collect(*tasks, guard=lambda: None):
        return auto.collect(directory, state, list(tasks), guard=guard)

    return SimpleNamespace(write=write, collect=collect, symbols=symbols, registry=registry, roster=roster,
                           directory=directory, state=state)


def test_all_close_originals_pass_same_wrapped_checks_without_work_order(batch):
    tasks = [_task(s) for s in batch.symbols]
    for symbol in batch.symbols:
        batch.write(symbol)
    rows = batch.collect(*tasks)
    assert rows == batch.collect(*reversed(tasks)) and len(rows) == 14
    for task in tasks:
        result = rows[auto.task_key(task)]
        assert result["status"] == "REUSED_VERIFIED"
        assert result["observations"]["local_check"]["remote_recheck"] is False
        assert "published_at" not in result["public_sources"][0]
        original = canonical(result).encode()
        row = {**task, **result, "evidence_sha256": sha256(original).hexdigest()}
        evidence.validate_supplement_sources(row, chip.CODE, CUTOFF, batch.directory / "proof.json", original)
        validate_reuse(batch.directory, task, row, CUTOFF)
    assert not (batch.directory / "worker-evidence").exists()


@pytest.mark.parametrize("symbol", [auto.INDEX, chip.TARGET, chip.SYMBOLS[1]])
@pytest.mark.parametrize("problem", ["no_first", "late", "tamper", "revoked", "wrong_day", "conflict"])
def test_reject_unbound_expired_or_conflicting_originals(batch, symbol, problem):
    path = batch.write(symbol, first=problem != "no_first", seen=CUTOFF if problem == "late" else SEEN,
                       raw_day="20261217" if problem == "wrong_day" else "20261218")
    if problem == "tamper":
        path.write_bytes(b"{}")
    elif problem == "revoked":
        batch.registry["enabled"] = False
    elif problem == "conflict":
        batch.write(symbol, seen=SEEN + timedelta(seconds=2), first=False, close=102)
    task = _task(symbol)
    row = batch.collect(task)[auto.task_key(task)]
    assert row["status"] == "REVIEW_REQUIRED" and row["observations"]["reason"]


def test_stale_roster_does_not_hide_valid_independent_index(batch):
    tasks = [_task(chip.TARGET), _task(auto.INDEX)]
    batch.write(auto.INDEX)
    batch.write(chip.TARGET)
    batch.roster["as_of"] = "2026-06-30"
    assert [r["status"] for r in batch.collect(*tasks).values()] == ["REVIEW_REQUIRED", "REUSED_VERIFIED"]


def test_wrong_job_or_changed_checklist_does_not_reuse_daily_prices(batch):
    batch.write(auto.INDEX)
    item = _task(auto.INDEX)
    for changed in [dict(required_date="2026-12-21"), dict(information_cutoff=SEEN.isoformat()),
                    dict(refresh_plan=dict(action="DAILY", candidate={"source_hashes": ["test"]}))]:
        task = dict(item, **changed)
        assert batch.collect(task)[auto.task_key(task)]["status"] == "REVIEW_REQUIRED"
    batch.state["supplement_run_id"] = "wrong"
    assert batch.collect(item)[auto.task_key(item)]["status"] == "REVIEW_REQUIRED"
    assert batch.collect(dict(item, fund_code="002112"), _task("unknown")) == {}


def test_stop_is_never_converted_to_pending(batch):
    calls = []

    def guard():
        calls.append(1)
        if len(calls) == 3:
            raise ValueError("STOP")

    with pytest.raises(ValueError, match="STOP"):
        batch.collect(_task(auto.INDEX), guard=guard)


def test_target_observation_never_certifies_rolling_receipts_as_daily(batch, monkeypatch):
    task = _task("target")
    batch.write(auto.INDEX)
    etf = batch.write(chip.TARGET)
    day = "2026-12-17"
    ctx = dict(owner_hash=OWNER, days=[day, DAY], purpose="ROLLING_RESEARCH_ONLY")
    monkeypatch.setattr(auto.series, "context", lambda at: ctx)
    daily_row = dict(zip(chip.FIELDS, json.loads(etf.read_bytes())["data"]["items"][0], strict=True))
    values = dict(fund_basic=dict(ts_code=chip.TARGET, status="L", market="E", benchmark=auto.BENCHMARK + "×100%",
                                  delist_date=None, list_date="20200210"),
                  fund_daily={day: dict(close=100), DAY: daily_row},
                  fund_nav={day: dict(unit_nav=100, adj_nav=100),
                            DAY: dict(unit_nav=100, adj_nav=100, ann_date="20261218")},
                  fund_share={day: 150, DAY: 120})
    monkeypatch.setattr(auto, "_series", lambda ctx, api, cutoff: (values[api], {"kind": api}))
    row = batch.collect(task)[auto.task_key(task)]
    assert row["status"] == "REVIEW_REQUIRED" and len(row["public_sources"]) == 6
    data = row["observations"]
    assert data["premium_pct"] == "1.000000" and data["return_difference_pp"] == "-1.000000"
    assert data["delta_10k"] == "-30" and not data["actual_cash_flow"] and not data["industry_flow"]
    values["fund_daily"][DAY] = dict(daily_row, amount=555)
    pending = batch.collect(task)[auto.task_key(task)]
    assert "premium_pct" not in pending["observations"] and len(pending["public_sources"]) == 2
    assert {q["symbol"] for q in pending["observations"]["prices_only"]} == {chip.TARGET, auto.INDEX}


@pytest.fixture
def standalone(batch, monkeypatch):
    """重现独立请求只收到前一日份额，同时区间查询已齐的情况。"""
    days = ["2026-12-17", DAY]
    batch.registry["authorized_api_names"].extend(["fund_nav", "fund_share", "fund_basic"])
    monkeypatch.setattr(auto.series, "registry", chip.registry)
    grant = auto.series.grant_at(CUTOFF)
    ctx = dict(owner_hash=OWNER, days=days, purpose="ROLLING_RESEARCH_ONLY", grant=grant)
    monkeypatch.setattr(auto.series, "context", lambda at: ctx)
    monkeypatch.setattr(auto.market, "identity", lambda *a: dict(index=auto.INDEX, current_match=True, dated=[]))
    batch.write(auto.INDEX)
    etf = batch.write(chip.TARGET)
    daily_row = dict(zip(chip.FIELDS, json.loads(etf.read_bytes())["data"]["items"][0], strict=True))
    values = dict(fund_basic=dict(ts_code=chip.TARGET, status="L", market="E", benchmark=auto.BENCHMARK + "×100%",
                                  delist_date=None, list_date="20200210"),
                  fund_daily={days[0]: dict(close=100), DAY: daily_row},
                  fund_nav={days[0]: dict(unit_nav=100, adj_nav=100),
                            DAY: dict(unit_nav=100, adj_nav=100, ann_date="20261218")},
                  fund_share={days[0]: 150, DAY: 120})
    monkeypatch.setattr(auto, "_series", lambda ctx, api, cutoff: (values[api], {"kind": api}))

    def write(field, rows, *, seen=SEEN, truncated=False):
        req = auto.market._request(field, days[-1:] if field == "unit_nav" else days)
        raw = canonical(dict(code=0, data=dict(fields=req["fields"], items=rows, has_more=truncated))).encode()
        key = sha256(raw).hexdigest()
        path = auto.path_for(key)
        path.write_bytes(raw)
        item = dict(**req, sha256=key, file=f"raw/{key}.json", received_at=seen.isoformat(),
                    expires_at=(seen + timedelta(days=10)).isoformat())
        _save(chip.quotes.ROOT / "quote-receipt-versions" / (digest(item) + ".json"), item)
        _save(chip._latest(req), item)
        return path

    write("unit_nav", [[chip.TARGET, "20261218", "20261218", 100]])
    write("fd_share", [[chip.TARGET, "20261217", 150]])
    task = _task("target")
    return SimpleNamespace(write=write, collect=lambda: batch.collect(task)[auto.task_key(task)],
                           grant=grant, ctx=ctx, values=values)


def test_standalone_partials_do_not_borrow_missing_days_or_dates(standalone):
    row = standalone.collect()
    assert row["status"] == "REVIEW_REQUIRED" and len(row["public_sources"]) == 8
    proof = row["observations"]["independent"]
    assert proof["checked"]["fd_share"] == {"2026-12-17": "150"}
    assert proof["gaps"]["fd_share"]["dates"] == [DAY] and "delta_10k" not in proof
    assert proof["gaps"]["adj_nav"]["reason"] == "MISSING" and proof["premium_pct"] == "1.000000"
    assert "difference_vs_reported_index_pp" not in proof
    assert all("published_at" not in item for item in row["public_sources"])


def test_independent_facts_survive_missing_window_but_conflict_blocks_derivatives(standalone, monkeypatch):
    standalone.write("unit_nav", [[chip.TARGET, "20261218", "20261218", 99]])
    conflict = standalone.collect()["observations"]
    assert conflict["reason"] == "CONFLICT" and "premium_pct" not in conflict
    standalone.write("unit_nav", [[chip.TARGET, "20261218", "20261218", 100]])
    monkeypatch.setattr(auto, "_series", lambda *a: (_ for _ in ()).throw(auto.Unavailable("EMPTY")))
    retained = standalone.collect()["observations"]
    assert retained["independent"]["premium_pct"] == "1.000000" and retained["missing_series"] == "fund_basic"
    assert "return_difference_pp" not in retained


def test_full_pair_comparison_remains_separate_from_formal_acceptance(standalone):
    standalone.write("fd_share", [[chip.TARGET, "20261217", 150], [chip.TARGET, "20261218", 120]])
    standalone.write("adj_nav", [[chip.TARGET, d, d, 100] for d in ("20261217", "20261218")])
    row = standalone.collect()
    proof = row["observations"]["independent"]
    assert proof["delta_10k"] == "-30" and proof["difference_vs_reported_index_pp"] == "-1.000000"
    assert not proof["gaps"] and row["status"] == "REVIEW_REQUIRED" and "evidence_index_ref" not in row


@pytest.mark.parametrize("issue", ["wrong_symbol", "bad_date", "late", "truncated", "tampering", "denied",
                                   "duplicate", "future_announcement", "negative", "before_close"])
def test_standalone_bad_original_does_not_contaminate_other_fields(standalone, batch, issue):
    data = [chip.TARGET, "20261218", "20261218", 100]
    if issue == "wrong_symbol":
        data[0] = "159801.SZ"
    elif issue == "bad_date":
        data[2] = "20261217"
    elif issue == "negative":
        data[-1] = -1
    elif issue == "future_announcement":
        data[1] = "20261219"
    elif issue == "denied":
        standalone.grant["apis"].remove("fund_share")
    seen = {"late": CUTOFF, "before_close": SEEN - timedelta(hours=3)}.get(issue, SEEN)
    path = standalone.write("unit_nav", [data] * (2 if issue == "duplicate" else 1), seen=seen,
                            truncated=issue == "truncated")
    if issue == "tampering":
        path.write_bytes(b"{}")
    proof = standalone.collect()["observations"]["independent"]
    if issue == "denied":
        assert proof["gaps"]["fd_share"]["reason"] == "DENIED" and "fd_share" not in proof["checked"]
        assert proof["premium_pct"] == "1.000000"
    else:
        assert "unit_nav" in proof["gaps"] and "premium_pct" not in proof
        assert proof["checked"] == {"fd_share": {"2026-12-17": "150"}}


@pytest.fixture
def local(batch, monkeypatch, tmp_path):
    from app.services import fund_008888_auto_index

    # 隔离模拟新入口，不在 21 日的实际批次中开票、补签或派发。
    for module in (valuation, sequences, receipts):
        monkeypatch.setattr(module, "PROJECT", tmp_path)
    monkeypatch.setattr(receipts, "FIRST", str(CUTOFF.date()))
    monkeypatch.setattr(sequences, "DEFAULT_DIRECTORY", chip.DEFAULT_DIRECTORY)
    monkeypatch.setattr(sequences, "now", chip.now)
    stocks = [dict(code=s, direct_pct="0.1", etf_pct="5", via_etf_pct="4.5", combined_pct="4.6")
              for s in chip.SYMBOLS[1:]]
    frozen = dict(basis="DISCLOSED_ONLY", target="159995", full_portfolio=False, target_fund_pct="90",
                  covered_pct="46", as_of=batch.roster["as_of"], reports=batch.roster["reports"], top10=stocks)
    monkeypatch.setattr(sequences, "_holdings", lambda *args: frozen)
    tasks = [_task(symbol) for symbol in batch.symbols]
    for symbol in batch.symbols:
        batch.write(symbol)
    state, directory = batch.state, batch.directory
    contract = receipts._binding(state, tasks)
    rows = list(receipts._rows(directory, "quotes", contract, tasks, batch.collect(*tasks), CUTOFF,
                              chip.now(), write=False).values())
    # 本组单测只测行情读取和交接边界。数据库查变和复验由独立的 14 份联测覆盖。
    refs = {r["field"]: {"receipt_id": digest([contract, r["field"], r["evidence_sha256"]])} for r in rows}
    for row in rows:
        row["evidence_index_ref"] = refs[row["field"]]

    def check_index(current, indexed, *, directory):
        assert directory.is_dir()
        assert current["scope"] == [chip.CODE]
        assert {r["field"]: r["evidence_index_ref"] for r in indexed} == refs

    monkeypatch.setattr(fund_008888_auto_index, "verify", check_index)
    hashes = {row["field"]: digest(row) for row in rows}
    group = dict(at=chip.now().isoformat(), hashes=hashes, verified=sorted(hashes))
    state[receipts.MARKER] = dict(version=receipts.VERSION, groups=dict(quotes=group), binding=contract)
    binding = receipts.identity(state)
    gate = directory.parent / "daily-recovery/funds/008888"
    ticket = dict(thread_id="fixture", armed_at=CUTOFF.isoformat(), fund_code=chip.CODE, day=binding["day"],
                  identity=binding, enabled=True, run_dir=str(directory))
    _save(gate / "armed.json", ticket)
    _save(gate / "active-session.json", ticket)
    _save(directory / "run.json", state)
    _save(directory / "supplement-catalog.json", dict(binding, tasks=tasks))
    _save(directory / "supplement-funds/008888.json", dict(binding, fund_code=chip.CODE, items=rows))
    _save(directory / "source-rechecks.json", dict(binding, items=rows, base_nav_date=state["window"]["base_nav_date"]))
    return batch


def test_relabelled_local_quotes_without_formal_receipts_are_rejected(local):
    state = auto.read(local.directory / "run.json")
    rows = auto.read(local.directory / "supplement-funds/008888.json")["items"]
    rows[0].pop("evidence_index_ref")
    state[receipts.MARKER]["groups"]["quotes"]["hashes"][rows[0]["field"]] = digest(rows[0])
    with pytest.raises(ValueError, match="MISSING_INDEX"):
        receipts.audit(local.directory, state, rows)


def test_local_consumers_replay_once_and_do_not_manufacture_a_handoff(local, monkeypatch):
    calls, audit = [], receipts.audit

    def audited(directory, state, rows):
        calls.append(len(rows))
        return audit(directory, state, rows)

    monkeypatch.setattr(receipts, "audit", audited)
    result = sequences.analyze(local.directory, CUTOFF, chip.now())
    assert calls == [14]
    detail = result["details"]["registered"]["daily"][DAY]
    assert detail["current_local_check"] and not detail["current_recheck"]
    assert detail["breadth"]["matched"] == 10 and detail["etf"]["close"] == 101
    assert result["brief"]["etf_periods"]["1"]["return_pct"] == 1
    assert result["sources"][DAY + ":" + chip.TARGET]["recheck_sha256"] is None
    snapshot = valuation.local_review(local.directory, CUTOFF, chip.now())
    assert calls == [14, 14] and "accepted_at" not in snapshot["summary"]

    def observed(field):
        row = snapshot["rows"][field]
        return row["observations"], row["evidence_sha256"]

    price, ref = valuation._close(observed, chip.TARGET, DAY, CUTOFF, local=True)
    assert price == 101 and ref["available_at"] == SEEN.isoformat() and "published_at" not in ref
    with pytest.raises((FileNotFoundError, ValueError)):
        valuation._batch(local.directory, CUTOFF, chip.now())
    assert not (local.directory / "commander.json").exists()


@pytest.mark.parametrize("reason", ["time", "ledger", "raw", "audit", "historical"])
def test_local_market_rejects_changed_or_unsigned_receipts(local, monkeypatch, reason):
    end = chip.now()
    if reason == "time":
        end -= timedelta(seconds=1)
    elif reason == "ledger":
        path = local.directory / "source-rechecks.json"
        ledger = auto.read(path)
        ledger["items"][0]["summary"] = "changed"
        _save(path, ledger)
    elif reason == "raw":
        local.write(chip.TARGET).write_bytes(b"{}")
    elif reason == "historical":
        monkeypatch.setattr(receipts, "FIRST", "2026-12-22")
    else:
        monkeypatch.setattr(receipts, "audit", lambda *args: None)
    with pytest.raises(ValueError):
        valuation.local_review(local.directory, CUTOFF, end)
