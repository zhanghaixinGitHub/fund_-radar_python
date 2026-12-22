"""008888 已停止批次的隔离演练。单独进程运行，正式票据与数据库均不写入。"""

import re
from contextlib import contextmanager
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
from app.services.fund_exposure_common import PROJECT, now, read
from app.services.fund_f03_nav import _snapshot
from app.services.fund_f03_preparation import scope_of
from app.services.fund_ready_account import _session
from app.services.fund_ready_runtime import ReadyPreparation
from app.services.simulation_recovery import check_storage

ROOT = PROJECT / ".local-runs"
DAY = FIRST.date().isoformat()
PINNED_DAY = "2026-12-21"
DIRECTORY = ROOT / f"daily-prediction-{FIRST:%Y%m%d}-fund-{CODE}"
REPORT = ROOT / "daily-recovery" / "funds" / CODE / "reports" / DAY / "execution-quality.json"
LIMIT = 30 * 60
# 21 日停票后核对的只读指纹。换日后从原票据历史版本取回，不扫描其他派发。
TICKET_21 = "57b37c436dfc7c386356b43745d9d9a15569d93f153d4f65915e7dd06b963699"
STOP_21 = "79a9e08446829b07f5085f269d23f086802023ef40c58462ea14e18212356dbb"
ORIGINAL_21 = "d3e419b8fef76522f3d29da17c2f2b97ea8d45d177736a499a12ce77ab473452"


def cutoff_for(day):
    from app.services.fund_daily_run_audit import plan

    try:
        parsed = date.fromisoformat(day)
    except (ValueError, TypeError):
        raise ValueError("CHIP_REPLAY_ROUND_DAY") from None
    require(day == parsed.isoformat() and parsed >= FIRST.date(), "ROUND_DAY")
    return plan(parsed, CODE)


def directory_for(day):
    cutoff = cutoff_for(day)
    return DIRECTORY if day == DAY else ROOT / f"daily-prediction-{cutoff:%Y%m%d}-fund-{CODE}"


def _checked_read(path, *, limit=128 * 1024):
    require(path.resolve() == path and path.stat().st_size <= limit, "ROUND_PATH")
    return read(path)


def _terminal_pair(gate, report):
    """现行票须直接匹配。换日后只从 008888 自己的版本目录读取原结束时段，按内容和调用号配对。"""
    ticket = _checked_read(gate / "armed.json")
    stop = _checked_read(gate / "last-stop-check.json")
    day = report["day"]
    require(ticket["day"] >= day, "ROUND_TICKET")
    if ticket["day"] == day:
        return ticket, stop
    versions = gate / "versions"
    require(versions == versions.resolve(), "ROUND_PATH")
    if day == PINNED_DAY:
        # 早期测试副本用裸值摘要。正式版本文件的摘要还包含 source_file，不能只用裸值找路径。
        def pinned(name, key, wrapped):
            path = versions / (wrapped + ".json")
            if not path.is_file():
                return _checked_read(versions / (key + ".json"))
            item = _checked_read(path)
            require(item["source_file"] == name and digest(item) == wrapped, "ROUND_ARCHIVE")
            return item["value"]

        ticket = pinned("armed.json", TICKET_21, "45cca16009fcb01333461baa76bf77de03ef4df563822c536d522e01160e1e49")
        if digest(stop) != STOP_21:
            stop = pinned("last-stop-check.json", STOP_21,
                          "d6bffaebab31c5ca585b57dd783fa8cd45400681f497a60e9a9c2bd9264e6073")
        return ticket, stop
    end = report["stop_checked_at"]
    stopped = stamp(end).timestamp()
    matched = {}
    # 修改时间只缩小读取范围，不能作为归属凭据。找不到原版时拒绝借用其他日的票据。
    for path in versions.glob("*.json"):
        if abs(path.lstat().st_mtime - stopped) > 120:
            continue
        item = _checked_read(path)
        require(path.stem == digest(item), "ROUND_ARCHIVE")
        name, value = item["source_file"], item["value"]
        if name == "armed.json":
            if (value.get("day") != day or value.get("armed_at") != report["armed_at"]
                    or end not in (value.get("paused_at"), value.get("accepted_at"))):
                continue
        elif name == "last-stop-check.json":
            if value.get("invocation_id") != report["stop_invocation_id"]:
                continue
        else:
            continue
        require(name not in matched, "ROUND_ARCHIVE_CONFLICT")
        matched[name] = value
    require(len(matched) == 2, "ROUND_ARCHIVE_MISSING")
    return matched["armed.json"], matched["last-stop-check.json"]


def _closed_21(directory, state, profiles, report):
    from app.services.fund_008888_formal_rating import _path
    from app.services.fund_daily_commander import identity

    gate = ROOT / "daily-recovery" / "funds" / CODE
    ticket, stop = _terminal_pair(gate, report)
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


def _closed_batch(directory, state, profiles, report):
    """校验日常派发的终态。完成与暂停分别核实，绝不从演练结果倒推原批状态。"""
    from app.services import fund_daily_guard as guard
    from app.services.fund_008888_formal_rating import _path
    from app.services.fund_daily_commander import identity
    from app.services.fund_daily_execution import TERMINAL, _final_status
    from app.services.fund_daily_supplements import task_key

    gate = ROOT / "daily-recovery" / "funds" / CODE
    day, status, end = report["day"], report["stop_status"], report["stop_checked_at"]
    require(status in TERMINAL - {"SKIPPED_NO_POSITIVE_POSITION"} and stamp(end) <= now(), "ROUND_TERMINAL")
    ticket, stop = _terminal_pair(gate, report)
    binding = identity(state)
    dispatch = report["dispatch_audit"]["current"]
    require(dispatch["day"] == day and dispatch["fund_code"] == CODE and dispatch["thread_matched"] is True
            and dispatch["dispatch_count"] == 1 and dispatch["planned_at"] == report["planned_at"], "ROUND_DISPATCH")
    require(ticket["enabled"] is False and not ticket.get("independent_rerun")
            and ticket["day"] == binding["day"] == state["checklist_day"] == day
            and ticket["fund_code"] == CODE and binding["scope"] == [CODE] and ticket["run_dir"] == str(directory)
            and ticket["thread_id"] and ticket["thread_id"] == stop["thread_id"] and stop["turn_id"]
            and ticket["armed_at"] == report["armed_at"] and ticket["identity"] == binding
            and report["binding_hash"] == digest(binding) and stop.get("identity", binding) == binding
            and report["key"] == digest([CODE, day, ticket["thread_id"], str(directory), ticket["armed_at"]])
            and report["stop_invocation_id"] and stop["invocation_id"] == report["stop_invocation_id"]
            and stop["checked_at"] == end and _final_status(ticket, stop) == status, "ROUND_TICKET")
    if status == "ACCEPTED":
        require(state["status"] == "CLOSED" and stop["accepted"] is True and not ticket.get("paused_at")
                and report["live_verified"] is True and report["release_id"]
                and report["saved_period_count"] == 4 and report["advice_readback"] is True, "ROUND_ACCEPTED")
    else:
        require(stop["accepted"] is False and not ticket.get("accepted_at")
                and ticket["paused_at"] == end and ticket["pause_status"] == status, "ROUND_PAUSE")
    usage_path = gate / "reports" / day / "work-guard.json"
    require(usage_path.resolve() == usage_path, "ROUND_PATH")
    usage = guard._read(usage_path, ticket)
    require(usage["identity"] == digest(binding)
            and (not stop.get("guard") or stop["guard"] == report["guard"])
            and (status not in guard.PAUSES or usage["summary"]["status"] == status), "ROUND_GUARD")
    proof = None
    if marker := state.get("chip_rating_receipt"):
        require(re.fullmatch("[a-f0-9]{64}", marker["digest"]), "ROUND_RECEIPT")
        proof = _checked_read(_path(directory, marker["digest"]))
        require(digest(proof) == marker["digest"] and proof["published"] is False
                and proof["binding"] == digest(scope_of(state).keys())
                and proof["cutoff"] == scope_of(state).cutoff, "ROUND_RECEIPT")
    market, tasks, rechecks, catalog, ledger, hints = [
        _checked_read(directory / name, limit=8 * 1024 * 1024) for name in (
            "simulation-market-refresh.json", "supplement-tasks.json", "source-rechecks.json",
            "supplement-catalog.json", f"supplement-funds/{CODE}.json",
            f"worker-evidence/{CODE}/observations/discovery.json")]
    keys = {task_key(t) for t in catalog["tasks"]}
    require(market == state["scheduled_market_refresh"] and hints["identity"] == binding
            and hints["fund_code"] == CODE and hints["cutoff"] == scope_of(state).cutoff
            and hints["evidence_eligible"] is False and ledger["day"] == day and ledger["fund_code"] == CODE
            and all(row["job_id"] == binding["job_id"] for row in (tasks, rechecks, catalog, ledger))
            and all(row["window"] == binding["window"] for row in (tasks, catalog, ledger))
            and rechecks["items"] == ledger["items"] and keys and all(k[0] == CODE for k in keys)
            and len(keys) == len(catalog["tasks"]) == len(ledger["items"])
            and keys == {task_key(t) for t in ledger["items"]}, "ROUND_CATALOG")
    return digest([state, profiles, report, usage, ticket, stop, proof, market, tasks, rechecks,
                   catalog, ledger, hints])


def _original(day=DAY):
    """保留首两日已封存的指纹与旧命令，后续只接纳可核原票、原清单和结束回执的批次。"""
    cutoff = cutoff_for(day)
    require(day <= PINNED_DAY or cutoff <= now(), "ROUND_DAY")
    directory = directory_for(day)
    report_path = REPORT if day == DAY else ROOT / "daily-recovery" / "funds" / CODE / "reports" / day / REPORT.name
    paths = (directory / "run.json", directory / "fund-profiles.json", report_path)
    state, profiles, report = (_checked_read(p, limit=(128 if day <= PINNED_DAY else 8192) * 1024) for p in paths)
    scope = scope_of(state)
    require(scope.fund_code == CODE and stamp(scope.cutoff) == cutoff
            and state["scope_selection"]["ranked"] == [{"fund_code": CODE}]
            and set(profiles) == {CODE} and stamp(profiles[CODE]["market_cutoff"]) == cutoff
            and report["day"] == day and report["fund_code"] == CODE and stamp(report["planned_at"]) == cutoff
            and report["independent_rerun"] is False and (day != DAY or report["binding_hash"] == digest(None))
            and cutoff <= stamp(report["armed_at"]) <= stamp(state["checked_at"]) <= stamp(report["stop_checked_at"])
            and report["phase"] == "STOP", "ROUND_BINDING")
    if day <= PINNED_DAY:
        require(state["status"] == ("CHECKING" if day == DAY else "READY_FOR_DISPATCH")
                and report["guard"]["stop_new_work"] is True
                and report["stop_status"] == report["guard"]["status"] == "PAUSED_TOKEN_LIMIT", "ROUND_BINDING")
        fingerprint = (digest([state, profiles, report]) if day == DAY
                       else _closed_21(directory, state, profiles, report))
    else:
        fingerprint = _closed_batch(directory, state, profiles, report)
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
        tasks = _checked_read(directory_for(day) / "supplement-catalog.json", limit=8 * 1024 * 1024)["tasks"]
    requested = {task_key(t): t for t in tasks if t["field"] in monthly.FIELDS}
    rows = monthly.initialize(folder, state, service, list(requested.values()), {},
                              deadline=service.clock() + timedelta(seconds=LIMIT))
    if not rows and day > PINNED_DAY:
        # 更换评分月份后，原专用核验器有权拒绝复用历史月份；不得套用 11 月原件。
        raise ValueError("CHIP_REPLAY_ROUND_MONTHLY_EVIDENCE_REQUIRED")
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
    catalog = _checked_read(source / "supplement-catalog.json", limit=8 * 1024 * 1024)
    ledger = _checked_read(source / "supplement-funds" / f"{CODE}.json", limit=8 * 1024 * 1024)
    previous = {task_key(t): t for t in ledger["items"]}
    if day == PINNED_DAY:
        require(all(previous[k]["status"] == auto.WAIT for k in previous.keys() - monthly_rows.keys()),
                "ROUND_SIGNED_BASELINE")
    else:
        # 真实自动签收和人工交回只作对照。在独立目录按原任务键重算，不携带其证据索引或发布资格。
        require(not state.get(auto.MARKER) and set(previous) == {task_key(t) for t in catalog["tasks"]},
                "ROUND_SIGNED_BASELINE")
        previous = {k: dict(fund_code=k[0], field=k[1], required_date=k[2], status=auto.WAIT)
                    for k in previous}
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
    return dict(counts=counts, original_counts=auto.summary(ledger["items"]),
                added=len(added), fields={row["field"]: row["status"] for row in rows},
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
    staged.pop("chip_auto_receipts", None)
    if day > PINNED_DAY:
        # 旧批次可能已有正式交付。隔离清单不得带入原发布、账本操作或原验收结论。
        staged = {k: staged[k] for k in ("window", "owner_user_id", "checked_at", "scope", "scope_hash",
                  "scope_selection", "supplement_run_id", "research_runtime", "f03_preparation", "checklist_day")}
        staged.update(status="READY_FOR_DISPATCH", funds={}, replay_only=True)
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
    replay_at = now()
    historical = replay_at.date() != cutoff.date()
    if historical:
        # 只给本地签收模拟原批次的逻辑时钟。账户、原件许可及超时仍用真实时钟，不回填原票。
        instant = stamp(state["checked_at"])
        require(cutoff <= instant < replay_at and instant.date() == cutoff.date(), "ROUND_CLOCK")
        staged["replay_only"] = True
        service.clock = lambda: instant
    formal_review = _monthly(folder, staged, profile, service, day=day)
    guard()
    summary = dict(positive=True, rating_status=info["status"], checks=checks, missing=info["missing_count"],
                   formal_review=formal_review,
                   record_bytes=len(canonical(maintenance).encode()), read_back=True,
                   original_coverage_matches=original["coverage_version"] == current["coverage_version"],
                   original_gap_count=len(original["missing"]), remaining_fields=current["missing"],
                   limits="已复核原范围和持仓。演练重算当前可用凭据，覆盖版本不一致时不能当作凌晨原回执。")
    if historical:
        summary["simulation_clock"] = dict(logical_at=instant.isoformat(), replayed_at=replay_at.isoformat(),
                                          formal=False, account_at_replay_only=True)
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


def evidence_path(name):
    """仅接受工作区根下由演练分配的单层短目录，不接受链接或调用方指定的任意路径。"""
    require(isinstance(name, str) and re.fullmatch(r"\.trial-008888-round-[0-9a-f]{12}", name), "ROUND_ISOLATION")
    folder = PROJECT.parent / name
    require(PROJECT.drive.lower() == "d:" and PROJECT.resolve() == PROJECT
            and folder.resolve() == folder, "ROUND_ISOLATION")
    return folder


@contextmanager
def _workspace(evidence_directory):
    if evidence_directory is None:
        with TemporaryDirectory(prefix=".trial-008888-round-", dir=PROJECT.parent) as temp:
            yield Path(temp)
        return
    folder = Path(evidence_directory)
    require(folder == evidence_path(folder.name) and not folder.exists(), "ROUND_ISOLATION")
    folder.mkdir(exist_ok=False)
    yield folder


def prepare(*, review=None, day=DAY, evidence_directory=None):
    """从已关闭的指定日原件复算，临时演练只使用 D 盘。可传入独立月评函数，复用同次只读输入。"""
    started = monotonic()
    cutoff, directory = cutoff_for(day), directory_for(day)
    check_storage()
    state, profile, fingerprint = _original(day)
    scope = scope_of(state)
    trade_day = trading_day(state["window"], cutoff)
    require(PROJECT.drive.lower() == "d:" and PROJECT.resolve() == PROJECT, "ROUND_DRIVE")
    with _workspace(evidence_directory) as folder:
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
                  limits="演练不派发、开票、联网补件、写回账本或发布。原批次状态仅以原结束回执为准。")
    if review is not None:
        before = monotonic()
        result = review(directory, cutoff, options=options)
        require(result["formal"] is False and result["published"] is False, "ROUND_RATING")
        require(_original(day)[2] == fingerprint, "ROUND_ORIGINAL_CHANGED")
        output["rating"] = result
        timing["rating_seconds"] = round(monotonic() - before, 3)
    return output
