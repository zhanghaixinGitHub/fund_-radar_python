"""阶段 4 的评分资料核验。共用日历只读，所有响应、持仓和登记均由隔离样例提供。"""

import json
from contextlib import nullcontext
from copy import deepcopy
from datetime import datetime, timedelta
from hashlib import sha256
from types import SimpleNamespace

import pytest
from app.db import session as database
from app.services import fund_f03_nav_source as source
from app.services import fund_f03_rating as rating
from app.services import fund_ready_account_chip as chip
from app.services import fund_ready_account_rating as account
from app.services import fund_ready_sources as domestic
from app.services import fund_stage4_rating as stage
from app.services import fund_stage4_rating_access as access
from app.services import fund_stage4_rating_pages as pages
from app.services.direction_1d_protocol import calendar, digest
from app.services.fund_evidence_index import Scope

NOW = datetime.fromisoformat("2026-12-18T00:31:00+08:00")
AT = NOW - timedelta(minutes=1)
END = "2026-11-30"
MANAGER = dict(ts_code="002112.OF", name="甲", ann_date="20241001", begin_date="20241001", end_date="20251130")


def scope(code, at=AT):
    return Scope("1" * 64, code, "isolated", at.isoformat())


def sessions():
    return [str(d) for d in calendar()[0] if "2023-11-30" <= str(d) <= END]


def test_contract_and_independent_observations_are_separate():
    dates = sessions()
    assert len(dates) == 726
    plan = rating.plan_rating("002112", AT.date(), sessions=dates, month_end=END)
    gaps = plan["missing_dates"]
    assert gaps["equity_index"] == gaps["bond_index"] == ["2026-11-27", END]
    assert gaps["term_deposit_after_tax"] == dates[:725]
    contract = plan["maintenance"]["contract"]
    assert contract["weights_pct"] == {"000171.SH": 85, "CBA00203": 15}
    assert contract["new_returns"]["count"] == 1 and contract["previous_close"] == dates[-2]
    assert contract["research_dates"]["count"] == 726 and len(contract["research_only"]) == 4
    assert plan["maintenance"]["actions"]["bond_index"] == "BOND_MAPPING_AND_GRANT_REQUIRED"
    old = rating.plan_rating("002112", "2026-11-13", sessions=dates)
    assert "bond_index" not in old["missing"] and "equity_index" not in old["missing"]


def test_38_missing_do_not_expand_to_full_window_or_skip_licensing(monkeypatch, tmp_path):
    dates = sessions()
    observed = {
        "index_980017": dict(dates=dates, reason="HISTORICAL_GRANT_PENDING", originals=["index"]),
        "official_benchmark": dict(dates=dates[:-38], reason="ISSUER_REUSE_RIGHTS_PENDING", originals=["official"]),
    }
    inputs = dict(month_end=END, sessions=dates, peers=list(stage.PEERS), available={"_observations": observed})
    original = deepcopy(inputs)
    plan = rating.plan_rating("008888", AT.date(), **inputs)
    assert plan["missing_dates"]["official_benchmark"] == dates[-38:]
    assert "index_980017" not in plan["missing_dates"] and "index_980017" in plan["missing"]
    seen = []

    def collect(root, cutoff, plan, tasks, budget, clock):
        seen.extend(tasks)
        return {}

    monkeypatch.setattr(pages, "collect", collect)
    outcome = stage.maintain(scope("008888"), options=inputs, directory=tmp_path,
                             budget=lambda: None, clock=lambda: NOW)
    assert seen == [("dividend:" + peer, "fund_div", peer) for peer in stage.PEERS]
    assert inputs == original and not outcome["rating_published"] and not outcome["frozen_changed"]
    assert outcome["missing_dates"]["official_benchmark"] == 38
    assert outcome["held"]["index_980017"] == "HISTORICAL_GRANT_PENDING"


def test_monthly_observations_survive_missing_score_without_silent_approval(tmp_path, monkeypatch):
    dates = sessions()
    common = dict(acquired_at=(AT - timedelta(days=10)).isoformat(), archive_kind="ORIGINAL", http_status=200)
    refs = {"index": dict(common, api_name="index_daily"), "official": dict(common, url=chip.OFFICIAL)}
    identity = dict(as_of_date=END, fund_code="008888", share_class="C")
    perf = dict(identity, sources=refs, verified_at=AT.isoformat(), index_ref="index",
                official_benchmark_ref="official")
    review = dict(identity, primary_report_hash="proof", legal_name="隔离C",
                  r5_inputs=dict(identity, sources=refs, performance=perf))
    monkeypatch.setattr(chip, "archive_root", lambda: tmp_path)
    monkeypatch.setattr(chip, "source_exists", lambda path: True)
    monkeypatch.setattr(chip, "read", lambda path: review)
    monkeypatch.setattr(chip, "_peers", lambda *args: (list(stage.PEERS), {}))
    monkeypatch.setattr(chip, "_index_days", lambda *args: dates)
    monkeypatch.setattr(chip, "_official", lambda *args: chip.official_values(
        dict(ShowData=dates[:-38], JiZhunName=["1"] * 688)))
    monkeypatch.setattr(chip, "RawArchive", lambda *args: None)
    grant = SimpleNamespace(apis={"index_daily"}, verified=AT, retention=365)
    peers, covered = chip.chip_coverage(None, dates, AT, grant, review_end=END)
    assert peers == list(stage.PEERS) and set(covered) == {"_observations"}
    assert len(covered["_observations"]["official_benchmark"]["dates"]) == 688
    record = dict(as_of=END, bundle=dict(identity, original_report_archive=dict(sha256="proof"),
                                          identity=dict(legal_name="隔离C")))
    _, covered = chip.chip_coverage(record, dates, AT, grant, review_end=END)
    assert covered["_observations"]["index_980017"]["reason"] == "HISTORICAL_GRANT_PENDING"


@pytest.mark.parametrize("value,reason", [
    ("None", "end_date_invalid"), ("--", "end_date_invalid"), ("20260230", "end_date_invalid"),
    (None, "end_date_missing"), ("20240101", "date_order"), ("20261201", "outside_month")])
def test_manager_placeholder_does_not_prove_tenure(value, reason):
    result = pages.tenure([dict(MANAGER, end_date=value)], "002112.OF", AT.date().replace(month=11, day=30))
    assert result["status"] == "TENURE_REVIEW" and result["issues"] == {reason: 1}
    assert result["announcement_required"]


def test_manager_requires_matching_announcement_and_share():
    assert pages.tenure([MANAGER], "002112.OF", AT.date())["status"] == "ANNOUNCEMENT_REQUIRED"
    with pytest.raises(source.SourceIssue, match="WRONG_SHARE"):
        pages.tenure([MANAGER], "017437.OF", AT.date())


@pytest.fixture
def isolated_pages(monkeypatch, historical_tushare):
    grant = source.Grant(source.TS, frozenset({"fund_div", "fund_manager"}), AT - timedelta(days=2), 120, 365, "grant")
    blobs, calls = {}, []

    def blob(raw, suffix):
        key = sha256(raw).hexdigest()
        blobs[key] = raw
        return key, key

    class Transport:
        def __init__(self, guard, *, verify_grant):
            self.check = verify_grant

        def __call__(self, actual, api, params):
            assert actual == grant and self.check(grant, api)
            calls.append((api, params["ts_code"]))
            fields = source.FIELDS[api].split(",")
            rows = [] if api == "fund_div" else [dict(MANAGER, end_date="N/A")]
            data = dict(fields=fields, items=[[row.get(k) for k in fields] for row in rows], has_more=False)
            return json.dumps(dict(code=0, data=data)).encode(), 200, NOW

        def close(self):
            pass

    monkeypatch.setattr(pages, "Transport", Transport)
    monkeypatch.setattr(pages, "get_engine", lambda: None)
    monkeypatch.setattr(pages, "_registration", lambda engine, code: (code + ".OF", grant))
    monkeypatch.setattr(pages, "_current_grant", lambda *args: True)
    monkeypatch.setattr(source, "now", lambda: NOW)
    monkeypatch.setattr(source, "blob", blob)
    monkeypatch.setattr(source, "source_bytes", lambda path: blobs[path.stem])
    return calls, blobs


def test_unpublished_month_two_peers_replay_original_once_then_detect_tamper(tmp_path, isolated_pages):
    calls, blobs = isolated_pages
    options = dict(month_end=END, sessions=[END], peers=list(stage.PEERS))

    def run(at):
        return stage.maintain(scope("008888", at), options=options, directory=tmp_path,
                              budget=lambda: None, clock=lambda: max(NOW, at))["checks"]

    current = run(AT)
    assert set(current) == {"dividend:012630", "dividend:012970"}
    assert all(v["status"] == "EMPTY_UNRESOLVED" and not v["zero_inferred"] and not v["by_cutoff"]
               for v in current.values())
    after = run(AT + timedelta(days=1))
    assert len(calls) == 2 and all(v["by_cutoff"] and v["reused"] and not v["accepted"] for v in after.values())
    blobs[next(iter(blobs))] = b"wrong-version"
    with pytest.raises(RuntimeError, match="NAV_RAW_CHANGED"):
        run(AT + timedelta(days=1))


def test_collect_manager_original_and_stop_when_permission_changed(tmp_path, isolated_pages, monkeypatch):
    jobs = [("manager_history", "fund_manager", "002112")]

    def run():
        return pages.collect(tmp_path, AT, dict(as_of=END), jobs, lambda: None, lambda: NOW)["manager_history"]

    got = run()
    assert got["issues"]["end_date_invalid"] == 1 and not got["accepted"]
    monkeypatch.setattr(pages, "_current_grant", lambda *args: False)
    assert run()["status"] == "GRANT_CHANGED"
    monkeypatch.setattr(pages, "_registration", lambda *args: ("002112.OF", None))
    assert run()["status"] == "NO_PERMISSION" and len(isolated_pages[0]) == 1


@pytest.mark.parametrize("status", ["MATCH", "ROUNDING_REVIEW", "CONFLICT", "NO_PERMISSION"])
def test_000171_reuse_only_after_precision_and_access(monkeypatch, status):
    seen = []

    class Sources:
        def __init__(self, *args, **kwargs):
            pass

        def cached(self, symbol, day, *, cutoff):
            seen.append((symbol, day))
            return {}, dict(date=day)

        def precision(self, item, cutoff, *, owner_hash):
            assert owner_hash == scope("002112").owner_hash
            return dict(status=status)

    monkeypatch.setattr(domestic, "ReadySources", Sources)
    days, available = sessions()[-2:], {}
    access._levels(SimpleNamespace(connection=lambda: None), scope("002112"), days, AT, available)
    assert seen == [("000171.SH", d) for d in days]
    if status == "MATCH":
        assert available["equity_index"] == days
    else:
        assert "equity_index" not in available and available["_observations"]["equity_index"]["reason"] == status


def grant(code, field):
    provider, resource, entity, kind = access.RESOURCES[field]
    permission = dict(fund_code=code, purpose="RATING", resource=resource, entity=entity,
                      market="CN", field=field, basis=kind)
    policy = dict(permissions=[permission], use="AUTHORIZED_RESEARCH_REPLAY", owner_hash=scope(code).owner_hash,
                  store_original=True, recheck=True, period_from="2023-11-30", period_through=END,
                  valid_from=(AT - timedelta(days=20)).isoformat(), expires_at=(AT + timedelta(days=10)).isoformat())
    return dict(source_code=provider, enabled=True, rate_limit_per_minute=30, retention_days=365,
                authorization_verified_at=AT - timedelta(days=30), authorized_api_names=[resource],
                license_scope=json.dumps(policy))


def test_cash_original_is_shared_but_grant_and_weight_are_per_fund():
    days = sessions()
    row = grant("008888", "cash_rate")
    assert access._access(row, scope("008888"), "cash_rate", days, AT, NOW)[1] == days
    assert access._access(row, scope("017437"), "cash_rate", days, AT, NOW) is None
    assert access._access(row, scope("008888"), "term_deposit_after_tax", days, AT, NOW) is None
    assert access._access(row, scope("008888"), "cash_rate", days, AT, NOW + timedelta(days=15)) is None
    assert [stage.basis(c, days)[1]["cash_pct"] for c in ("008888", "017437")] == [5, 10]


def test_official_same_version_only_and_conflicting_overlap_blocks(monkeypatch):
    days = sessions()
    available = {"_observations": {"official_benchmark": dict(dates=days[:-38],
                 levels=digest([[d, "1"] for d in days[:-38]]))}}
    session = SimpleNamespace(execute=lambda *args: SimpleNamespace(mappings=lambda: SimpleNamespace(
        first=lambda: grant("008888", "official_benchmark"))))
    values = ["1"] * 726

    def lookup(*args):
        raw = json.dumps(dict(ShowData=days, JiZhunName=values)).encode()
        return raw, dict(received_at=AT.isoformat(), sha256=sha256(raw).hexdigest(), byte_count=len(raw))

    monkeypatch.setattr(access, "now", lambda: NOW)
    monkeypatch.setattr(access, "lookup_original", lookup)
    values[0] = "2"
    args = session, scope("008888"), "official_benchmark", days, AT, available
    assert access._existing(*args)["status"] == "CONFLICT" and "official_benchmark" not in available
    values[0] = "1"
    assert access._existing(*args)["dates"] == 726 and available["official_benchmark"] == days


def test_partial_scores_readback_and_weight_sum():
    for code in sorted(rating.CODES):
        result = rating._compute(code, rating._example(code))
        assert sum(int(v) for k, v in result["coverage"].items() if k.endswith("_pct")) == 100
        assert rating.check_readback(result, None)["state"] == "WAITING_READBACK"


def test_precise_missing_levels_only_late_is_not_accepted(monkeypatch, tmp_path):
    requested = []

    class Sources:
        def __init__(self, *args, **kwargs):
            pass

        def rating_level(self, code, symbol, day, *, cutoff, acquire):
            requested.append((code, symbol, day, cutoff, acquire))
            raise access.Unavailable("LATE")

    monkeypatch.setattr(database, "get_engine", lambda: SimpleNamespace(connect=nullcontext))
    monkeypatch.setattr(domestic, "ReadySources", Sources)
    inputs = dict(month_end=END, sessions=sessions(),
                  available=dict(manager_history=True, equity_index=["2026-11-27"]))
    result = stage.maintain(scope("002112"), options=inputs, directory=tmp_path, budget=lambda: None, clock=lambda: NOW)
    assert requested == [("002112", "000171.SH", END, AT.isoformat(), True)]
    assert result["checks"]["equity_index"] == [dict(day=END, status="LATE")]
    assert result["missing_dates"]["bond_index"] == 2 and not result["frozen_changed"]


def test_no_overseas_score_still_reviews_tenure_without_inferring_month_end(tmp_path, isolated_pages):
    calls, _ = isolated_pages
    result = stage.maintain(scope("017437"), options=dict(sessions=[END]), directory=tmp_path,
                            budget=lambda: None, clock=lambda: NOW)
    assert calls == [("fund_manager", "017437.OF")]
    assert result["checks"]["manager_history"]["status"] == "WRONG_SHARE"
    assert result["status"] == "REVIEW_REQUIRED" and not result["rating_published"]


def test_dividend_control_does_not_backdate_current_grant():
    from app.services.fund_f03_nav import Snapshot

    grant = SimpleNamespace(verified=AT, apis={"fund_div"})
    snapshot = Snapshot("002112.OF", {source.TS: grant}, {}, [], (), None)
    checked = SimpleNamespace(status="SUCCEEDED", dividends_verified_at=AT - timedelta(days=1))
    _, values = account._coverage(snapshot, checked, AT, AT.date().replace(month=11, day=30), [AT.date()])
    assert "dividend" not in values
