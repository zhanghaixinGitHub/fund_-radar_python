"""F05 账户只读接入。只用临时目录、内存证明及可替换的查询结果。"""

import json
from dataclasses import replace
from datetime import date, datetime, timedelta
from decimal import Decimal
from hashlib import sha256
from types import SimpleNamespace as Box

import pytest
from app.services import fund_daily_budget, fund_daily_commander, fund_daily_evidence
from app.services import fund_ready_account as readers
from app.services import fund_ready_account_chip as chip
from app.services import fund_ready_account_execution as advice
from app.services import fund_ready_account_rating as ratings
from app.services.direction_1d_protocol import digest
from app.services.fund_daily_scope import select_single_holding
from app.services.fund_evidence_index import Scope
from app.services.fund_f03_nav import Snapshot
from app.services.fund_f03_preparation import scope_of
from app.services.fund_f03_us import sample_input
from app.services.fund_f04_brief import _holding
from app.services.fund_ready_account import AccountReaders

CUTOFF = datetime.fromisoformat("2026-12-17T00:30:00+08:00")
NOW = CUTOFF + timedelta(minutes=20)
SCOPE = Scope(digest("owner"), "002112", "job", CUTOFF.isoformat())
HELD = {"002112": dict(shares="1", version=digest("snapshot"))}
END = date(2026, 11, 30)


def _binding(tmp_path, monkeypatch):
    monkeypatch.setattr(readers, "PROJECT", tmp_path)
    path = tmp_path / ".local-runs/automation-owner/account.json"
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({"owner_user_id": "owner"}), encoding="utf-8")
    return AccountReaders(tmp_path, clock=lambda: NOW)


def test_foreign_or_future_scope_rejected_before_query(tmp_path, monkeypatch):
    reader = _binding(tmp_path, monkeypatch)
    monkeypatch.setattr(readers, "_holdings", lambda *a: pytest.fail("unbound read"))
    for value in (replace(SCOPE, owner_hash=digest("other")),
                  replace(SCOPE, cutoff=(NOW + timedelta(seconds=1)).isoformat())):
        with pytest.raises(ValueError, match="OWNER|FUTURE"):
            reader.positions(value)


@pytest.mark.parametrize("positive", [True, False])
def test_current_holdings_gate_only_and_safe_pending(tmp_path, monkeypatch, positive):
    reader = _binding(tmp_path, monkeypatch)
    monkeypatch.setattr(readers, "_holdings", lambda owner, code: HELD if positive else {})
    assert _holding(reader.positions, SCOPE, lambda: NOW) == ({"status": "ADVICE_ONLY"} if positive else None)
    account = reader.account_reader(SCOPE)
    assert account["pending"] == (["advice_conditions"] if positive else ["NO_POSITIVE_POSITION"])
    assert account["binding"] == digest(SCOPE.keys()) and account["owner_scope"] == SCOPE.owner_hash
    assert account["business_version"] and account["advice_as_of"] == NOW.isoformat()
    assert "shares" not in json.dumps(account)


def _row(**change):
    defaults = dict(nav_date=END, created_at=CUTOFF, updated_at=CUTOFF, ann_date=END,
                    source_published_at=None, unit_nav=Decimal("1"), accumulated_nav=Decimal("2"))
    return Box(**{**defaults, **change})


@pytest.mark.parametrize("change", [
    dict(created_at=NOW), dict(updated_at=NOW), dict(ann_date=None), dict(ann_date=CUTOFF.date()),
    dict(ann_date=END - timedelta(days=1)), dict(source_published_at=NOW),
])
def test_late_or_undated_nav_not_covered(change):
    assert not ratings._visible(_row(**change), CUTOFF)


def test_verified_grant_conflict_and_explicit_overseas_dates(monkeypatch):
    from app.services import fund_f03_nav

    monkeypatch.setattr(fund_f03_nav, "now", lambda: NOW)
    grant = Box(apis={"fund_nav", "fund_div"}, verified=CUTOFF)
    snap = Snapshot("017437.OF", {ratings.TS: grant}, {}, [(_row(), ratings.TS)], (), END)
    checked = Box(status="SUCCEEDED", dividends_verified_at=CUTOFF)
    days, coverage = ratings._coverage(snap, checked, CUTOFF, END, None)
    assert days == ["2026-11-30"] and coverage == {"nav": days, "dividend": days}
    checked.dividends_verified_at = NOW
    _, missing = ratings._coverage(snap, checked, CUTOFF, END, [END])
    assert missing == {"nav": days}
    grant.verified = NOW
    assert ratings._coverage(snap, checked, CUTOFF, END, None) == ([], {"nav": []})


def test_no_old_or_wrong_share_dossier(monkeypatch):
    monkeypatch.setattr(ratings, "source_exists", lambda path: True)
    monkeypatch.setattr(ratings, "archive_root", lambda: readers.PROJECT)
    source = dict(fund_code="002112", as_of_date="2026-10-31")
    monkeypatch.setattr(ratings, "source_text", lambda *a, **k: json.dumps(source))
    monkeypatch.setattr(ratings, "raw_input", lambda *a, **k: pytest.fail("not current"))
    assert ratings.dossier("002112", CUTOFF) == (None, None)
    with pytest.raises(ValueError, match="SHARE"):
        ratings.dossier("017437", CUTOFF)


def _case():
    base = dict(fund_code="002112", horizon="T1", decision="UP")
    review = dict(base, factors=[dict(id="up", window_path="持续"), dict(id="down", mechanism="反证")],
                  dominant_factors=["up"], strongest_counter=["down"], summary="支持依据", change_conditions=["改判"])
    packet = dict(periods={"T1": {"status": "ESTIMATED"}})
    analysis = dict(base, review=review, review_hash=digest(review), packet_hash=digest(packet),
                    information_cutoff=CUTOFF.isoformat(), period=packet["periods"]["T1"], confidence="LOW")
    item = dict(analysis=analysis, case=base,
                workflow_identity=dict(owner_hash=SCOPE.owner_hash, snapshot_verified=True))
    return item, packet


def test_original_prior_keeps_estimate_and_rejects_changed_review():
    item, packet = _case()
    args = item, SCOPE, digest(packet), packet, CUTOFF.isoformat()
    result = readers._period(*args)
    assert result["confidence"] == "LOW" and "预计目标日" in result["support"] and result["counter"] == "反证"
    item["analysis"]["review"]["summary"] = "已更换"
    with pytest.raises(ValueError, match="PREVIOUS_RECORD"):
        readers._period(*args)


def _undecided(item, decision="ABSTAIN"):
    analysis = item["analysis"]
    item["case"]["decision"] = analysis["decision"] = decision
    review = analysis["review"]
    review.update(decision=decision, dominant_factors=[], abstention_reasons=["DATA_MISSING"],
                  recovery_conditions=["补齐公告原件"], packet_hash=analysis["packet_hash"])
    analysis["review_hash"] = digest(review)
    return item


@pytest.mark.parametrize("decision", ["ABSTAIN", "BLOCKED"])
def test_abstention_never_infers_direction_from_summary(decision):
    item, packet = _case()
    _undecided(item, decision)
    assert readers._period(item, SCOPE, digest(packet), packet, CUTOFF.isoformat()) is None


@pytest.mark.parametrize(("field", "wrong"), [
    ("packet_hash", digest("other")), ("recovery_conditions", []), ("abstention_reasons", [" "]),
    ("dominant_factors", ["up"]), ("decision", "UP"),
])
def test_abstention_checks_original_binding_and_reasons(field, wrong):
    item, packet = _case()
    analysis = _undecided(item)["analysis"]
    analysis["review"][field] = wrong
    analysis["review_hash"] = digest(analysis["review"])
    with pytest.raises(ValueError, match="PREVIOUS_(RECORD|ABSTENTION)"):
        readers._period(item, SCOPE, digest(packet), packet, CUTOFF.isoformat())


def test_one_abstention_withholds_whole_previous_and_still_checks_remaining_periods(monkeypatch):
    packet = dict(fund_code=SCOPE.fund_code, periods={h: {"status": "ESTIMATED"} for h in readers.PERIODS})
    cases = []
    for h in readers.PERIODS:
        item, _ = _case()
        analysis = item["analysis"]
        item["case"]["horizon"] = analysis["horizon"] = analysis["review"]["horizon"] = h
        analysis.update(review_hash=digest(analysis["review"]), packet_hash=digest(packet))
        cases.append(item)
    _undecided(cases[0])
    archive = dict(publication_type="STRICT_V2_TRIAL", owner_audit=dict(owner_hash=SCOPE.owner_hash),
                   cases=cases, source_packets={SCOPE.fund_code: {}})
    record = dict(release_id="prior", adopted_at=CUTOFF + timedelta(minutes=1), archive=archive)
    session = Box(execute=lambda *a: Box(mappings=lambda: Box(first=lambda: record)), connection=lambda: None)
    proof = dict(packet=packet,
                 data=dict(fund_code=SCOPE.fund_code, information_cutoff=CUTOFF.isoformat()))
    monkeypatch.setattr(readers, "ReleaseEvidence", lambda c: Box(
        read_packet=lambda *a, **kw: {"canonical_json": json.dumps(proof)}))
    assert readers._previous(session, SCOPE, NOW) is None
    cases[-1]["workflow_identity"]["owner_hash"] = digest("wrong")
    with pytest.raises(ValueError, match="PREVIOUS_RECORD"):
        readers._previous(session, SCOPE, NOW)


@pytest.mark.parametrize("wrong", ["owner", "packet", "scope", "carried"])
def test_previous_must_be_one_bound_publication(wrong):
    item, packet = _case()
    if wrong == "owner":
        item["workflow_identity"]["owner_hash"] = digest("foreign")
    elif wrong == "packet":
        item["analysis"]["packet_hash"] = digest("other")
    elif wrong == "scope":
        item["case"]["fund_code"] = "008888"
    else:
        item["carried_forward"] = True
    with pytest.raises(ValueError, match="PREVIOUS_RECORD"):
        readers._period(item, SCOPE, digest(packet), packet, CUTOFF.isoformat())


def test_real_ledger_shape_verifies_external_original_and_rejects_changed_proof(tmp_path, monkeypatch):
    state = dict(checked_at=NOW.isoformat(), owner_user_id="owner", scope=["002112"], scope_hash=digest(["002112"]),
                 scope_selection=select_single_holding("002112", ["002112"]), supplement_run_id="job",
                 window=dict(window_open_at="2026-12-17T00:00:00+08:00", base_nav_date="2026-12-16",
                             target_nav_date="2026-12-17", deadline_at="2026-12-17T23:59:59+08:00"))
    assert scope_of(state).keys() == SCOPE.keys()
    source = {"raw_sha256": digest("original"), "url": "https://example.org/fund", "published_at": SCOPE.cutoff}
    proof = dict(fund_code="002112", owner_scope=SCOPE.owner_hash, cutoff=SCOPE.cutoff, job_id="job",
                 ledger_hash=digest(HELD),
                 trade_conditions=dict(fund_code="002112", checked_at=NOW.isoformat(), verified=True,
                                       source_ref=source["raw_sha256"]))
    raw = json.dumps(proof).encode()
    row = dict(fund_code="002112", field="advice_conditions", status="NEW_VERIFIED", attempted_at=NOW.isoformat(),
               evidence_ref="terms.json", evidence_sha256=sha256(raw).hexdigest(), public_sources=[source])
    common = dict(job_id="job", window=state["window"])
    data = {"run.json": state, "supplement-catalog.json": dict(common, tasks=[dict(row)]),
            "002112.json": dict(common, items=[row])}
    (tmp_path / "supplement-funds").mkdir()
    for name in data:
        (tmp_path / ("supplement-funds" if name == "002112.json" else "") / name).touch()
    monkeypatch.setattr(advice, "read", lambda path: data[path.name])
    monkeypatch.setattr(advice, "original_bytes", lambda p: raw)
    monkeypatch.setattr(advice, "_original_path", lambda s: (tmp_path / "actual", s["raw_sha256"]))
    monkeypatch.setattr(advice, "_raw_bytes", lambda p, sha: b"verified")
    result = advice.execution(tmp_path, SCOPE, HELD, CUTOFF, lambda: NOW)
    assert result["trade_conditions"]["verified"] is True and "pending" not in result
    row["public_sources"] = []
    assert advice.execution(tmp_path, SCOPE, HELD, CUTOFF, lambda: NOW)["pending"] == ["advice_conditions"]
    row["evidence_sha256"] = digest("changed")
    with pytest.raises(ValueError, match="PROOF_CHANGED"):
        advice.execution(tmp_path, SCOPE, HELD, CUTOFF, lambda: NOW)


def test_017437_checks_all_four_periods_and_private_overlap(tmp_path, monkeypatch):
    data = sample_input()
    cutoff = datetime.fromisoformat(data["information_cutoff"])
    at = datetime.fromisoformat(data["advice_as_of"])
    scope = replace(SCOPE, fund_code="017437", cutoff=cutoff.isoformat())
    held = {"017437": dict(shares="1", version=digest("current"))}
    data["ledger_hash"] = digest(held)
    sources = {}
    for period in data["periods"].values():
        for field, row in period["cross_market"].items():
            if field == "overlap":
                row.update(owner_scope=scope.owner_hash, source_ref=digest(held))
            else:
                sources[row["source_ref"]] = dict(url="https://example.org/rules", published_at=row["published_at"])
    monkeypatch.setattr(advice, "_conditions", lambda *a: (data, digest("proof"), at, sources))
    result = advice.execution(tmp_path, scope, held, cutoff, lambda: at)
    assert len(result["periods"]) == 4 and "pending" not in result
    data["periods"]["T5_V1"]["cross_market"]["overlap"]["source_ref"] = digest("old")
    assert advice.execution(tmp_path, scope, held, cutoff, lambda: at)["pending"] == ["T5_V1.overlap"]


def test_008888_unknown_weights_are_not_zero(monkeypatch):
    scope = replace(SCOPE, fund_code="008888")
    held = {"008888": dict(shares="1", version=digest("v")), **HELD}
    monkeypatch.setattr(advice, "exposure", lambda *a: {"watch": []})
    assert advice._positions(held, scope, NOW) is None
    monkeypatch.setattr(advice, "exposure", lambda fund, at: {
        "watch": [dict(security="XYZ", combined_pct="12" if fund == "008888" else None)]})
    positions = advice._positions(held, scope, NOW)
    assert positions[0]["weights"] == {"XYZ": "12"} and positions[1]["weights"] == {}


@pytest.fixture
def staging(tmp_path, monkeypatch):
    reader = _binding(tmp_path, monkeypatch)
    folder = tmp_path / ".local-runs" / "daily-prediction-20261217-fund-002112"
    reader.directory = folder
    monkeypatch.setattr(advice, "PROJECT", tmp_path)
    monkeypatch.setattr(readers, "_holdings", lambda *a: HELD)
    monkeypatch.setattr(advice, "assert_daily_budget", lambda *a: None)
    monkeypatch.setattr(fund_daily_budget, "assert_daily_budget", lambda *a: None)
    monkeypatch.setattr(fund_daily_evidence, "PYTHON_ROOT", tmp_path)
    state = dict(checked_at=NOW.isoformat(), owner_user_id="owner", scope=["002112"], scope_hash=digest(["002112"]),
                 scope_selection=select_single_holding("002112", ["002112"]), supplement_run_id="job",
                 window=dict(window_open_at="2026-12-17T00:00:00+08:00", base_nav_date="2026-12-16",
                             target_nav_date="2026-12-17", deadline_at="2026-12-17T23:59:59+08:00"))
    task = dict(fund_code="002112", field="advice_conditions", required_date="2026-12-17")
    catalog = dict(job_id="job", window=state["window"], tasks=[task])
    advice.save(folder / "run.json", state)
    advice.save(folder / "supplement-catalog.json", catalog)
    advice.save(folder / "source-rechecks.json", dict(job_id="job", items=[]))
    proof = folder / "original.txt"
    proof.write_bytes(b"official terms for 002112")
    sha = sha256(proof.read_bytes()).hexdigest()
    source = dict(raw_path=str(proof), raw_sha256=sha, url="https://example.org/terms", published_at=SCOPE.cutoff)
    receipt = dict(fund_code="002112", identity=advice.identity(state), reviewed_by="reviewer",
                   items=[dict(task, status="REVIEW_REQUIRED")])
    terms = dict(trade_conditions=dict(fund_code="002112", checked_at=NOW.isoformat(), verified=True, source_ref=sha))
    return reader, state, dict(receipt=receipt, terms=terms, public_sources=[source], summary="已核同份额办理条件")


def test_stage_into_existing_worker_merge_then_read_back(staging, monkeypatch):
    from app.services import fund_exposure_common as exposure
    from app.services.fund_daily_handoff import template_order
    from tests.test_fund_daily_commander import audit

    reader, state, kwargs = staging
    # 原件读回走现行派工和交回路径，测试票据只落在本例临时目录。
    monkeypatch.setattr(fund_daily_budget, "GATE_ROOT", advice.PROJECT / "gate")
    monkeypatch.setenv("CODEX_THREAD_ID", "test-owner")
    monkeypatch.setattr(exposure, "now", lambda: NOW)
    binding = fund_daily_commander.identity(state)
    code = "002112"
    ticket = dict(run_dir=str(reader.directory), fund_code=code, enabled=True, day=binding["day"],
                  armed_at=CUTOFF.isoformat(), thread_id="test-owner", identity=binding)
    advice.save(fund_daily_budget.GATE_ROOT / "funds" / code / "armed.json", ticket)
    prior = {**kwargs["receipt"]["items"][0], "status": "NOT_ATTEMPTED"}
    ledger = dict(day=binding["day"], job_id=binding["job_id"], window=binding["window"], fund_code=code)
    advice.save(reader.directory / "supplement-funds/002112.json", dict(ledger, items=[prior]))
    commander = fund_daily_commander.Commander(reader.directory, state, NOW, audit=audit(state))
    commander.change("dispatch", code=code, worker="test-worker")
    kwargs["receipt"].update(template_order(reader.directory, binding, code))
    receipt = reader.stage_conditions(SCOPE, **kwargs)
    assert kwargs["receipt"]["items"][0]["status"] == "REVIEW_REQUIRED"
    assert receipt["items"][0]["status"] == "NEW_VERIFIED"
    assert reader.account_reader(SCOPE)["pending"] == ["advice_conditions"]
    assert reader.stage_conditions(SCOPE, **kwargs) == receipt

    def publish(directory, state, catalog, rows):
        from app.services.fund_materials_store import versioned_save

        versioned_save(directory / "supplement-funds/002112.json", dict(ledger, items=rows))
        return {"day": binding["day"]}

    monkeypatch.setattr(fund_daily_commander, "publish_material_rows", publish)
    merged = fund_daily_commander.merge_worker_receipt(reader.directory, state, receipt, project=advice.PROJECT)
    assert merged["handoff"]["status"] == "AWAITING_ACCEPT"
    assert reader.account_reader(SCOPE)["trade_conditions"] == kwargs["terms"]["trade_conditions"]
    with monkeypatch.context() as patch:
        patch.setattr(readers, "_holdings", lambda *a: {"002112": dict(shares="2", version=digest("moved"))})
        assert reader.account_reader(SCOPE)["pending"] == ["advice_ledger", "advice_conditions"]
    (reader.directory / "original.txt").write_bytes(b"wrong original")
    with pytest.raises(ValueError, match="DIGEST_MISMATCH"):
        reader.account_reader(SCOPE)


@pytest.mark.parametrize("error", ["unreviewed", "no_source", "late", "foreign", "missing", "self_verified"])
def test_stage_no_writes_on_invalid_evidence(staging, error):
    reader, _, kwargs = staging
    if error == "unreviewed":
        kwargs["receipt"]["reviewed_by"] = ""
    elif error == "no_source":
        kwargs["public_sources"] = []
    elif error == "late":
        kwargs["public_sources"][0]["published_at"] = (NOW + timedelta(minutes=5)).isoformat()
    elif error == "foreign":
        kwargs["receipt"]["identity"]["owner_hash"] = digest("other")
    elif error == "missing":
        kwargs["receipt"]["items"] = []
    else:
        kwargs["terms"]["trade_conditions"]["source_ref"] = digest("unbound")
    with pytest.raises(ValueError):
        reader.stage_conditions(SCOPE, **kwargs)
    assert not (reader.directory / "worker-evidence").exists()


def test_017437_generate_original_linked_conditions_for_existing_quality_gate(staging, monkeypatch):
    from app.services.fund_daily_quality import CROSS_MARKET_FIELDS, _cross_market

    reader, state, kwargs = staging
    data = sample_input()
    at = datetime.fromisoformat(data["advice_as_of"])
    code = "017437"
    reader.clock = lambda: at
    reader.directory = reader.directory.parent / "daily-prediction-20261217-fund-017437"
    held = {code: dict(shares="1", version=digest("this version"))}
    monkeypatch.setattr(readers, "_holdings", lambda *args: held)
    state.update(scope=[code], scope_hash=digest([code]), scope_selection=select_single_holding(code, [code]),
                 checked_at=at.isoformat())
    scope = scope_of(state)
    row = kwargs["receipt"]["items"][0]
    row["fund_code"] = code
    kwargs["receipt"].update(fund_code=code, identity=advice.identity(state))
    advice.save(reader.directory / "run.json", state)
    advice.save(reader.directory / "supplement-catalog.json", dict(job_id="job", window=state["window"], tasks=[row]))
    source = kwargs["public_sources"][0]
    source["published_at"] = at.isoformat()
    conditions = {}
    version = reader.account_reader(scope)["business_version"]
    for key, sample in data["periods"].items():
        values = sample["cross_market"]
        for field, entry in values.items():
            entry["source_ref"] = source["raw_sha256"]
            if field == "overlap":
                entry.update(owner_scope=scope.owner_hash, source_ref=version)
        conditions[key] = dict(cross_market=values)
    kwargs["terms"] = {"periods": conditions}
    staged = reader.stage_conditions(scope, **kwargs)
    assert _cross_market(staged["items"][0], {}) == dict.fromkeys(CROSS_MARKET_FIELDS, "VERIFIED")
    advice.save(reader.directory / "supplement-funds" / (code + ".json"),
                dict(job_id="job", window=state["window"], items=staged["items"]))
    assert reader.account_reader(scope)["periods"] == conditions
    del conditions["T1"]["cross_market"]["redemption"]
    with pytest.raises(ValueError, match="FIELDS"):
        reader.stage_conditions(scope, **kwargs)


class _History:
    def __init__(self, inputs, root):
        self.sources = inputs["sources"]

    def original(self, key):
        return self.sources[key]

    def json(self, key):
        return self.sources[key]["value"]

    def table(self, key, *, symbol):
        assert symbol == "980017.SZ"
        return self.json(key)


@pytest.fixture
def chip_history(monkeypatch, tmp_path):
    days = ["2023-11-30", "2026-10-07", "2026-10-08", "2026-11-30"]
    params = dict(ts_code="980017.SZ", start_date="20231130", end_date="20261130")
    common = dict(http_status=200, archive_kind="ORIGINAL", acquired_at=SCOPE.cutoff)
    index = dict(common, url="https://api.tushare.pro", api_name="index_daily", params=params,
                 params_without_credentials=dict(params), value=[dict(trade_date=d, close="10") for d in days])
    official = dict(common, url=chip.OFFICIAL, value=dict(ShowData=days[:2], JiZhunName=["1", "2"]))
    refs = {"index": index, "official": official}
    profile = dict(fund_code="008888", as_of_date=days[-1], share_class="C")
    perf = dict(profile, sources=refs, verified_at=SCOPE.cutoff, index_ref="index", official_benchmark_ref="official")
    metadata = dict(profile, legal_name="基金", primary_report_hash="proof",
                    r5_inputs=dict(profile, performance=perf, sources=refs))
    monkeypatch.setattr(chip, "archive_root", lambda: tmp_path)
    monkeypatch.setattr(chip, "RawArchive", _History)
    monkeypatch.setattr(chip, "source_exists", lambda path: True)
    monkeypatch.setattr(chip, "read", lambda path: metadata)
    monkeypatch.setattr(chip, "_peers", lambda *args: ([], {}))
    bundle = dict(profile, original_report_archive=dict(sha256="proof"), identity=dict(legal_name="基金"))
    grant = Box(verified=CUTOFF, apis={"index_daily"}, retention=365)
    return (dict(bundle=bundle, as_of=days[-1]), days, CUTOFF, grant), refs


def test_index_observations_do_not_fill_official_or_tax_adjusted_rate(chip_history):
    args, refs = chip_history
    days = args[1]
    assert chip.chip_coverage(*args) == ([], {"index_980017": days, "official_benchmark": days[:2]})
    args[3].apis.clear()
    assert chip.chip_coverage(*args) == ([], {"official_benchmark": days[:2]})
    refs["official"]["acquired_at"] = NOW.isoformat()
    assert chip.chip_coverage(*args) == ([], {})


@pytest.mark.parametrize("issue", ["index_day", "request", "share", "conflict", "duplicate"])
def test_wrong_monthly_source_or_revision_never_covers_days(chip_history, issue):
    args, refs = chip_history
    if issue == "index_day":
        refs["index"]["value"][0]["trade_date"] = "2023-11-29"
    elif issue == "request":
        refs["index"]["params"]["ts_code"] = "000171.SH"
    elif issue == "share":
        refs["official"]["url"] = chip.OFFICIAL.replace("008888", "008887")
    elif issue == "conflict":
        refs["earlier"] = dict(refs["official"], value=dict(ShowData=["2023-11-30"], JiZhunName=["11"]))
    else:
        refs["official"]["value"]["ShowData"][0] = "2026-10-07"
    with pytest.raises(ValueError, match="READY_CHIP"):
        chip.chip_coverage(*args)
