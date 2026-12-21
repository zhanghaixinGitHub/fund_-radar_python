"""正式试跑前的只读开关、账户限制、冷启动和版本复查。"""

import json
from datetime import datetime, timedelta
from hashlib import sha256
from io import BytesIO
from types import SimpleNamespace
from zipfile import ZipFile

import pytest
from app.commands import fund_008888_trial as trial
from app.services.direction_1d_protocol import digest

AT = datetime.fromisoformat("2026-12-17T20:31:00+08:00")
DAY = "2026-12-17"
MONTH = "2026-11-30"


@pytest.fixture
def observed():
    weights = {k: "2.000" for k in trial.quotes.SYMBOLS if k != trial.quotes.TARGET}
    facts = dict(reports={"159995": dict(version="v1")}, covered_pct="20",
                 top10=[dict(code=k, combined_pct=v) for k, v in weights.items()])
    return dict(account=dict(positive=True, pending=[], nav_date=DAY,
                             weight_version=trial.account.weight_version(weights)),
                indices=dict(observed=3, schema=trial.REV, guard=True, period=DAY,
                             rows={s: dict(status="OBSERVED") for s in trial.SYMBOLS[trial.CODE]},
                             grants=dict(index_daily="v1", fund_daily="v1", daily="v1")),
                runtime=dict(healthy=True, listener=dict(chip_policy=True), current_hash_matches=True,
                             retained_hash_matches=True, rollback_exercised=True),
                task=dict(config_now=dict(status="PAUSED"), config_matches_target=True, schedule_matches_target=True),
                quotes=dict(period=DAY, ready_for_recheck=True, target=dict(version="v1"),
                            rows={k: {"status": "OBSERVED"} for k in trial.quotes.SYMBOLS}),
                rating=dict(prior_rating=dict(kind="估算分"), same_month=True, missing=[], as_of=MONTH),
                history=dict(as_of=MONTH, history={"008888": dict(nav=dict(latest=DAY))}),
                benchmark=dict(as_of=MONTH), exposure=dict(as_of=MONTH, companies=dict(verified=10),
                                                           exposure=facts, gaps=[]))


@pytest.mark.parametrize("key,field,bad,why", [
    ("task", "config_matches_target", False, "ORIGINAL_TASK_REVIEW"),
    ("task", "schedule_matches_target", False, "ORIGINAL_TASK_REVIEW"),
    ("task", "config_now", {"status": "ACTIVE"}, "ORIGINAL_TASK_REVIEW"),
    ("runtime", "healthy", False, "SERVICES"),
    ("runtime", "listener", {"chip_policy": False}, "DEPLOY_CHIP_POLICY"),
    ("runtime", "current_hash_matches", False, "DEPLOY_CHIP_POLICY"),
    ("runtime", "retained_hash_matches", False, "RETAINED_PACKAGE"),
    ("runtime", "rollback_exercised", False, "ROLLBACK_EXERCISED"),
    ("indices", "observed", 2, "INDEX_RECEIPTS"),
    ("indices", "schema", "old", "SERVICES"),
    ("indices", "guard", False, "SERVICES"),
    ("quotes", "period", "2026-12-16", "CLOSE_RECEIPTS"),
    ("quotes", "rows", {}, "CLOSE_RECEIPTS"),
    ("quotes", "ready_for_recheck", False, "CLOSE_RECEIPTS"),
    ("account", "pending", ["FUNDING_REVIEW"], "ACCOUNT_REVIEW"),
    ("rating", "prior_rating", {}, "RATING_READBACK"),
    ("rating", "same_month", False, "NEW_MONTH_REVIEW"),
    ("benchmark", "as_of", "2026-10-30", "NEW_MONTH_REVIEW"),
    ("exposure", "companies", {"verified": 9}, "CORE_DISCLOSURES"),
    ("account", "weight_version", "other", "CORE_DISCLOSURES"),
    ("quotes", "target", {"version": "old"}, "CORE_DISCLOSURES"),
])
def test_missing_control_never_opens_trial(observed, key, field, bad, why):
    observed[key][field] = bad
    review = trial._decision(observed)
    assert review["status"] == "DEFER" and review["blocking"] == [why]
    assert not review["approval_granted"]


def test_before_close_is_not_missing_disclosure_or_permission_to_launch(observed):
    observed["quotes"] = dict(period=DAY, ready_for_recheck=False, status="NOT_CLOSED")
    observed["indices"]["observed"] = 0
    review = trial._decision(observed)
    assert review["blocking"] == ["WAIT_FOR_CLOSE"] and review["status"] == "DEFER"
    observed["account"]["weight_version"] = "changed"
    assert set(trial._decision(observed)["blocking"]) == {"WAIT_FOR_CLOSE", "CORE_DISCLOSURES"}


@pytest.mark.parametrize("api", ["index_daily", "fund_daily", "daily"])
@pytest.mark.parametrize("grant", [None, "changed"])
def test_preclose_cannot_mask_missing_or_mixed_grants(observed, api, grant):
    observed["quotes"] = dict(period=DAY, ready_for_recheck=False, status="NOT_CLOSED")
    observed["indices"]["grants"][api] = grant
    assert set(trial._decision(observed)["blocking"]) == {"WAIT_FOR_CLOSE", "CLOSE_SOURCE_PERMISSIONS"}


@pytest.mark.parametrize("action", ["wrong_symbol", "missing", "unverified"])
def test_three_indices_must_match_the_fund_even_when_counter_says_three(observed, action):
    rows = observed["indices"]["rows"]
    row = rows.pop("980017.SZ")
    if action == "wrong_symbol":
        rows["000171.SH"] = row
    if action == "unverified":
        rows["980017.SZ"] = dict(status="REVIEW_REQUIRED")
    assert trial._decision(observed)["blocking"] == ["INDEX_RECEIPTS"]


def test_only_limit_affected_outputs_and_do_not_auto_start(observed):
    observed["rating"]["missing"] = ["peer_benchmarks"]
    observed["exposure"]["gaps"] = ["UNDISCLOSED_PORTFOLIO_UNKNOWN"]
    observed["account"].update(nav_date="2026-12-15", overlap=dict(no_weights=6))
    review = trial._decision(observed)
    assert not review["approval_granted"] and review["status"] == "AWAIT_AUTHORIZATION"
    assert set(review["review"]) == {"CONDITIONAL_RATING_ONLY", "DISCLOSED_EXPOSURE_ONLY",
                                     "PARTIAL_ACCOUNT_OVERLAP", "LEDGER_NAV_BEHIND_RECEIPT"}
    assert "NAV_SYNC_READBACK" in review["at_execution"]


def test_skip_no_position(monkeypatch):
    monkeypatch.setattr(trial, "now", lambda: AT)
    monkeypatch.setattr(trial, "owner_id", lambda: "test-owner")
    monkeypatch.setattr(trial.account, "review", lambda *args: {"positive": False})
    monkeypatch.setattr(trial, "_status", lambda: pytest.fail("unexpected service"))
    result = trial.run()
    assert result["decision"]["status"] == "SKIPPED_NO_POSITIVE_POSITION"
    assert result["next_scheduled_cutoff"] == "2026-12-18T00:30:00+08:00"
    assert result["preview_only"] and not result["dispatch_requested"] and not result["production_writes"]


@pytest.mark.parametrize("policy,label,expected", [(False, True, False), (True, False, False), (True, True, True)])
def test_read_actual_deployed_package(tmp_path, policy, label, expected):
    name = "fund-core-20261216-105629-186.jar"
    path = tmp_path / name
    with ZipFile(path, "w") as out:
        out.writestr(trial.POLICY + ".class", b"chipCoverage" if policy else b"old")
        if label:
            out.writestr(trial.POLICY + "$ChipCoverage.class", b"ESTIMATED")
    package = trial._package(tmp_path, name)
    assert package["chip_policy"] is expected
    assert package["sha256"] == sha256(path.read_bytes()).hexdigest()
    with pytest.raises(ValueError, match="RUNTIME_PATH"):
        trial._package(tmp_path, "../" + name)


def _write_package(folder, fixed):
    data = BytesIO()
    with ZipFile(data, "w") as jar:
        jar.writestr(trial.POLICY + ".class", b"chipCoverage" if fixed else b"prior")
        if fixed:
            jar.writestr(trial.POLICY + "$ChipCoverage.class", b"ESTIMATED")
    raw = data.getvalue()
    version = sha256(raw).hexdigest()
    path = folder / f"fund-core-sha256-{version}.jar"
    path.write_bytes(raw)
    return version, path


@pytest.fixture
def deployed(tmp_path, monkeypatch):
    folder = tmp_path / "workspace-runtime"
    folder.mkdir()
    reports = tmp_path / "reports"
    switch = reports / "2026-12-18/java-switch.json"
    switch.parent.mkdir(parents=True)
    history = folder / "java-healthy.json"
    a, old = _write_package(folder, False)
    b, active = _write_package(folder, True)
    history.write_text(json.dumps(dict(current=b, previous=a)), encoding="utf-8")
    data = dict(version="JAVA_SWITCH_V1", steps=[
        dict(mode=mode, sha256=version, healthy=True, checked_at=f"2026-12-18T09:0{i}:00+08:00")
        for i, (mode, version) in enumerate((("Reuse", b), ("Previous", a), ("Previous", b)))])
    switch.write_text(json.dumps(data), encoding="utf-8")
    status = [dict(Service=name, Healthy=True, Running=True, RuntimeJar=active.name if name == "java" else None)
              for name in ("python", "java", "vue")]
    monkeypatch.setattr(trial, "LOCAL", tmp_path)
    monkeypatch.setattr(trial, "REPORTS", reports)
    monkeypatch.setattr(trial, "_status", lambda: status)
    monkeypatch.setattr(trial, "now", lambda: datetime.fromisoformat("2026-12-18T09:05:00+08:00"))
    monkeypatch.setattr(trial, "_fixed", lambda *_: pytest.fail("managed package used historical source"))
    return SimpleNamespace(folder=folder, old=old, active=active, a=a, b=b,
                           history=history, switch=switch, data=data, status=status)


def test_active_and_distinct_retained_hashes_bind_rollback_receipt(deployed):
    result = trial._runtime()
    assert result["listener"]["chip_policy"] and not result["retained"]["chip_policy"]
    assert result["current_hash_matches"] and result["retained_hash_matches"]
    assert result["listener"]["sha256"] == deployed.b and result["retained"]["sha256"] == deployed.a
    assert result["rollback_exercised"] and result["history_status"] == result["rollback_status"] == "VERIFIED"
    assert result["switch_receipt_sha256"] == sha256(deployed.switch.read_bytes()).hexdigest()


def test_later_same_day_release_uses_its_own_evidence_without_fallback_on_corruption(deployed):
    d = deployed
    versioned = d.switch.with_name(f"java-switch-{d.b}.json")
    versioned.write_text(json.dumps(d.data, indent=2), encoding="utf-8")
    assert trial._runtime()["switch_receipt_sha256"] == sha256(versioned.read_bytes()).hexdigest()
    d.data["steps"][1]["sha256"] = d.b
    versioned.write_text(json.dumps(d.data), encoding="utf-8")
    assert trial._runtime()["rollback_status"] == "INVALID"


def test_old_policy_cannot_be_the_restored_fix_even_with_matching_steps(deployed):
    d = deployed
    d.history.write_text(json.dumps(dict(current=d.a, previous=d.b)), encoding="utf-8")
    d.status[1]["RuntimeJar"] = d.old.name
    for step, version in zip(d.data["steps"], (d.a, d.b, d.a), strict=True):
        step["sha256"] = version
    d.switch.write_text(json.dumps(d.data), encoding="utf-8")
    result = trial._runtime()
    assert result["rollback_status"] == "POLICY_UNVERIFIED" and not result["rollback_exercised"]


@pytest.mark.parametrize("fault", ["missing", "array", "duplicate", "wrong_current", "same", "wrong_previous",
                                   "no_previous", "lost_active", "lost_old", "modified_active", "modified_old",
                                   "malformed_jar", "upper", "escape", "unhealthy", "changed"])
def test_invalid_runtime_cannot_use_good_switch(deployed, monkeypatch, fault):
    d = deployed
    if fault == "missing":
        d.history.unlink()
    elif fault == "array":
        d.history.write_text("[]", encoding="utf-8")
    elif fault == "duplicate":
        d.history.write_text(f'{{"current":"{d.b}","current":"{d.b}","previous":"{d.a}"}}', encoding="utf-8")
    elif fault == "wrong_current":
        d.history.write_text(json.dumps(dict(current="a" * 64, previous=d.a)), encoding="utf-8")
    elif fault in {"same", "wrong_previous", "no_previous"}:
        prior = {"same": d.b, "wrong_previous": "../" + d.a, "no_previous": None}[fault]
        d.history.write_text(json.dumps(dict(current=d.b, previous=prior)), encoding="utf-8")
    elif fault in {"lost_active", "lost_old"}:
        (d.active if fault == "lost_active" else d.old).unlink()
    elif fault in {"modified_active", "modified_old"}:
        # 仍可读的压缩包也必须检查整包摘要。
        path = d.active if fault == "modified_active" else d.old
        path.write_bytes(path.read_bytes() + b"modified")
    elif fault == "malformed_jar":
        version = sha256(b"corrupt").hexdigest()
        (d.folder / f"fund-core-sha256-{version}.jar").write_bytes(b"corrupt")
        d.history.write_text(json.dumps(dict(current=d.b, previous=version)), encoding="utf-8")
    elif fault in {"upper", "escape"}:
        d.status[1]["RuntimeJar"] = d.active.name.upper() if fault == "upper" else "../" + d.active.name
    elif fault == "unhealthy":
        d.status[2]["Healthy"] = False
    else:
        later = [dict(r) for r in d.status]
        later[1]["RuntimeJar"] = d.old.name
        status = iter([d.status, later])
        monkeypatch.setattr(trial, "_status", lambda: next(status))
    result = trial._runtime()
    assert not result["rollback_exercised"]
    if fault == "changed":
        assert result["history_status"] == "RUNTIME_CHANGED"
    if fault in {"modified_active", "wrong_current", "lost_active", "missing"}:
        assert not result["current_hash_matches"]
    if fault in {"modified_old", "wrong_previous", "lost_old", "malformed_jar", "no_previous"}:
        assert not result["retained_hash_matches"]


@pytest.mark.parametrize("fault", ["absent", "broken", "wrong_schema", "missing_step", "current", "prior", "recovery",
                                   "wrong_mode", "unhealthy", "time_order", "wrong_day", "no_zone", "future", "failed"])
def test_matching_package_is_not_a_switch(deployed, fault):
    d, steps = deployed, deployed.data["steps"]
    if fault == "absent":
        d.switch.unlink()
    elif fault == "broken":
        d.switch.write_bytes(b"invalid")
    else:
        if fault == "wrong_schema":
            d.data["version"] = "R03_ISOLATED"
        elif fault == "missing_step":
            steps.pop()
        elif fault in ("current", "prior", "recovery"):
            steps[("current", "prior", "recovery").index(fault)]["sha256"] = "0" * 64
        elif fault == "wrong_mode":
            steps[2]["mode"] = "Current"
        elif fault == "unhealthy":
            steps[1]["healthy"] = 1
        elif fault == "failed":
            d.data["rollback_exercised"] = False
        else:
            steps[2]["checked_at"] = {"time_order": steps[0]["checked_at"], "wrong_day": "2026-12-19T09:02:00+08:00",
                                      "no_zone": "2026-12-18T09:02:00", "future": "2026-12-18T10:00:00+08:00"}[fault]
        d.switch.write_text(json.dumps(d.data), encoding="utf-8")
    result = trial._runtime()
    assert result["current_hash_matches"] and result["retained_hash_matches"]
    assert not result["rollback_exercised"] and result["switch_receipt_sha256"] is None


def test_timestamp_compatibility_does_not_certify_rollback(deployed, monkeypatch, observed):
    d = deployed
    current = d.folder / "fund-core-20261216-105629-186.jar"
    earlier = d.folder / "fund-core-20261209-105629-186.jar"
    current.write_bytes(d.active.read_bytes())
    earlier.write_bytes(d.old.read_bytes())
    d.status[1]["RuntimeJar"] = current.name
    samples = dict(listener=dict(file=current.name, sha256=d.b), earlier=dict(file=earlier.name, sha256=d.a))
    monkeypatch.setattr(trial, "_fixed", lambda *_: {"liveReadOnly": {"samples": samples}})
    result = observed["runtime"] = trial._runtime()
    assert result["history_status"] == "LEGACY" and result["retained_hash_matches"]
    assert not result["current_hash_matches"] and not result["rollback_exercised"]
    assert "ROLLBACK_EXERCISED" in trial._decision(observed)["blocking"]


def test_pinned_source_and_receipt_are_immutable(tmp_path, monkeypatch):
    monkeypatch.setattr(trial, "BASE", tmp_path)
    monkeypatch.setattr(trial, "REPORTS", tmp_path)
    monkeypatch.setattr(trial, "PROJECT", tmp_path)
    monkeypatch.setattr(trial, "storage_check", lambda *a: None)
    data = dict(checked_at=AT.isoformat(), preview_only=True)
    report = dict(data, content_hash=digest(data))
    path = trial.save(report)
    monkeypatch.setattr(trial, "BASE", path.parent)
    assert trial._fixed(path.stem, sha256(path.read_bytes()).hexdigest()) == report
    with pytest.raises(FileExistsError):
        trial.save(report)
    with pytest.raises(ValueError, match="BASELINE"):
        trial._fixed(path.stem, "0" * 64)
    with pytest.raises(ValueError, match="HASH"):
        trial.save(dict(report, preview_only=False))


@pytest.mark.parametrize("change", ["sources", "owner", "ledger", "window", "network", "wrong_fund"])
def test_concurrent_changes_fail_closed(observed, monkeypatch, change):
    clock = iter([AT, AT + timedelta(hours=5) if change == "window" else AT])
    monkeypatch.setattr(trial, "now", lambda: next(clock))
    users = iter(["owner", "other" if change == "owner" else "owner"])
    monkeypatch.setattr(trial, "owner_id", lambda: next(users))
    accounts = iter([observed["account"], {} if change == "ledger" else observed["account"]])
    monkeypatch.setattr(trial.account, "review", lambda *a: next(accounts))
    monkeypatch.setattr(trial, "required_session", lambda *a: DAY)
    monkeypatch.setattr(trial, "audit_day", lambda *a, **kw: {"items": {
        "008888": dict(observed["task"], dispatch_count=0, actual_models=[])}})
    monkeypatch.setattr(trial, "_runtime", lambda: observed["runtime"])
    monkeypatch.setattr(trial, "_indices", lambda *a: observed["indices"])
    monkeypatch.setattr(trial, "_rating", lambda *a: dict(observed["rating"], coverage_version=digest({})))
    monkeypatch.setattr(trial.AccountReaders, "rating_options", lambda *a: {"new": 1} if change == "sources" else {})
    for module, name in [(trial.quotes, "quotes"), (trial.exposure, "exposure"),
                         (trial.history, "history"), (trial.benchmark, "benchmark")]:
        monkeypatch.setattr(module, "run", lambda *a, name=name: observed[name])
    if change == "network":
        observed["quotes"]["network_requests"] = 1
    if change == "wrong_fund":
        observed["benchmark"]["fund_code"] = "002112"
    with pytest.raises(ValueError, match="CHIP_TRIAL_"):
        trial.run()
