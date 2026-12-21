"""008888 已停止批次的隔离演练。单独进程运行，正式票据与数据库均不写入。"""

from copy import deepcopy
from datetime import date, timedelta
from functools import partial
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic
from unittest.mock import patch

from app.services import fund_008888_local as local
from app.services import fund_008888_rolling_source as source
from app.services import fund_stage4_rating_pages as pages
from app.services import fund_stage4_runtime as stage
from app.services.direction_1d_protocol import canonical, digest
from app.services.fund_008888_budget_trial import require, stamp
from app.services.fund_008888_daily_scope import CODE, FIRST, freeze, trading_day
from app.services.fund_008888_round_inputs import current_account, visible_prices
from app.services.fund_exposure_common import PROJECT, read
from app.services.fund_f03_nav import _snapshot
from app.services.fund_f03_preparation import scope_of
from app.services.fund_ready_account import _session
from app.services.fund_ready_runtime import ReadyPreparation
from app.services.simulation_recovery import check_storage

ROOT = PROJECT / ".local-runs"
DAY = FIRST.date().isoformat()
DAYS = (DAY, "2026-12-21")
DIRECTORY = ROOT / f"daily-prediction-{FIRST:%Y%m%d}-fund-{CODE}"
REPORT = ROOT / "daily-recovery" / "funds" / CODE / "reports" / DAY / "execution-quality.json"
LIMIT = 30 * 60
# 21 日停票后核对的只读指纹。换日后从原票据历史版本取回，不扫描其他派发。
TICKET_21 = "57b37c436dfc7c386356b43745d9d9a15569d93f153d4f65915e7dd06b963699"
STOP_21 = "79a9e08446829b07f5085f269d23f086802023ef40c58462ea14e18212356dbb"
ORIGINAL_21 = "d3e419b8fef76522f3d29da17c2f2b97ea8d45d177736a499a12ce77ab473452"


def cutoff_for(day):
    require(day in DAYS, "ROUND_DAY")
    return FIRST + timedelta(days=DAYS.index(day))


def directory_for(day):
    cutoff = cutoff_for(day)
    return DIRECTORY if day == DAY else ROOT / f"daily-prediction-{cutoff:%Y%m%d}-fund-{CODE}"


def _checked_read(path):
    require(path.resolve() == path and path.stat().st_size <= 128 * 1024, "ROUND_PATH")
    return read(path)


def _closed_21(directory, state, profiles, report):
    from app.services.fund_008888_formal_rating import _path
    from app.services.fund_daily_commander import identity

    gate = ROOT / "daily-recovery" / "funds" / CODE
    ticket = _checked_read(gate / "armed.json")
    stop = _checked_read(gate / "last-stop-check.json")
    if ticket["day"] > report["day"]:
        ticket = _checked_read(gate / "versions" / f"{TICKET_21}.json")
        if digest(stop) != STOP_21:
            stop = _checked_read(gate / "versions" / f"{STOP_21}.json")
    guard = _checked_read(gate / "reports" / report["day"] / "work-guard.json")
    require(digest(ticket) == TICKET_21 and digest(stop) == STOP_21
            and ticket["enabled"] is False and ticket["day"] == state["checklist_day"] == report["day"]
            and ticket["run_dir"] == str(directory) and ticket["fund_code"] == CODE
            and ticket["identity"] == identity(state)
            and digest(ticket["identity"]) == report["binding_hash"] == guard["identity"]
            and ticket["armed_at"] == report["armed_at"] and ticket["thread_id"] == stop["thread_id"]
            and ticket["paused_at"] == report["stop_checked_at"] == stop["checked_at"]
            and ticket["pause_status"] == report["stop_status"] == stop["status"]
            and report["stop_invocation_id"] == stop["invocation_id"] and stop["accepted"] is False
            and guard["summary"] == stop["guard"] == report["guard"]
            and report["release_id"] is None and not report["live_verified"] and not report["advice_saved"]
            and not report["saved_period_count"] and not state["funds"], "ROUND_TICKET")
    # 真实清单已签收一项。核对原件后仍从完整目录取任务，不能把剩余待办当作原清单。
    marker = state["chip_rating_receipt"]
    require(len(marker["digest"]) == 64 and set(marker["digest"]) <= set("0123456789abcdef"), "ROUND_RECEIPT")
    proof = _checked_read(_path(directory, marker["digest"]))
    market, tasks, rechecks, catalog = [_checked_read(directory / name) for name in (
        "simulation-market-refresh.json", "supplement-tasks.json", "source-rechecks.json", "supplement-catalog.json")]
    require(digest(proof) == marker["digest"] and proof["published"] is False
            and proof["binding"] == digest(scope_of(state).keys()) and proof["cutoff"] == scope_of(state).cutoff
            and market == state["scheduled_market_refresh"]
            and tasks["job_id"] == rechecks["job_id"] == catalog["job_id"] == state["supplement_run_id"]
            and tasks["window"] == catalog["window"] == state["window"], "ROUND_RECEIPT")
    fingerprint = digest([state, profiles, report, guard, ticket, stop, proof, market, tasks, rechecks, catalog])
    require(fingerprint == ORIGINAL_21, "ROUND_ORIGINAL_CHANGED")
    return fingerprint


def _original(day=DAY):
    """保留 20 日初始化中断的原校验。21 日另核已绑定的停票、完整任务目录和原月评回执。"""
    cutoff = cutoff_for(day)
    directory = directory_for(day)
    report_path = REPORT if day == DAY else ROOT / "daily-recovery" / "funds" / CODE / "reports" / day / REPORT.name
    paths = (directory / "run.json", directory / "fund-profiles.json", report_path)
    require(all(p.resolve() == p and p.stat().st_size <= 128 * 1024 for p in paths), "ROUND_PATH")
    state, profiles, report = map(read, paths)
    scope = scope_of(state)
    require(scope.fund_code == CODE and stamp(scope.cutoff) == cutoff
            and state["status"] == ("CHECKING" if day == DAY else "READY_FOR_DISPATCH")
            and state["scope_selection"]["ranked"] == [{"fund_code": CODE}]
            and set(profiles) == {CODE} and stamp(profiles[CODE]["market_cutoff"]) == cutoff
            and report["day"] == day and report["fund_code"] == CODE and stamp(report["planned_at"]) == cutoff
            and report["independent_rerun"] is False and (day != DAY or report["binding_hash"] == digest(None))
            and cutoff <= stamp(report["armed_at"]) <= stamp(state["checked_at"]) <= stamp(report["stop_checked_at"])
            and report["phase"] == "STOP" and report["guard"]["stop_new_work"] is True
            and report["stop_status"] == report["guard"]["status"] == "PAUSED_TOKEN_LIMIT", "ROUND_BINDING")
    fingerprint = digest([state, profiles, report]) if day == DAY else _closed_21(directory, state, profiles, report)
    return state, profiles[CODE], fingerprint


def _market(codes, *, directory, cutoff, check_budget, required_dates, expected=FIRST):
    check_budget()
    require(list(codes) == [CODE] and stamp(cutoff) == expected and set(required_dates) == {CODE}, "ROUND_NAV")
    days = [date.fromisoformat(d) for d in source.context(expected)["days"]]
    require(len(days) == 6 and sorted(set(days)) == days and days[-1] < expected.date(), "ROUND_DAYS")
    with _session() as session:
        snapshot = _snapshot(session, CODE, days[0], days[-1])
        require(snapshot.symbol == CODE + ".OF", "ROUND_SHARE")
        values = visible_prices(snapshot, days, expected)
    check_budget()
    return dict(scope=[CODE], information_cutoff=cutoff, items=[values], formal=False, status="OFFLINE_REVIEW")


def _offline(*args, **kwargs):
    raise ValueError("CHIP_REPLAY_EXTERNAL_COLLECTION_DISABLED")


def _monthly(folder, state, profile, service, *, day=DAY):
    """从原份额清单取真实补件字段。只复用正式验收的月评部分，不伪造其他业务回执。"""
    from app.services import fund_008888_formal_rating as monthly
    from app.services import fund_daily_profiles as profiles
    from app.services.fund_daily_evidence import validate_supplement_sources
    from app.services.fund_daily_refresh import validate_reuse
    from app.services.fund_daily_supplements import task_key
    from app.services.material_file_access import original_bytes

    cutoff = cutoff_for(day)
    if day == DAY:
        with patch.object(profiles, "now", return_value=cutoff):
            tasks = profiles.save_pending(folder, state, records={CODE: profile}, aggregate=False, inventory=True)
    else:
        tasks = _checked_read(directory_for(day) / "supplement-catalog.json")["tasks"]
    requested = {task_key(t): t for t in tasks if t["field"] in monthly.FIELDS}
    rows = monthly.initialize(folder, state, service, list(requested.values()), {},
                              deadline=service.clock() + timedelta(seconds=LIMIT))
    require(set(rows) == set(requested) and len(rows) == len(monthly.FIELDS), "ROUND_MONTHLY_CATALOG")
    for key, row in rows.items():
        if row["status"] in profiles.VERIFIED_SOURCE_RESULTS:
            path = Path(row["evidence_ref"])
            validate_supplement_sources(row, CODE, None, path, original_bytes(path))
            validate_reuse(folder, requested[key], row, cutoff)
    prior = service.readers.references(service.scope).get("rating")
    require(prior and prior["read_back"], "ROUND_MONTHLY_REFERENCE")
    checked = monthly.audit(folder, state, list(rows.values()), rating=prior["value"])
    require(checked["remaining"] == len(state["f03_preparation"]["missing"]), "ROUND_DEPENDENCIES")
    if day != DAY:
        checked["receipts"] = _local_receipts(folder, state, service, rows, prior["value"], day)
    return checked


def _local_receipts(folder, state, service, monthly_rows, prior, day):
    """只在临时目录登记本次核验。正式清单、观察目录和历史月评仅作只读对照。"""
    from app.services import fund_008888_auto_receipts as auto
    from app.services.fund_008888_supplement_review import progress
    from app.services.fund_daily_quality import check_ledger
    from app.services.fund_daily_supplements import task_key
    from app.services.fund_exposure_common import save

    source = directory_for(day)
    catalog = _checked_read(source / "supplement-catalog.json")
    ledger = _checked_read(source / "supplement-funds" / f"{CODE}.json")
    previous = {task_key(t): t for t in ledger["items"]}
    require(all(previous[k]["status"] == auto.WAIT for k in previous.keys() - monthly_rows.keys()),
            "ROUND_SIGNED_BASELINE")
    previous.update(monthly_rows)
    for name in ("supplement-catalog.json", "fund-profiles.json",
                 f"worker-evidence/{CODE}/observations/discovery.json"):
        service.guard()
        save(folder / name, read(source / name), share_materials=False)
    added = auto.stage(folder, state, catalog["tasks"], previous, source=source,
                       guard=service.guard, clock=service.clock, deadline=service.clock() + timedelta(seconds=LIMIT))
    service.guard()
    rows = list((previous | added).values())
    save(folder / "run.json", state, share_materials=False)
    save(folder / "supplement-funds" / f"{CODE}.json", dict(ledger, items=rows), share_materials=False)
    stocks = read(folder / "fund-profiles.json")[CODE]["market_portfolio"]["watch"]
    checks = check_ledger(folder, state, CODE, cutoff_for(day), {"ratings": {"readback": [prior]}},
                          company_symbols=[r["security"] for r in stocks])
    counts = checks["local_receipts"]
    require(counts == auto.summary(rows) and counts["total"] == len(catalog["tasks"]), "ROUND_RECEIPTS")
    return dict(counts=counts, added=len(added), fields={row["field"]: row["status"] for row in rows},
                critical_pending=checks["critical_pending"], prices=checks["company_price_checks"], work=progress(rows),
                checks_passed=True, published=False,
                breadth=(next((row["observations"]["local_checks"].get("close") for row in rows
                               if row["field"] == "analysis_breadth" and row.get("auto_receipt")), None)))


def _initialize(state, profile, folder, guard, *, day=DAY):
    # 复用正式绑定、评分计划、维护与分拆明细的读回。禁用外部取件，净值接入只读快照。
    require(folder.resolve() == folder and folder.parent == PROJECT.parent
            and folder.name.startswith(".trial-008888-round-") and not any(folder.iterdir()), "ROUND_ISOLATION")
    scope = scope_of(state)
    cutoff = cutoff_for(day)
    require(stamp(scope.cutoff) == cutoff, "ROUND_BINDING")
    guard()
    frozen = freeze(folder, profile, cutoff)
    require(frozen == profile and frozen["market_portfolio"]["basis"] == "DISCLOSED_ONLY"
            and frozen["market_portfolio"]["share"] == "C", "ROUND_HOLDINGS")
    service = ReadyPreparation(folder)
    service.source_factory = None
    service.opened_scope = scope.keys()
    service.market, service.guard = partial(_market, expected=cutoff), guard
    require(service.readers.positions(scope)["positive"] is True, "ROUND_POSITIVE")
    staged = deepcopy(state)
    # 旧回执仅作为来源核对。隔离目录按本次持仓检查和新规则重新生成，不续签原轮。
    staged.pop("chip_rating_receipt", None)
    with patch.object(pages, "collect", _offline):
        service.bind(staged)
        guard()
        refresh = service.prepare_market([CODE], folder)
    guard()
    restored = read(folder / "simulation-market-refresh.json")
    require(restored == refresh and restored["formal"] is False
            and stage.checked(scope, restored, directory=folder)["approved"] is False, "ROUND_READBACK")
    maintenance = restored["maintenance"]
    info = maintenance["parts"]["rating"]
    checks = len(info["checks"]) + len(info.get("checks_summary", {}))
    current, original = staged["f03_preparation"], state["f03_preparation"]
    staged["scheduled_market_refresh"] = restored
    formal_review = _monthly(folder, staged, profile, service, day=day)
    guard()
    summary = dict(positive=True, rating_status=info["status"], checks=checks, missing=info["missing_count"],
                   formal_review=formal_review,
                   record_bytes=len(canonical(maintenance).encode()), read_back=True,
                   original_coverage_matches=original["coverage_version"] == current["coverage_version"],
                   original_gap_count=len(original["missing"]), remaining_fields=current["missing"],
                   limits="已复核原范围和持仓。演练重算当前可用凭据，覆盖版本不一致时不能当作凌晨原回执。")
    if day != DAY:
        if "receipts" in formal_review:
            summary["auto_review"] = formal_review.pop("receipts")
        summary["current_position_version_matches"] = (
            state["scheduled_market_refresh"]["maintenance"]["position"] == maintenance["position"])
        summary["limits"] += "当前持仓仍为正份额，只核建议条件，不倒填原持仓版本。"
    return summary, restored["items"][0], service._options[CODE]


def _evidence(started, trade_day, market, *, day=DAY):
    directory, cutoff = directory_for(day), cutoff_for(day)
    values = {}
    for section in local.READERS:
        _guard(started)
        values.update(local.analyze(directory, cutoff, cutoff, section))
    local._crosscheck(values)
    facts = local.compact(values)
    window, watch = facts["rolling"], facts["fundamentals"]
    require(market["through"] == trade_day and window.get("through", trade_day) == trade_day
            and watch.get("close", trade_day) == trade_day
            and (not window.get("received_by") or stamp(window["received_by"]) <= cutoff)
            and (not watch.get("events_through") or stamp(watch["events_through"]) <= cutoff), "ROUND_TIME")
    blocked = [k for k, part in values.items() if part.get("unavailable") or not part["brief"]]
    return facts, blocked


def _guard(start):
    if monotonic() - start >= LIMIT:
        raise TimeoutError("CHIP_REPLAY_SUPPLEMENT_DEADLINE")


def _startup_sizes(folder, cutoff, facts, init):
    """只测展示层。使用隔离清单和有用量预警的样例报头，不创建或更改任何真实票据。"""
    from app.services import fund_daily_focus as focus
    from app.services.fund_008888_round_inputs import daily_view
    from app.services.fund_008888_supplement_review import checks_view, signals
    from app.services.fund_daily_guard import LIMIT as token_limit

    guard = dict(status="CONSERVE", stop_new_work=False, total_tokens=201000, limit_tokens=token_limit,
                 meter="OBSERVED", checked_at=cutoff.isoformat(timespec="microseconds"),
                 reason="已到预警线，合并必要操作，优先核对现有结果，不展开长资料。",
                 supplement_closed=False, supplement_allowed=True, dispatch_allowed=True,
                 supplement_deadline_at=(cutoff + timedelta(seconds=LIMIT)).isoformat(timespec="microseconds"),
                 remaining_tokens=99000, estimated_next_tokens=30000, reserve_tokens=65000, new_work_tokens=34000)
    base = focus.header(CODE, str(cutoff.date()), "BOUND", guard)
    base.update(cutoff=cutoff.isoformat(), version="0" * 64)
    rows = read(folder / "supplement-funds" / f"{CODE}.json")["items"]
    checks = checks_view(read(folder / "run.json"), rows, "checks")
    result = daily_view(folder, cutoff, cutoff)
    summary = result["summary"]
    receipt = init["auto_review"]
    require(summary["receipts"] == receipt["counts"]
            and summary["monthly"]["version"] == init["formal_review"]["version"]
            and summary.get("local_checks", {}) == signals(receipt["work"])
            and summary["rating"].get("applicability") == init["formal_review"].get("applicability")
            and summary["rating"].get("score") is not None and summary["account"].get("positive") is True
            and len(summary["periods"]) == 4, "DAILY_VIEW")
    views = {"overview": dict(base, local=local.overview(facts, digest(facts)), **focus.overview_counts(rows)),
             "round": dict(base, local=result), "checks": dict(base, local=checks)}
    sizes = {}
    for name, payload in views.items():
        short = focus.short_view(payload)
        require(short["guard"] == guard and short["local"]["version"] == payload["local"]["version"]
                and short["local"]["formal"] is False, "DAILY_HEADER")
        sizes[name] = len(focus.encode(short).encode("utf-8"))
        if name == "checks" and "query" in short["local"]["summary"]:
            for group in short["local"]["summary"]["groups"]:
                item = checks_view(read(folder / "run.json"), rows, "checks." + group)
                sizes["checks." + group] = len(focus.encode(dict(base, local=item)).encode("utf-8"))
    return dict(guard_fixture=True, formal=False, limit=focus.OUTPUT_LIMIT, bytes=sizes,
                round_before_bytes=focus.output_bytes(views["round"]),
                rating=summary["rating"]["score"], periods=summary["periods"], nav=summary["nav"])


def prepare(*, review=None, day=DAY):
    """从已关闭的指定日原件复算，临时演练只使用 D 盘。可传入独立月评函数，复用同次只读输入。"""
    started = monotonic()
    cutoff, directory = cutoff_for(day), directory_for(day)
    check_storage()
    state, profile, fingerprint = _original(day)
    scope = scope_of(state)
    trade_day = trading_day(state["window"], cutoff)
    require(PROJECT.drive.lower() == "d:" and PROJECT.resolve() == PROJECT, "ROUND_DRIVE")
    with TemporaryDirectory(prefix=".trial-008888-round-", dir=PROJECT.parent) as folder:
        init, market, options = _initialize(state, profile, Path(folder), lambda: _guard(started), day=day)
        initialized = monotonic()
        facts, blocked = _evidence(started, trade_day, market, day=day)
        if "auto_review" in init:
            _guard(started)
            init["startup"] = _startup_sizes(Path(folder), cutoff, facts, init)
    _guard(started)
    account_now = current_account(state, scope)
    require(_original(day)[2] == fingerprint, "ROUND_ORIGINAL_CHANGED")
    end = monotonic()
    _guard(started)
    timing = dict(initialization_seconds=round(initialized - started, 3),
                  supplement_seconds=round(end - initialized, 3), through_supplement_seconds=round(end - started, 3),
                  within_30_minutes=end - started < LIMIT)
    gaps = [k for k, part in facts.items() if not part or part.get("pending") or part.get("missing")
            or part.get("gaps")]
    versions = dict(original=fingerprint, evidence=digest(facts), local_market=digest(market))
    output = dict(fund_code=CODE, cutoff=cutoff.isoformat(), formal=False, initialization=init, market=market,
                  local=facts, account=account_now, timing=timing, gaps=gaps, blocked_sections=blocked,
                  versions=versions,
                  limits="演练不派发、开票、联网补件、写回账本或发布。原批次未通过业务验收。")
    if review is not None:
        before = monotonic()
        result = review(directory, cutoff, options=options)
        require(result["formal"] is False and result["published"] is False, "ROUND_RATING")
        require(_original(day)[2] == fingerprint, "ROUND_ORIGINAL_CHANGED")
        output["rating"] = result
        timing["rating_seconds"] = round(monotonic() - before, 3)
    return output
