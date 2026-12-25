"""小样本验证预取、批次接入、分红、公告尾页和验收。全程不发真实请求。"""

import json
from contextlib import nullcontext
from datetime import datetime
from hashlib import sha256
from types import SimpleNamespace

import pytest
from app.commands import fund_stage4_maintain as command
from app.services import fund_f03_nav as nav
from app.services import fund_f03_nav_source as source
from app.services import fund_ready_notices as notices
from app.services import fund_stage4_notices as joint
from app.services import fund_stage4_rating as rating
from app.services import fund_stage4_runtime as stage4
from app.services import fund_stage4_treasury as treasury
from app.services.direction_1d_protocol import ZONE, digest
from app.services.fund_evidence_index import Scope
from app.services.fund_exposure_common import read
from app.services.fund_ready_runtime import ReadyPreparation


def instant(day, hour):
    return datetime.fromisoformat(day + "T" + hour + ":00+08:00")


@pytest.mark.parametrize(
    "day,hour,region,period",
    [
        ("2026-12-17", "16:59", None, None),
        ("2026-12-17", "17:00", "CN", "2026-12-17"),
        ("2026-12-18", "00:29", "CN", "2026-12-17"),
        ("2026-12-18", "00:30", None, None),
        ("2026-12-18", "04:59", None, None),
        ("2026-12-18", "05:00", "US", "2026-12-17"),
        ("2026-12-18", "06:59", "US", "2026-12-17"),
        ("2026-12-18", "07:00", None, None),
        ("2026-12-19", "00:05", "CN", "2026-12-18"),
        ("2026-12-20", "05:30", None, None),
        ("2026-12-19", "17:00", None, None),
        ("2026-06-11", "04:00", "US", "2026-06-10"),
        ("2026-11-27", "05:50", None, None),
        ("2026-11-28", "02:00", "US", "2026-11-27"),
    ],
)
def test_current_window_never_calls_provider_in_preview(monkeypatch, day, hour, region, period):
    at = instant(day, hour)
    monkeypatch.setattr(command, "_bound_owner", lambda: pytest.fail("read owner"))
    row = command.run(clock=lambda: at)
    assert (row.get("region"), row.get("period"), row["requests"]) == (region, period, 0)
    if not region:
        assert command.run(collect=True, clock=lambda: at) == row


@pytest.mark.parametrize("held,changed", [(False, False), (True, False), (True, True)])
def test_treasury_window_owner_and_positive_share(monkeypatch, held, changed):
    at = instant("2026-12-18", "06:59")
    monkeypatch.setattr(command, "storage_check", lambda *_: None)
    monkeypatch.setattr(command, "_bound_owner", lambda: "user")
    current = {"017437": {"shares": 1}} if held else {}
    monkeypatch.setattr(command, "_holdings", lambda owner, code: dict(current))
    seen = []

    def handle(scope, *, budget, clock):
        assert scope.owner_hash == digest("user") and scope.cutoff.endswith("T07:00:00+08:00")
        seen.append(scope.fund_code)
        budget()
        if changed:
            current.clear()
        return {"status": "REUSED"}

    monkeypatch.setattr(command, "_treasury", handle)
    if changed:
        with pytest.raises(ValueError, match="POSITION_CHANGED"):
            command.run(collect=True, clock=lambda: at)
    else:
        value = command.run(collect=True, clock=lambda: at)
        assert value["status"] == ("REUSED" if held else "NO_POSITIVE_POSITION")
        assert seen == (["017437"] if held else [])


def test_shared_entry_delegates_current_day_without_forcing_codes(monkeypatch):
    from app.commands import fund_ready_sources as cn

    monkeypatch.setattr(command, "storage_check", lambda *_: None)

    def collect(*, at, period, budget, clock):
        budget()
        assert period == "2026-12-17" and clock() == at
        return {"items": [1, 2, 3, 4], "status": "OBSERVED"}

    monkeypatch.setattr(cn, "prefetch_held", collect)
    row = command.run(collect=True, clock=lambda: instant("2026-12-18", "00:11"))
    assert len(row["items"]) == 4


def service(code, tmp_path):
    cutoff = instant("2026-12-18", "07:00" if code == "017437" else "00:30")
    scope = Scope(digest("u"), code, "job", cutoff.isoformat())
    svc = object.__new__(ReadyPreparation)
    svc.directory = tmp_path
    svc.scope = scope
    svc.clock = lambda: instant("2026-12-18", "07:05")
    svc._options = {code: {}}
    svc.opened_scope = scope.keys()
    svc.readers = SimpleNamespace(positions=lambda scope: dict(positive=True, business_version=digest("position")))
    svc.guard = lambda: None
    svc.adapters = object()
    svc.nav_dates = ()
    svc.market = lambda *a, **kw: dict(scope=[code], information_cutoff=scope.cutoff, items=[dict(fund_code=code)])
    transactions = []
    svc.conn = SimpleNamespace(
        begin=lambda: nullcontext(SimpleNamespace(rollback=lambda: transactions.append("rollback")))
    )
    return svc, transactions


def rating_result(scope, **kwargs):
    return dict(
        status="REVIEW_REQUIRED",
        fund_code=scope.fund_code,
        plan_hash=digest("plan"),
        frozen_changed=False,
        rating_published=False,
    )


@pytest.mark.parametrize(
    "code,us_status", [("002112", None), ("008888", None), ("017437", "PENDING"), ("017437", "CAPTURED")]
)
def test_market_initialization_reads_back_scope_and_does_not_approve(monkeypatch, tmp_path, code, us_status):
    from app.services import fund_f03_preparation

    svc, tx = service(code, tmp_path)
    monkeypatch.setattr(fund_f03_preparation, "assert_daily_budget", lambda *_: None)
    monkeypatch.setattr(rating, "maintain", rating_result)

    def us(*args, **kwargs):
        assert code == "017437"
        return dict(fund_code=code, status=us_status, requests=0)

    monkeypatch.setattr(treasury, "maintain", us)
    result = svc.prepare_market([code], tmp_path)
    assert (us_status == "PENDING") == bool(tx)
    assert result == read(tmp_path / "simulation-market-refresh.json")
    assert not stage4.checked(svc.scope, result)["approved"]
    assert result == svc.prepare_market([code], tmp_path)
    for changed in (
        dict(result, scope=["009999"]),
        dict(result, maintenance=dict(result["maintenance"], approved=True)),
    ):
        with pytest.raises(ValueError):
            stage4.checked(svc.scope, changed)
    with pytest.raises(ValueError):
        stage4.checked(Scope(digest("v"), code, "job", svc.scope.cutoff), result)


def test_position_change_or_oversize_is_not_accepted(tmp_path, monkeypatch):
    svc, _ = service("002112", tmp_path)
    versions = iter(["a", "b"])
    svc.readers.positions = lambda _: dict(positive=True, business_version=next(versions))
    monkeypatch.setattr(rating, "maintain", rating_result)
    with pytest.raises(ValueError, match="POSITION"):
        stage4.maintain(svc, svc.market())
    svc, _ = service("008888", tmp_path)
    monkeypatch.setattr(rating, "maintain", lambda *a, **k: {"accidental_copy": "x" * 26000})
    with pytest.raises(ValueError, match="SIZE"):
        stage4.maintain(svc, svc.market())


def test_large_frozen_checks_are_read_back_without_enlarging_daily_record(tmp_path, monkeypatch):
    from app.services import fund_f03_preparation
    from app.services.fund_daily_quality_readback import _check_market_refresh
    from app.services.fund_exposure_common import save

    svc, _ = service("008888", tmp_path)
    monkeypatch.setattr(fund_f03_preparation, "assert_daily_budget", lambda *_: None)
    checks = {f"field{i}": {"status": "REVIEW_REQUIRED", "evidence": "x" * 980} for i in range(21)}
    svc._options["008888"] = {"available": {"_rating_checks": checks}}
    direct = {"status": "EMPTY_UNRESOLVED", "received": 0}
    worklist = {key: {"trigger": "AUTHORIZATION_OR_SOURCE_CHANGE", "retry_daily": False,
                      "input": "CHECK_SHARE_TERMS_AND_EFFECTIVE_DATE"} for key in checks}
    full = dict(rating_result(svc.scope), worklist=worklist, checks={**checks, "dividend": direct})
    # 12 月 20 日的边界情况：评分本身未超限，加上同轮身份、持仓和市场摘要才超限。
    assert len(stage4.canonical(full).encode()) < stage4.MAX_RECORD_BYTES
    monkeypatch.setattr(rating, "maintain", lambda *a, **k: full)
    monkeypatch.setattr(fund_f03_preparation, "scope_of", lambda _: svc.scope)
    svc.market = lambda *a, **k: dict(scope=["008888"], information_cutoff=svc.scope.cutoff,
                                      checked_at=svc.scope.cutoff, items=[dict(fund_code="008888", status="FAILED")])
    result = svc.prepare_market(["008888"], tmp_path)
    assert result == svc.prepare_market(["008888"], tmp_path)
    assert len(stage4.canonical(result["maintenance"]).encode()) < stage4.MAX_RECORD_BYTES
    short = result["maintenance"]["parts"]["rating"]
    assert short["checks"] == {"dividend": direct} and short["worklist"] == worklist
    assert short["checks_summary"]["field0"]["status"] == "REVIEW_REQUIRED"
    path = tmp_path / "rating-checks" / (short["checks_ref"] + ".json")
    assert read(path)["checks"] == checks
    state = dict(scheduled_market_refresh=result, checked_at=svc.scope.cutoff)
    assert not _check_market_refresh(tmp_path, state, "008888")["maintenance"]["approved"]
    save(path, {**read(path), "scope": digest("other")}, replace=True)
    with pytest.raises(ValueError, match="MAINTENANCE_CHECKS_CHANGED"):
        _check_market_refresh(tmp_path, state, "008888")
    with pytest.raises(ValueError, match="MAINTENANCE_CHECKS_CHANGED"):
        svc.prepare_market(["008888"], tmp_path)


def test_no_dividend_inference_or_watermark(monkeypatch):
    monkeypatch.setattr(nav, "fetch_dividends", lambda *_: ((), 0))
    state = nav.Snapshot("002112.OF", {}, {}, [], (), None)
    row, _, _ = nav._collect(state, SimpleNamespace(receipts=[]), [], [], "002112")
    assert row["dividend"]["status"] == "EMPTY_UNRESOLVED" and not row["dividends_verified_at"]


@pytest.mark.parametrize("revoked", [1, 2])
def test_tushare_transport_checks_request_and_result(revoked, historical_tushare):
    count = 0

    def allowed(grant, api):
        nonlocal count
        count += 1
        return count != revoked

    def provider(api, params, *, rate, before_request):
        before_request()
        return (b"ok", 200, datetime.now(ZONE))

    tx = source.Transport(lambda: None, verify_grant=allowed)
    tx.service = SimpleNamespace(read_market_page=provider)
    with pytest.raises(source.SourceIssue, match="GRANT_CHANGED"):
        tx(SimpleNamespace(source=source.TS, rate=30), "fund_nav", {})
    assert count == revoked


def issue_page(rows, total, n):
    args = dict(fundcode="002112", type=0, pageIndex=n, pageSize=100)
    src = dict(url=notices.CATALOG_URL, params=args, sha256=str(n), received_at="2026-12-18T00:40:00+08:00")
    return src, json.dumps(dict(ErrCode=0, TotalCount=total, PageIndex=n, Data=rows)).encode()


@pytest.mark.parametrize("case", ["tail", "missing_tail", "empty", "wrong_total", "wrong_fund"])
def test_terminal_catalog_page_is_bound_to_fund_and_window(tmp_path, monkeypatch, case):
    start, end = "2026-11-18", "2026-12-18"
    entries = [dict(ID=f"AN{i:018d}", FUNDCODE="002112", TITLE=f"title{i}", PUBLISHDATEDesc=start) for i in range(100)]
    if case == "empty":
        entries = []
    first, a = issue_page(entries, 101 if entries else 0, 1)
    last, b = issue_page(
        [dict(ID="AN000000000000000100", FUNDCODE="002112", TITLE="past", PUBLISHDATEDesc="2026-11-17")],
        99 if case == "wrong_total" else 101,
        2,
    )
    if case == "wrong_fund":
        last["params"]["fundcode"] = "008888"
    monkeypatch.setattr(notices, "read_source", lambda root, ref: a if ref == first else b)
    items = {
        e["ID"]: dict(entry=dict(id=e["ID"], published=start, title=e["TITLE"], catalog_source=first)) for e in entries
    }
    news = dict(
        started_at="2026-12-18T00:35:00+08:00",
        finished_at="2026-12-18T00:41:00+08:00",
        items=items,
        catalog_pages=[first] if case in ("missing_tail", "empty") else [first, last],
    )
    if case in {"tail", "empty"}:
        result, pages = notices._catalog(tmp_path, news, "002112", start, end)
        assert result == items and len(pages) == (1 if case == "empty" else 2)
    else:
        with pytest.raises(ValueError):
            notices._catalog(tmp_path, news, "002112", start, end)


@pytest.mark.parametrize("code", list(joint.REVIEWED))
def test_verified_joint_notice_never_grants_terms_and_changed_version_fails(monkeypatch, tmp_path, code):
    from app.services import fund_news_identity as identity

    article, manager, _, required, other = joint.REVIEWED[code]
    title = manager + "公告"
    raw = json.dumps(
        dict(
            success=1,
            data=dict(
                art_code=article, notice_title=title, notice_date="2026-12-15", notice_content=" ".join(required)
            ),
        )
    ).encode()
    version = sha256(raw).hexdigest()
    monkeypatch.setitem(joint.REVIEWED, code, (article, manager, version, required, other))
    monkeypatch.setattr(joint, "read_source", lambda *_: raw)
    monkeypatch.setattr(identity, "_catalog", lambda *_: True)
    src = dict(
        url=joint.BODY_URL,
        params=joint.announcement_params(article),
        sha256=version,
        received_at="2026-12-16T00:30:00+08:00",
    )
    cat = dict(
        url=joint.CATALOG_URL,
        sha256="1" * 64,
        params=dict(fundcode=code, pageIndex=1, pageSize=100, type=0),
        received_at="2026-12-18T00:34:00+08:00",
    )
    entry = dict(id=article, catalog_source=cat, title=title, published="2026-12-15")

    def run(company=manager):
        return joint.reviewed_scope(
            tmp_path,
            code,
            entry,
            src,
            profile=lambda _: dict(management_company_name=company, content_hash="registered"),
            clock=lambda: instant("2026-12-18", "00:45"),
        )

    proof = run()
    assert proof["affects_c"] is None and not proof["terms_verified"]
    if other:
        assert proof["other_share"] == other and not proof["other_share_terms_apply_to_c"]
    else:
        assert proof["conditional_securities"] == ["00853", "02172", "02252"]
    assert run("另一家公司") is None
    cat["received_at"] = "2026-12-16T00:31:00+08:00"
    assert run() is None
    cat["received_at"] = "2026-12-18T00:34:00+08:00"
    src["sha256"] = "0" * 64
    assert run() is None


def test_quality_requires_matching_maintenance_on_resume(tmp_path, monkeypatch):
    from app.services import fund_daily_quality_readback as quality
    from app.services import fund_f03_preparation

    svc, _ = service("002112", tmp_path)
    monkeypatch.setattr(rating, "maintain", rating_result)
    monkeypatch.setattr(fund_f03_preparation, "scope_of", lambda _: svc.scope)
    market = svc.market()
    market["maintenance"] = stage4.maintain(svc, market)
    state = dict(scheduled_market_refresh=market, research_runtime={"version": "READY_V1"})
    receipt = {"refresh": {"maintenance": stage4.checked(svc.scope, market)}}
    assert quality._maintenance_passed(state, receipt)
    assert quality._maintenance_passed({}, {"refresh": {}})
    assert not quality._maintenance_passed(state, {"refresh": {}})
    market["maintenance"]["parts"]["rating"]["rating_published"] = True
    assert not quality._maintenance_passed(state, receipt)


def test_duplicate_factor_cannot_hide_opposing_evidence():
    from app.commands.fund_daily_f03_review import cases, packet
    from app.services.fund_f03_impact import review_period

    row = cases()[0]["analysis"]["review"]
    assert review_period(packet(), row)["official"]
    row["factors"].append(dict(row["factors"][0], role="SUPPORT_UP"))
    with pytest.raises(ValueError, match="DUPLICATE_FACTOR"):
        review_period(packet(), row)
