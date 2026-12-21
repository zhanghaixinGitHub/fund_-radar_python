"""008888 只用小型合成记录验证，测试不访问应用数据、授权或外部来源。"""

import json
from contextlib import nullcontext
from datetime import date, timedelta
from decimal import Decimal
from types import SimpleNamespace

import pytest
from app.services import fund_008888_history as h
from app.services.direction_1d_protocol import digest
from app.services.fund_evidence_index import Scope
from app.services.fund_f03_nav_source import Grant, SourceIssue

AT = h.OBSERVATION
GRANT = Grant(h.TS, frozenset(("fund_nav", "fund_div")), AT - timedelta(days=1), 200, 365, digest("test"))
CODE = "012630"


def point(day, *, unit="1", accumulated="1", ann=None):
    return SimpleNamespace(nav_date=date.fromisoformat(day), unit_nav=Decimal(unit), adjusted_nav=Decimal(accumulated),
                           accumulated_nav=Decimal(accumulated), accumulated_dividend=None,
                           ann_date=date.fromisoformat(ann or day))


@pytest.fixture
def proof(monkeypatch, tmp_path):
    monkeypatch.setattr(h, "owner_id", lambda: "isolated")
    monkeypatch.setattr(h, "SEAL", tmp_path / "proof.json")
    h.SEAL.touch()
    page = dict(received_at=(AT + timedelta(seconds=63)).isoformat(), receipt=digest("page"))
    stored = dict(binding=h._binding(GRANT), checked_at=(AT + timedelta(minutes=7)).isoformat(),
                  pages={CODE + "/fund_nav": dict(page)})
    monkeypatch.setattr(h, "read", lambda path: stored)
    monkeypatch.setattr(h, "_read_page", lambda *args: ({}, page))
    return stored


@pytest.mark.parametrize("seconds", [0, 62, 63, 180, 419])
def test_needs_actual_receipt_and_final_verification(proof, seconds):
    with pytest.raises(SourceIssue, match="AFTER_CUTOFF"):
        h._read_back(GRANT, CODE, "fund_nav", AT + timedelta(seconds=seconds))
    _, info = h._read_back(GRANT, CODE, "fund_nav", AT + timedelta(minutes=7))
    assert info["checked_at"] == proof["checked_at"]


def test_wrong_grant_owner_or_page_cannot_replay(proof, monkeypatch):
    cutoff = AT + timedelta(minutes=9)
    with pytest.raises(SourceIssue, match="NO_PERMISSION"):
        h._read_back(None, CODE, "fund_nav", cutoff)
    other = Grant(h.TS, GRANT.apis, GRANT.verified, 200, 365, digest("changed"))
    with pytest.raises(SourceIssue, match="GRANT_OR_SCOPE_CHANGED"):
        h._read_back(other, CODE, "fund_nav", cutoff)
    proof["pages"][CODE + "/fund_nav"]["receipt"] = digest("different")
    with pytest.raises(SourceIssue, match="RECEIPT_CHANGED"):
        h._read_back(GRANT, CODE, "fund_nav", cutoff)
    monkeypatch.setattr(h, "owner_id", lambda: "someone-else")
    with pytest.raises(SourceIssue, match="GRANT_OR_SCOPE_CHANGED"):
        h._read_back(GRANT, CODE, "fund_nav", cutoff)


def test_current_announcements_require_the_next_local_day():
    same = point("2026-12-17")
    assert not h._visible(same, AT)
    assert not h._visible(same, AT.replace(hour=23, minute=59))
    assert h._visible(same, AT + timedelta(hours=4))
    assert not h._visible(point("2026-12-17", ann="2026-12-16"), AT + timedelta(days=1))
    same.ann_date = None
    assert not h._visible(same, AT + timedelta(days=1))


def test_no_more_requests_on_grant_change_or_exhaustion(monkeypatch):
    fake = object.__new__(h._Fetch)
    fake.requests, fake.until, fake.engine = 8, h.monotonic() + 10, None

    def client(api, params, *, rate, before_request):
        before_request()
        pytest.fail("不得触发额外请求")

    fake.client = SimpleNamespace(read_market_page=client)
    with pytest.raises(SourceIssue, match="REQUEST_LIMIT"):
        fake(GRANT, "fund_div", {})
    fake.requests = 0
    monkeypatch.setattr(h, "_current_grant", lambda *args: False)
    with pytest.raises(SourceIssue, match="GRANT_CHANGED"):
        fake(GRANT, "fund_nav", {})
    assert fake.requests == 0


def test_no_borrowing_or_empty_assumptions(monkeypatch):
    days = ["2026-06-30", "2026-07-01"]
    points = {d: point(d) for d in days}
    values = {"fund_nav": points, "fund_div": ((), 0)}
    monkeypatch.setattr(h, "_read_back", lambda grant, code, api, cutoff: (values[api], {}))

    def collect(report):
        return h._one(CODE, GRANT, AT, days, {}, {}, report)

    summary, nav, valid, _ = collect(None)
    assert nav == days and not valid and not summary["dividend"]["zero_inferred"]
    report = {"through": days[0]}
    summary, _, valid, _ = collect(report)
    assert valid == days[:1] and summary["dividend"]["first_unresolved"] == days[1]
    assert summary["dividend"]["status"] == "EMPTY_UNRESOLVED"
    values["fund_div"] = ((SimpleNamespace(process_status="实施"),), 1)
    assert collect(report)[2] == []
    values["fund_div"] = ((), 0)
    points[days[0]].accumulated_dividend = Decimal("0.10")
    assert collect(report)[2] == []


def test_monthly_reports_are_share_period_and_statement_specific():
    title = "样本基金2026年中期报告"
    text = title + "012630报告期自2026年1月1日起至6月30日止。利润分配情况本基金本报告期内未进行利润分配。"
    h._period_text(text, CODE, title, "2026")
    for changed in (text.replace("012630", "012970"), text.replace("6月30日", "7月31日"),
                    text.replace("未进行", "已进行"), text.replace("本基金本报告期内", "基金持有的公司")):
        with pytest.raises(ValueError):
            h._period_text(changed, CODE, title, "2026")


def test_split_needs_the_registration_boundary_and_full_chain():
    table = {"2026-07-03": point("2026-07-03"), "2026-07-06": point("2026-07-06", accumulated="2")}
    assert h._split(table)
    table["2026-07-07"] = point("2026-07-07", accumulated="2.0001")
    assert not h._split(table)
    assert not h._split({})


def test_current_observation_does_not_overwrite_a_correction():
    d1, d2, d3 = "2026-11-26", "2026-11-27", "2026-11-30"
    rows = {k: point(k) for k in (d1, d2, d3)}
    assert h._compare(rows, {d1: (1, 2)}, {d2: (2, 1)}, list(rows), AT) == ([d3], [d1, d2])


@pytest.mark.parametrize("problem", ["share", "outside", "duplicate", "negative"])
def test_nav_fields_and_duplicate_checks(monkeypatch, problem):
    item = dict(ts_code="012630.OF", ann_date="20261130", nav_date="20261130", unit_nav="1", accum_nav="1")
    if problem == "share":
        item["ts_code"] = "008888.OF"
    if problem == "outside":
        item["nav_date"] = "20210101"
    if problem == "negative":
        item["unit_nav"] = "-1"
    monkeypatch.setattr(h, "_ts_rows", lambda *args, **kw: [item] * (2 if problem == "duplicate" else 1))
    with pytest.raises(SourceIssue):
        h._nav(None, "012630.OF")


def test_consumers_require_the_correct_owner_month_and_cutoff(monkeypatch):
    cutoff = AT + timedelta(minutes=10)
    monkeypatch.setattr(h, "now", lambda: cutoff)
    monkeypatch.setattr(h, "owner_id", lambda: "owner")
    monkeypatch.setattr(h, "_calendar", lambda: [h.AS_OF])
    monkeypatch.setattr(h, "_evaluate", lambda *args, **kwargs: pytest.fail("不得调用读回"))
    scoped = Scope(digest("owner"), h.CODE, "b", cutoff.isoformat())
    wrong = Scope(digest("someone"), h.CODE, "b", cutoff.isoformat())
    for scope, due, days in [(wrong, cutoff, [h.AS_OF]), (scoped, cutoff, ["2026-12-31"]),
                             (scoped, AT, [h.AS_OF]), (scoped, cutoff + timedelta(days=1), [h.AS_OF])]:
        available = {}
        h.apply_existing(None, scope, due, days, available)
        assert not available


def test_automatic_reuse_needs_distinct_use_and_retention():
    owner = digest("controlled")
    terms = dict(owner_hash=owner, use="AUTHORIZED_RESEARCH_REPLAY", store_original=True, recheck=True,
                 valid_from=(AT - timedelta(days=8)).isoformat(), expires_at=(AT + timedelta(days=8)).isoformat(),
                 period_from=h.START, period_through=h.AS_OF,
                 permissions=[dict(fund_code=h.CODE, purpose="RATING", resource="REPORT_BODY", entity="fund:" + CODE,
                                   market="CN", field="dividend:" + CODE, basis="PROFIT_DISTRIBUTION")])
    row = dict(enabled=True, authorized_api_names=["REPORT_BODY"], rate_limit_per_minute=1, retention_days=365,
               authorization_verified_at=AT - timedelta(days=9), license_scope=json.dumps(terms))

    def verify(registry, field="dividend:" + CODE, age=2):
        return h._permission(registry, owner, field, CODE, "REPORT_BODY", "PROFIT_DISTRIBUTION", h.START, h.AS_OF,
                             (AT - timedelta(days=age)).isoformat(), AT, AT)

    assert verify(row)
    assert not verify(None) and not verify(row, field="dividend:012970")
    assert not verify(row, age=10) and not verify(row, age=-1)
    assert not verify(dict(row, retention_days=2)) and not verify(dict(row, enabled=False))
    for change in (dict(owner_hash=digest("other")), dict(recheck=False), dict(expires_at=AT.isoformat()),
                   dict(period_from="2024-01-01"), dict(store_original=False)):
        assert not verify(dict(row, license_scope=json.dumps({**terms, **change})))


def test_held_days_require_the_same_frozen_nav_version_and_dossier():
    field = "nav:" + CODE
    checks = dict(history={CODE: dict(old_nav_version=digest(["frozen"]))}, grants=dict(version="v"),
                  fees=dict(status="MONTHLY_TERMS_CHECKED", permitted_fields=[]), blockers=[])
    for reason, version, expected in (("HISTORICAL_GRANT_PENDING", "frozen", True),
                                      ("HISTORICAL_GRANT_PENDING", "changed", False),
                                      ("DOSSIER_BINDING_PENDING", "frozen", False)):
        held = dict(dates=[h.AS_OF], originals=[version], reason=reason)
        available = {"_observations": {field: held}}
        h._merge(available, {field: ([h.AS_OF], [])}, checks)
        assert (field in available) == expected
        assert (field in available["_observations"]) != expected
        assert not set(h.FEES).intersection(available)
        assert "contract" not in available and "cash_rate" not in available


def test_no_implicit_fee_or_report_rights():
    rights = ({}, digest("owner"), AT, AT)
    fee = dict(status="MONTHLY_TERMS_CHECKED", received_at=AT.isoformat(),
               supporting="s", catalog="c", quarterly="q")
    inputs = dict(sources={k: dict(acquired_at=AT.isoformat(), format="json") for k in ("s", "c", "q")})
    assert h._fee_permissions(rights, inputs, fee) == []
    assert not h._can_reuse(rights, inputs, CODE, {"through": h.AS_OF, "sources": ["s"]})


def test_existing_seal_does_not_trigger_transport(monkeypatch, tmp_path):
    from app.services import prediction_trial_v2

    proof = tmp_path / "seal.json"
    proof.touch()
    monkeypatch.setattr(h, "SEAL", proof)
    monkeypatch.setattr(h, "ROOT", tmp_path)
    monkeypatch.setattr(h, "now", lambda: AT + timedelta(minutes=10))
    monkeypatch.setattr(h, "get_engine", lambda: object())
    monkeypatch.setattr(h, "_session", lambda _: nullcontext(object()))
    monkeypatch.setattr(h, "_grant_info", lambda _: GRANT)
    monkeypatch.setattr(h, "_inputs", lambda _: {"r5_inputs": {}})
    monkeypatch.setattr(h, "_old", lambda *args: {})
    monkeypatch.setattr(h, "_calendar", lambda: [])
    monkeypatch.setattr(h, "_seal", lambda *args: AT.isoformat())
    monkeypatch.setattr(h, "_Fetch", lambda *args: pytest.fail("已有回执不得重新调用供应商"))
    monkeypatch.setattr(prediction_trial_v2, "storage_check", lambda _: None)
    assert h.acquire()["requests"] == 0


@pytest.fixture
def replay(monkeypatch):
    from app.services.fund_f03_rating import plan_rating

    due = AT + timedelta(minutes=22)
    owner = "controlled"
    scope = Scope(digest(owner), h.CODE, "preflight", due.isoformat())
    dates = [h.START, "2026-06-30", "2026-07-01", h.AS_OF]
    field = "dividend:" + CODE
    receipt = dict(status="EMPTY_UNRESOLVED", receipt=digest("version"), covered_by_reports=2,
                   replay_permitted=False, corroboration=dict(version=digest("reports"), through="2026-06-30"))
    checks = dict(history={CODE: dict(dividend=receipt)}, grants=dict(version=GRANT.fingerprint),
                  fees=dict(status="MONTHLY_TERMS_CHECKED", permitted_fields=[]), blockers=[])
    monkeypatch.setattr(h, "_calendar", lambda: dates)
    available = {}
    h._merge(available, {field: ([], [])}, checks)
    options = dict(sessions=dates, month_end=h.AS_OF, available=available, peers=[CODE])
    plan = plan_rating(h.CODE, due.date(), **options)
    monkeypatch.setattr(h, "owner_id", lambda: owner)
    monkeypatch.setattr(h, "_inputs", lambda _: {})
    monkeypatch.setattr(h, "_session", lambda _: nullcontext(object()))
    monkeypatch.setattr(h, "get_engine", lambda: object())
    monkeypatch.setattr(h, "_grant_info", lambda _: GRANT)
    monkeypatch.setattr(h, "_read_back", lambda *args: (
        ((), 0), dict(receipt=digest("version"), received_at=AT.isoformat(), checked_at=due.isoformat())))
    return scope, due, plan, field, options


def test_typed_report_corroboration_is_not_accepted_daily_data(replay):
    _, _, plan, field, options = replay
    observed = options["available"]["_observations"][field]
    assert observed["kind"] == "REPORT_CORROBORATION" and not observed["event_coverage"]
    assert field not in options["available"] and field in plan["missing"] and not plan["ready"]
    assert plan["missing_dates"][field] == ["2026-07-01", h.AS_OF]
    assert plan["maintenance"]["held"][field]["count"] == 2
    assert plan["maintenance"]["checks"]["fund_history"]["checked_dates"][field] == 0


@pytest.mark.parametrize("reason", ["month", "grant", "version", "receipt", "report", "other_scope", "other_fund"])
def test_expired_or_revised_evidence_reopens_check(monkeypatch, replay, reason):
    scope, due, plan, field, _ = replay
    assert h.reuse_empty(scope, due, plan, field, clock=lambda: due)["reused"]
    current = due
    if reason == "month":
        current = h.NEXT_MONTH
    elif reason == "grant":
        monkeypatch.setattr(h, "_grant_info", lambda _: None)
    elif reason == "version":
        def changed(_):
            raise ValueError("Dossier changed")

        monkeypatch.setattr(h, "_inputs", changed)
    elif reason == "receipt":
        monkeypatch.setattr(h, "_read_back", lambda *args: (((), 0), {"receipt": digest("changed")}))
    elif reason == "report":
        plan["maintenance"]["held"][field]["version"] = digest("changed")
    elif reason == "other_scope":
        scope = Scope(digest("another"), h.CODE, "preflight", due.isoformat())
    else:
        field = "dividend:012970"
    assert h.reuse_empty(scope, due, plan, field, clock=lambda: current) is None


def test_monthly_maintenance_reuses_only_matching_peer_and_never_accepts_empty(monkeypatch, replay, tmp_path):
    from app.services import fund_stage4_rating as stage
    from app.services import fund_stage4_rating_pages as pages

    scope, due, _, field, options = replay
    calls = []

    def collect(root, cutoff, plan, tasks, budget, clock):
        calls.extend(tasks)
        return {}

    monkeypatch.setattr(pages, "collect", collect)
    args = dict(options=options, directory=tmp_path, budget=lambda: None, clock=lambda: due)
    result = stage.maintain(scope, **args)
    check = result["checks"][field]
    assert not calls and check["reused"] and not check["accepted"] and not check["zero_inferred"]
    assert result["status"] == "REVIEW_REQUIRED" and result["missing_dates"][field] == 2
    options["available"]["_rating_checks"]["fund_history"]["grant"] = "changed"
    stage.maintain(scope, **args)
    assert calls == [(field, "fund_div", CODE)]


@pytest.mark.parametrize("events", [(), (object(),)])
def test_simulation_watermark_does_not_certify_three_years_on_new_batches(events):
    from app.services.fund_f03_nav import Snapshot
    from app.services.fund_ready_account_rating import _coverage

    next_cutoff = AT + timedelta(hours=4)
    end = date.fromisoformat(h.AS_OF)
    watermark = SimpleNamespace(status="SUCCEEDED", dividends_verified_at=AT)
    snapshot = Snapshot("008888.OF", {h.TS: GRANT}, {}, [], events, None)
    days, current = _coverage(snapshot, watermark, next_cutoff, end, [end])
    assert days == [h.AS_OF] and current == {"nav": []}
    assert _coverage(snapshot, watermark, AT, end, [end])[1]["dividend"] == days
    snapshot.symbol = "017437.OF"
    assert _coverage(snapshot, watermark, next_cutoff, end, [end])[1]["dividend"] == days
