"""从账户、日历、登记原件和新取得的目录开始。整轮只写本次 008888 演练目录。"""

from datetime import datetime, timedelta
from pathlib import Path
from time import monotonic
from types import SimpleNamespace
from uuid import UUID

from app.db.session import get_engine
from app.repositories.direction_1d import profiles
from app.services import fund_008888_auto_receipts as auto
from app.services import fund_008888_formal_rating as monthly
from app.services import fund_008888_local as local
from app.services import fund_daily_discovery as discovery
from app.services import fund_stage4_runtime as stage
from app.services.direction_1d_protocol import canonical, digest
from app.services.fund_008888_daily_scope import CODE, trading_day
from app.services.fund_008888_quotes import ChipQuotes
from app.services.fund_008888_round_inputs import current_account
from app.services.fund_008888_round_prepare import LIMIT, _startup_sizes, cutoff_for
from app.services.fund_008888_round_rating import _render
from app.services.fund_008888_sandbox_identity import bound, folder, require
from app.services.fund_008888_sandbox_prepare_nav import refresh as refresh_nav
from app.services.fund_008888_supplement_review import progress
from app.services.fund_daily_commander import publish_material_rows
from app.services.fund_daily_profiles import save_profiles
from app.services.fund_daily_quality import check_ledger
from app.services.fund_daily_scope import select_single_holding
from app.services.fund_daily_supplements import DailySupplements, task_key
from app.services.fund_exposure_common import now, read, save
from app.services.fund_f03_preparation import scope_of
from app.services.fund_f03_rating import calculate_rating, plan_rating
from app.services.fund_rating_reviewed_snapshot import archive_root
from app.services.fund_ready_account import _holdings
from app.services.fund_ready_account_rating import dossier
from app.services.fund_ready_index_precision import owner_id
from app.services.fund_ready_runtime import ReadyPreparation
from app.services.fund_ready_sources_receipts import DEFAULT_DIRECTORY, Proofs
from app.services.prediction_window_v2 import window
from app.services.simulation_recovery import check_storage


def _start(batch, day, job_id, started):
    from app.services.fund_008888_auto_index import QUOTE_POLICY

    require(batch == folder(day, batch.parent.name) / "batch" and batch.resolve() == batch, "PATH")
    require(str(UUID(job_id)) == job_id and UUID(job_id).version == 4, "JOB")
    cutoff = cutoff_for(day)
    require(cutoff <= started and started.date() == cutoff.date(), "DAY")
    planning = window(cutoff)
    if batch.parent.exists():
        marker = batch.parent / "start.json"
        require(list(batch.parent.iterdir()) == [marker] and marker.resolve() == marker, "DIRECTORY_USED")
        launch = read(marker)
        require(launch["trial"] == batch.parent.name and launch["day"] == day and launch["job_id"] == job_id
                and launch["fund_code"] == CODE and launch["formal"] is False and launch["window"] == planning
                and cutoff <= datetime.fromisoformat(launch["started_at"]) <= started, "START")
    owner = owner_id()
    selection = select_single_holding(CODE, _holdings(owner, CODE))
    require(selection["ranked"] == [{"fund_code": CODE}], "HOLDING")
    state = dict(sandbox_008888="FRESH_V1", sandbox_only=True, formal=False, published=False, quote_policy=QUOTE_POLICY,
                 announcement_history="OWNER_ORIGINALS_V1",
                 workflow_version="HOLDINGS_END_TO_END_V1", owner_user_id=owner, scope=[CODE],
                 scope_hash=digest([CODE]), scope_selection=selection, window=planning,
                 status="CHECKING", supplement_run_id=job_id, checklist_day=day, funds={},
                 created_at=started.isoformat(), checked_at=started.isoformat())
    require(scope_of(state).cutoff == cutoff.isoformat(), "CUTOFF")
    batch.mkdir(parents=True, exist_ok=False)
    save(batch / "run.json", state, share_materials=False)
    return bound(batch, state), cutoff


def fresh_rating(batch, scope, cutoff, options, *, verify=False):
    """按真实公式复算同月输入。旧日批发布、评分和使用回执都不充当本次核对依据。"""
    require(scope_of(bound(batch)).keys() == scope.keys() and scope.cutoff == cutoff.isoformat(), "RATING_SCOPE")
    ref, record = dossier(CODE, cutoff)
    require(record and ref and ref == options.get("dossier_ref") and record["raw_input_id"] == ref["sha256"]
            and record["as_of"] == options["month_end"]
            and datetime.fromisoformat(record["bundle"]["verified_at"]) <= cutoff, "RATING_INPUT")
    plan = plan_rating(CODE, cutoff.date(), **{k: v for k, v in options.items() if k != "dossier_ref"})
    result = calculate_rating(CODE, cutoff.date(), record["bundle"], frozen_at=cutoff, root=archive_root())
    summary = _render(scope, cutoff, plan, result, None)
    public = result["public"]
    path = batch / "rating-public.json"
    if not verify:
        save(path, public, share_materials=False)
    require(path.resolve() == path and read(path) == public, "RATING_READBACK")
    return dict(summary, read_back=True), public


def _prepare(batch, state, cutoff, guard):
    scope = scope_of(state)
    guard()
    with get_engine().connect() as conn:
        records = save_profiles(batch, profiles(conn, [CODE]), window=state["window"])
    require(records == read(batch / "fund-profiles.json") and set(records) == {CODE}
            and records[CODE]["market_portfolio"]["share"] == "C"
            and records[CODE]["market_portfolio"]["basis"] == "DISCLOSED_ONLY", "PROFILE")
    service = ReadyPreparation(batch)
    service.source_factory = None
    service.opened_scope, service.guard = scope.keys(), guard
    service.adapters = SimpleNamespace(chip=ChipQuotes(SimpleNamespace(
        proofs=Proofs(DEFAULT_DIRECTORY), conn=None, clock=now)))
    require(service.readers.positions(scope)["positive"] is True, "POSITION")
    service.bind(state)
    refresh = refresh_nav(batch, service, cutoff)
    refresh["maintenance"] = service.maintain_sources(refresh)
    guard()
    save(batch / "simulation-market-refresh.json", refresh, share_materials=False)
    require(refresh == read(batch / "simulation-market-refresh.json") and refresh["formal"] is False
            and stage.checked(scope, refresh, directory=batch)["approved"] is False, "MARKET")
    state["scheduled_market_refresh"] = refresh
    save(batch / "run.json", state, replace=True, share_materials=False)
    rating, public = fresh_rating(batch, scope, cutoff, service._options[CODE])
    supplements = DailySupplements(batch, state, records, preparation=service)
    require(not supplements.previous and not supplements.tasks, "NEW_LEDGER")
    supplements.prepare(state)
    return service, records[CODE], rating, public


def _ledger(batch, state, service, public, deadline):
    catalog = read(batch / "supplement-catalog.json")
    tasks = catalog["tasks"]
    require(catalog["job_id"] == state["supplement_run_id"] and catalog["window"] == state["window"]
            and len({t["field"] for t in tasks if t["field"].startswith("CLOSE:")}) == 14, "CATALOG")
    seeded = monthly.initialize(batch, state, service, tasks, {}, deadline=deadline)
    require(set(seeded) == {task_key(t) for t in tasks if t["field"] in monthly.FIELDS}
            and len(seeded) == len(monthly.FIELDS), "MONTHLY")
    rows = {task_key(t): seeded.get(task_key(t)) or dict(
        fund_code=CODE, field=t["field"], required_date=t.get("required_date"), status=auto.WAIT,
        attempted_at="", attempted_source="尚未派工取件", summary="本轮尚未逐项执行。",
        next_source=t.get("next_source") or "按固定清单取证",
        evidence_ref=str(batch / "supplement-funds" / (CODE + ".json"))) for t in tasks}
    state.update(status="READY_FOR_DISPATCH", current_fund_code=None)
    publish_material_rows(batch, state, catalog, list(rows.values()), preserve_status=True)
    bound(batch, state)
    checked = monthly.audit(batch, state, list(seeded.values()), rating=public)
    require(checked["remaining"] == len(state["f03_preparation"]["missing"]), "SCORE_DEPENDENCIES")
    return catalog, rows, checked


def _sign(batch, state, catalog, previous, deadline, guard):
    from app.services.fund_008888_sandbox_trade import readback_if_staged, stage_if_available

    guard()
    bound(batch, state)
    require(not state.get(auto.MARKER) and all(r["status"] == auto.WAIT for r in previous.values()
                                               if r["field"] not in monthly.FIELDS), "UNSIGNED")
    observed = discovery.collect(batch, state, check_budget=lambda *_: guard())
    require(observed and observed["identity"]["job_id"] == state["supplement_run_id"]
            and observed["evidence_eligible"] is False and observed["shared_cache_hits"] == 0, "DISCOVERY")
    additions = auto.stage(batch, state, catalog["tasks"], previous, source=batch,
                           guard=guard, clock=now, deadline=deadline, formal_quotes=True)
    guard()
    rows = stage_if_available(batch, state, list((previous | additions).values()), guard=guard)
    guard()
    publish_material_rows(batch, state, catalog, rows, preserve_status=True)
    bound(batch, state)
    require(read(batch / "source-rechecks.json")["items"] == rows
            and read(batch / "supplement-funds" / f"{CODE}.json")["items"] == rows, "LEDGER")
    readback_if_staged(batch, state, rows)
    return rows, len(additions)


def _audit(batch, state, profile, public, cutoff, rows, added):
    # 阶段性签收可以含缺件。此时只读回原清单并保留未通过状态，交给与正式任务相同的
    # _freeze 在审阅前拦截。禁止提前以独立报告的检查结果替代主清单。
    missing = [r["field"] for r in rows if r["field"].startswith("CLOSE:") and not r.get("evidence_index_ref")]
    if missing:
        counts = auto.audit(batch, state, rows)
        require(counts == auto.summary(rows), "RECEIPTS")
        return dict(counts=counts, added=added, fields={r["field"]: r["status"] for r in rows},
                    critical_pending=missing, work=progress(rows), checks_passed=False, published=False)
    checks = check_ledger(batch, state, CODE, cutoff, {"ratings": {"readback": [public]}},
                          company_symbols=[r["security"] for r in profile["market_portfolio"]["watch"]])
    counts = checks["local_receipts"]
    require(counts == auto.summary(rows) and counts["total"] == len(read(batch / "supplement-catalog.json")["tasks"]),
            "RECEIPTS")
    return dict(counts=counts, added=added, fields={row["field"]: row["status"] for row in rows},
                critical_pending=checks["critical_pending"], prices=checks["company_price_checks"], work=progress(rows),
                checks_passed=True, published=False,
                breadth=next((row["observations"]["local_checks"].get("close") for row in rows
                              if row["field"] == "analysis_breadth" and row.get("auto_receipt")), None))


def _facts(batch, cutoff, trade_day, market, guard):
    values = {}
    checked_at = datetime.fromisoformat(bound(batch)["checked_at"])
    for section in local.READERS:
        guard()
        # 收盘和估值以本轮实际签收时刻验回执，原始价格与披露仍限于信息截点。
        end = checked_at if section in {"market", "valuation"} else cutoff
        values.update(local.analyze(batch, cutoff, end, section))
    local._crosscheck(values)
    facts = local.compact(values)
    rolling, watch = facts["rolling"], facts["fundamentals"]
    require(market["through"] == trade_day and rolling.get("through", trade_day) == trade_day
            and watch.get("close", trade_day) == trade_day
            and (not rolling.get("received_by") or datetime.fromisoformat(rolling["received_by"]) <= cutoff)
            and (not watch.get("events_through") or datetime.fromisoformat(watch["events_through"]) <= cutoff),
            "EVIDENCE_CUTOFF")
    blocked = [k for k, part in values.items() if part.get("unavailable") or not part["brief"]]
    return facts, blocked


def _result(batch, state, cutoff, rating, formal_review, receipts, sources, guard, started, initialized):
    scope = scope_of(state)
    refresh = state["scheduled_market_refresh"]
    maintenance, market = refresh["maintenance"], refresh["forecast_prices"]
    info = maintenance["parts"]["rating"]
    facts, blocked = _facts(batch, cutoff, trading_day(state["window"], cutoff), market, guard)
    account = current_account(state, scope)
    position = ReadyPreparation(batch).readers.positions(scope)
    require(position["positive"] and position["business_version"] == maintenance["position"], "HOLDING_CHANGED")
    init = dict(positive=True, current_position_version_matches=True, rating_status=info["status"],
                checks=len(info["checks"]) + len(info.get("checks_summary", {})), missing=info["missing_count"],
                formal_review=formal_review, auto_review=receipts, record_bytes=len(canonical(maintenance).encode()),
                read_back=True, remaining_fields=state["f03_preparation"]["missing"],
                limits="仅核本轮账户与登记原件，未写入正式日批。")
    guard()
    init["startup"] = _startup_sizes(batch, cutoff, facts, init)
    guard()
    bound(batch, state)
    elapsed = monotonic() - started
    timing = dict(initialization_seconds=round(initialized - started, 3),
                  supplement_seconds=round(elapsed - (initialized - started), 3),
                  through_supplement_seconds=round(elapsed, 3), within_30_minutes=elapsed < LIMIT)
    gaps = [k for k, part in facts.items() if not part or part.get("pending") or part.get("missing")
            or part.get("gaps")]
    versions = dict(batch=digest(state), evidence=digest(facts), local_market=digest(market), quotes=digest(sources))
    return dict(fund_code=CODE, state=state, cutoff=cutoff.isoformat(), formal=False, initialization=init,
                account=account, rating=rating, market=market, local=facts, timing=timing, gaps=gaps,
                blocked_sections=blocked, versions=versions, sources=sources,
                limits="仅核本次新建演练批次。没有正式派发、交易或发布。")


def prepare(batch: Path, *, day: str, job_id: str, guard):
    from app.services import fund_008888_sandbox_sources as sources

    started, created = monotonic(), now()
    deadline = min(created + timedelta(seconds=LIMIT), datetime.fromisoformat(window(cutoff_for(day))["deadline_at"]))

    def check():
        guard()
        require(monotonic() - started < LIMIT and now() < deadline, "DEADLINE")

    check()
    check_storage()
    state, cutoff = _start(batch, day, job_id, created)
    service, profile, rating, public = _prepare(batch, state, cutoff, check)
    catalog, previous, monthly_check = _ledger(batch, state, service, public, deadline)
    initialized = monotonic()
    rows, added = _sign(batch, state, catalog, previous, deadline, check)
    check()
    receipts = _audit(batch, state, profile, public, cutoff, rows, added)
    live = sources.collect(batch, state, guard=check)
    return _result(batch, state, cutoff, rating, monthly_check, receipts, live, check, started, initialized)
