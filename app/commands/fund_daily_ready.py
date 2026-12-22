"""F05 前只读检查。默认不取新件、不写运行目录、不启动任务。"""

import argparse
import json
import os
from datetime import datetime
from pathlib import Path

from app.db.session import get_nav_sample_storage_engine
from app.services.daily_shared_inputs import check_object_path
from app.services.direction_1d_protocol import ZONE, digest
from app.services.fund_daily_prediction_v2 import adoption
from app.services.fund_daily_scope import select_single_holding, single_run_name
from app.services.fund_evidence_index import PILOT
from app.services.fund_exposure_common import now, read
from app.services.fund_f03_impact import require
from app.services.fund_f03_preparation import Preparation, bind, scope_of
from app.services.fund_f04_brief import REASONS
from app.services.fund_ready_account import AccountReaders
from app.services.fund_ready_overseas import overseas_tasks
from app.services.fund_ready_overseas_access import registry_coverage
from app.services.fund_ready_runtime import FIRST_DAY, LOCAL
from app.services.fund_ready_schema import REV, inspect_schema
from app.services.fund_ready_sources import ReadySources
from app.services.fund_ready_sources_receipts import permission, reference, required_session
from app.services.prediction_daily_guidance import scheduled_information_cutoff
from app.services.prediction_window_v2 import window


def _account_state(directory, owner, code, at, current):
    """已有日批必须用它自己的编号读本轮凭据。未派发的临时编号只存在于内存中。"""
    path = directory / "run.json"
    check_object_path(LOCAL, directory, path)
    if not path.exists():
        require(not (directory / "supplement-catalog.json").exists()
                and not (directory / "supplement-funds" / f"{code}.json").exists(), "READY_ORPHAN_RECEIPTS")
        return dict(checked_at=at.isoformat(), owner_user_id=owner, scope=[code], scope_hash=digest([code]),
                    scope_selection=select_single_holding(code, [code]), window=current,
                    supplement_run_id="preflight-" + at.date().isoformat() + "-" + code)
    state = read(path)
    checked = datetime.fromisoformat(state["checked_at"])
    day = at.astimezone(ZONE).date()
    selected = [] if state.get("status") == "NO_POSITIVE_POSITION" else [code]
    require(state.get("owner_user_id") == owner and state.get("window") == current
            and state.get("scope") == selected and state.get("scope_hash") == digest(selected)
            and state.get("scope_selection") == select_single_holding(code, selected)
            and checked.tzinfo is not None and checked.astimezone(ZONE).date() == day and checked <= at
            and state.get("checklist_day", str(day)) == str(day), "READY_EXISTING_CONTEXT")
    # Preparation.bind 会在传入对象上复算月评，预检只操作独立顶层副本。
    return dict(state)


def _account(owner, code, at, current):
    directory = LOCAL / single_run_name(at, code)
    state = _account_state(directory, owner, code, at, current)
    if not state["scope"]:
        return None, dict(positive=False, skipped="NO_POSITIVE_POSITION")
    scope = scope_of(state)
    readers = AccountReaders(directory)
    if not readers.positions(scope)["positive"]:
        return scope, dict(positive=False, skipped="NO_POSITIVE_POSITION")
    service = Preparation(rating_options=readers.rating_options, account_reader=readers.account_reader)
    service.bind(state)
    rating = service.rating_input(state, code)
    options = state["f03_rating"][code]
    refs = readers.references(scope)
    execution = service.execution(state)
    return scope, dict(positive=True, rating_month=rating["plan"]["rating_month"],
                       dossier=rating["record"] is not None,
                       previous_periods=len(refs.get("previous", {}).get("periods", {})),
                       rating_readback=bool(refs.get("rating")), valuation_days=len(options["sessions"]),
                       nav_days=len(options["available"].get("nav", ())),
                       dividend_days=len(options["available"].get("dividend", ())),
                       missing_dates=state["f03_preparation"]["missing_date_counts"],
                       missing_inputs=state["f03_preparation"]["missing"], execution=execution["status"],
                       execution_pending=execution.get("missing", []))


def _routes(conn, scope):
    def forbidden():
        raise ValueError("READY_NO_FETCH_IN_PREVIEW")

    from app.services.fund_pilot_analysis import exposure

    code = scope.fund_code
    cutoff = datetime.fromisoformat(scope.cutoff)
    sources = ReadySources(conn, budget=forbidden)
    consumer = sources.source_factory(scope)
    if code == "017437":
        portfolio = exposure(code, cutoff)
        tasks = overseas_tasks(scope, portfolio)
        require(all(consumer.supports(code, task["field"]) for task in tasks), "READY_OVERSEAS_FIELDS")
        grants = registry_coverage(conn)
        return dict(watch=len(portfolio["watch"]), tasks=len(tasks), registered=grants,
                    registry_check={field: sources.overseas.permitted(field) for field in grants},
                    dates=sorted({t["required_date"] for t in tasks}), official_calendar_required=True)
    fields = ["000300.SH", "000905.SH", "980017.SZ" if code == "008888" else "000171.SH"]
    require(all(consumer.supports(code, "CLOSE:" + symbol) and reference(code, symbol) for symbol in fields),
            "READY_INDEX_FIELDS")
    try:
        grant = permission(conn, cutoff)
    except ValueError:
        grant = None
    day = required_session(cutoff)
    originals = {}
    for symbol in fields:
        try:
            existing = sources.cached(symbol, day, cutoff=cutoff)
            originals[symbol] = "PRE_CUTOFF_COPY" if existing else "NO_CAPTURE"
        except (ValueError, KeyError, FileNotFoundError):
            originals[symbol] = "UNVERIFIED"
    return dict(index_daily_allowed=bool(grant), fields=fields, latest_date=day, originals=originals,
                recheck_required=True, bond_identity_pending=code == "002112")


def preflight():
    at = now()
    current = window(at)
    owner = json.loads((LOCAL / "automation-owner/account.json").read_bytes())["owner_user_id"]
    engine = get_nav_sample_storage_engine()
    with engine.begin() as conn:
        conn.exec_driver_sql("SET TRANSACTION READ ONLY")
        schema = inspect_schema(conn)
    require(schema["revision"] == REV, "READY_SCHEMA")
    result = dict(checked_at=at.isoformat(), mode="PREFLIGHT_READ_ONLY", first_eligible_day=FIRST_DAY.isoformat(),
                  production_runs=0, release_approved=False, schema=schema, v2=adoption() is not None,
                  switches={k: os.getenv(k) != "0" for k in ("FUND_DAILY_SHARED_WRITES", "FUND_DAILY_RESEARCH_WRITES")},
                  funds={})
    for code in sorted(PILOT):
        cutoff = scheduled_information_cutoff(current, code)
        fund = result["funds"][code] = dict(cutoff=cutoff.isoformat())
        if at < cutoff:
            fund.update(skipped="WAITING_CUTOFF")
            continue
        scope, account = _account(owner, code, at, current)
        fund["account"] = account
        if account["positive"]:
            with engine.begin() as conn:
                conn.exec_driver_sql("SET TRANSACTION READ ONLY")
                fund["sources"] = _routes(conn, scope)
    return result


def lookup(code, path, **opts):
    from app.services.fund_daily_budget import assert_daily_budget
    from app.services.fund_daily_runtime import LocalDailyBackend

    directory = LOCAL / single_run_name(now(), code)
    assert_daily_budget(directory, now())
    state = read(directory / "run.json")
    backend = LocalDailyBackend(directory, single_fund=code)
    try:
        backend.context()
        bind(backend, state)
        require(getattr(backend.preparation, "lookup", None), "READY_REVIEW_MISSING")
        return backend.preparation.lookup(code, path, **opts)
    finally:
        backend.close()


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--fund-code", choices=sorted(PILOT))
    cli.add_argument("--comparison", type=Path)
    cli.add_argument("--model-preview", action="store_true", help="复核同版后只显示模型对照预览，不能用于正式发布")
    cli.add_argument("--packet-hash", help="核对给出的本轮精简包摘要，避免按旧包编号展开")
    cli.add_argument("--number", type=int)
    cli.add_argument("--reason", choices=sorted(REASONS))
    cli.add_argument("--offset", type=int, default=0)
    cli.add_argument("--length", type=int, default=480)
    args = cli.parse_args()
    if bool(args.comparison) != bool(args.fund_code) or (args.number is not None) != bool(args.reason):
        cli.error("请同时提供基金和对照包路径，展开原件还须提供编号和原因。")
    if (args.model_preview and (not args.comparison or args.number is not None)) or (
            args.packet_hash and not args.comparison):
        cli.error("模型预览和按编号展开是两种不同的读法，均须提供对照包。")
    if args.comparison:
        report = lookup(args.fund_code, args.comparison, number=args.number, reason=args.reason,
                        offset=args.offset, length=args.length, model_preview=args.model_preview,
                        packet_hash=args.packet_hash)
    else:
        if args.number is not None:
            cli.error("编号只适用于已核对照包。")
        report = preflight()
    print(json.dumps(report, ensure_ascii=False, separators=(",", ":")))


if __name__ == "__main__":
    main()
