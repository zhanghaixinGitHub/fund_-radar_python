"""008888 正式任务和隔离演练的主清单、四期输入与审阅核验。生产写入仅接受原票。"""

import json
import re
from contextlib import closing, contextmanager
from datetime import datetime
from decimal import Decimal
from pathlib import Path

from app.commands import fund_daily_fund as fund
from app.commands.fund_daily_commander import collect_history, verify_live
from app.commands.fund_daily_prediction import fund_execution_lock, run_lock
from app.services import fund_008888_local as local
from app.services import fund_008888_sandbox_review as review
from app.services.direction_1d_protocol import canonical, digest
from app.services.fund_008888_daily_scope import CODE, trading_day
from app.services.fund_008888_sandbox_packet import assemble
from app.services.fund_daily_analysis import PERIODS, analysis_pass
from app.services.fund_daily_budget import GATE_ROOT, assert_daily_budget
from app.services.fund_daily_commander import Commander, business_result, identity
from app.services.fund_daily_guard import WorkStopped, before_work
from app.services.fund_daily_runtime import LocalDailyBackend
from app.services.fund_daily_scope import single_run_name
from app.services.fund_exposure_common import PROJECT, now, read
from app.services.fund_f03_preparation import bind, scope_of
from app.services.fund_ready_account import AccountReaders
from app.services.material_content import material_read_cache
from app.services.prediction_trial_v2 import checked_input, save_once, storage_check


def _require(ok, cause):
    if not ok:
        raise ValueError(cause)


def _check(info):
    if info is False or isinstance(info, dict) and (
        info.get("stop_new_work") or info.get("business_allowed") is False or info.get("before_new_work") == "STOP"
        or str(info.get("status", "")).startswith("PAUSED_")
    ):
        raise ValueError((info or {}).get("status") or "DAILY_BUSINESS_STOP")


def _reason(error):
    # 不回显原件、命令行、账户或数据库异常。
    message = str(error.info.get("status")) if isinstance(error, WorkStopped) else str(error)
    return message if re.fullmatch(r"[A-Z][A-Z0-9_.:-]{1,110}", message) else type(error).__name__


def _storage(directory):
    at = now()
    assert_daily_budget(directory, at)
    storage_check(at.replace(hour=0, minute=0, second=0, microsecond=0).isoformat())


def _state(directory):
    state = read(directory / "run.json")
    scope = scope_of(state)
    _require(scope.fund_code == CODE and state["scope_selection"]["ranked"] == [{"fund_code": CODE}]
             and not state.get("independent_rerun") and not state.get("sandbox_008888")
             and state.get("status") != "CLOSED" and state.get("research_runtime")
             and state.get("scheduled_market_refresh", {}).get("formal") is not False
             and directory.name == single_run_name(datetime.fromisoformat(scope.cutoff), CODE),
             "DAILY_BUSINESS_SCOPE")
    return state


def _live(backend, state):
    at, owner, scope, window = backend.context()
    _require(owner == state["owner_user_id"] and scope == state["scope"] == [CODE]
             and window == state["window"] and at[:10] == state["checked_at"][:10],
             "DAILY_FUND_ORIGINAL_CONTEXT_CHANGED")


def _original(directory):
    path = Path(directory)
    _require(path == path.resolve() == PROJECT / ".local-runs" / single_run_name(now(), CODE)
             and (path / "run.json").resolve() == path / "run.json", "DAILY_BUSINESS_DIRECTORY")
    return path


@contextmanager
def _locked(directory, action, guard):
    guard()
    _storage(directory)
    with fund_execution_lock(directory, CODE):
        with run_lock(wait=True, check_wait=guard):
            guard()
            state = _state(directory)
            commander = Commander(directory, state, now())
            _require(not any(commander.control.get(k) for k in ("assignments", "work_orders", "pending_receipts")),
                     "DAILY_BUSINESS_OUTSTANDING_WORKER")
            snapshot = commander.snapshot()
            _check(before_work(directory, now(), action, snapshot))
            original = fund.supplement_input(directory, CODE)
            _require(original, "DAILY_BUSINESS_NO_LEDGER")
        with closing(_Backend(directory, guard)) as backend:
            guard()
            _live(backend, state)
            guard()
            bind(backend, state)
            _require(backend.preparation is not None, "DAILY_BUSINESS_PREPARATION")
            yield state, backend, original


def _packet(directory, backend, state, guard):
    from app.services.fund_daily_prediction_v2 import adoption

    guard()
    _require(adoption() is not None, "V2_ADOPTION_REQUIRED")
    periods = backend.periods(CODE, state["window"])
    _require(len(periods) == 4 and {r["horizon"] for r in periods} == set(PERIODS), "DAILY_BUSINESS_PERIODS")
    _require(not any(r.get("generationStatus") == "WAITING_MATERIALS" for r in periods),
             "V2_CURRENT_MATERIALS_REQUIRED")
    _require(all(r["status"] == "READY" and not r.get("record_ids") for r in periods),
             "DAILY_BUSINESS_ALREADY_REVIEWED")
    # 原入口按基金和物料版本冻结。一份已核实的包包含四期，不在审阅前重复请求四次。
    guard()
    request = backend.freeze(CODE, PERIODS[0], directory / "funds" / CODE / PERIODS[0])
    if request.get("preparation_status") == "WAITING_SOURCE_REPAIR":
        raise ValueError(request.get("source_summary", {}).get("reason") or "WAITING_SOURCE_REPAIR")
    trial = Path(request["trial_directory"])
    reviews = trial / "reviews.json"
    _require(trial.parent.parent == directory / "analysis" / CODE and trial.name == "trial"
             and trial == trial.resolve() and reviews == reviews.resolve() == Path(request["reviews_file"])
             and Path(request["prepared_input"]) == trial / "inputs" / (CODE + ".json")
             and request.get("preparation_status") == "READ_AND_JUDGE" and not reviews.exists(),
             "DAILY_BUSINESS_TRIAL")
    guard()
    return _read_packet(directory, state, trial)


def _read_packet(directory, state, trial):
    _require(trial.parent.parent == directory / "analysis" / CODE and trial.name == "trial"
             and trial == trial.resolve(), "DAILY_BUSINESS_TRIAL")
    manifest = read(trial / "manifest.json")
    entry, = manifest["selection"]
    scope = scope_of(state)
    _require(entry["fund_code"] == CODE and manifest["inventory"]["owner_hash"] == scope.owner_hash,
             "DAILY_BUSINESS_OWNER")
    packet, data = checked_input(trial, entry)
    _require(packet["source_ready"] and packet["fund_code"] == data["fund_code"] == CODE
             and data["batch_id"] == scope.batch_id and data["information_cutoff"] == scope.cutoff
             and data["window"] == state["window"] and set(packet["periods"]) == set(PERIODS),
             "DAILY_BUSINESS_INPUT")
    return trial, packet, data


def _comparisons(prepared, rows, context):
    facts = prepared["local"]
    events = facts["fundamentals"].get("events") or []
    result = dict(valuation=facts["valuation"], market=facts["market"], operations=facts["companies"],
                  order_progress=dict(rows=events, columns="日期、公司、客户或产品、不含税金额、已核阶段、证据用途",
                                      limits="仅列本轮摘要中的事件。历史背景不能替代已核原件，未列进度仍待核。"),
                  receivables_aging={"missing": "本批未核应收账龄，不推断逾期或逐单回款。"},
                  rule="按期限比较已发生事实、持仓权重和持续性。未来风险单列，签单、交付、验收、收入与回款分开。")
    row, = [r for r in rows if r["field"] == "analysis_operations"]
    statements = (row.get("observations") or {}).get("local_checks", {}).get("statements")
    if not statements:
        return dict(result, missing="本批没有核准的单季现金流、毛利和应收明细。")
    companies, summary = statements["companies"], statements["summary"]
    _require(statements["version"] == digest([companies, summary])
             and summary["period"] == facts["fundamentals"]["period"], "DAILY_BUSINESS_STATEMENTS")
    weights = {name: Decimal(str(weight)) for name, weight, *_ in context["companies"]["rows"]}
    details = []
    for code, item in sorted(companies.items()):
        ref = "fin" + code[:6]
        _require(weights.get(item["name"]) == Decimal(str(item["weight_pct"])), "DAILY_BUSINESS_COMPANY")
        quarter = item.get("quarter")
        if not quarter or ref not in context["evidence"]:
            continue
        margin, cash = quarter.get("margin_pct") or [], quarter.get("cash_less_purchases_cny") or []
        details.append([ref, item["name"], item["weight_pct"], item["quarter_profit_change_cny"],
                        item["quarter_sales_cash_change_cny"], margin[2] if len(margin) == 3 else None,
                        cash[0] if cash else None, *[(item.get(k) or {}).get("qoq_pct") for k in
                                                     ("receivables", "inventory", "contractLiabilities")]])
    return dict(result, statement_summary=summary, rows=details,
                columns="财报编号、公司、披露权重%、单季归母利润和销售收现同比变动元、单季毛利率同比变化百分点、"
                        "经营净现金减购建长期资产付现元、应收账款、存货和合同负债环比%。空项未核。")


def _inputs(directory, state, rows, guard):
    from app.services.fund_008888_round_inputs import _market
    from app.services.fund_008888_round_rating import _calculate

    scope = scope_of(state)
    cutoff = datetime.fromisoformat(scope.cutoff)
    refresh = state["scheduled_market_refresh"]
    guard()
    readers = AccountReaders(directory)
    position = readers.positions(scope)
    _require(position["positive"] and position["business_version"] == refresh["maintenance"]["position"]
             and refresh == read(directory / "simulation-market-refresh.json"), "DAILY_BUSINESS_POSITION")
    guard()
    rating = _calculate(scope, cutoff, readers.rating_options(scope))
    parts = {}
    for section in local.READERS:
        guard()
        end = datetime.fromisoformat(state["checked_at"]) if section in {"market", "valuation"} else cutoff
        parts.update(local.analyze(directory, cutoff, end, section))
    local._crosscheck(parts)
    facts = local.compact(parts)
    guard()
    market = dict(_market(cutoff, state["window"]), as_of=scope.cutoff, fund_code=CODE)
    period = trading_day(state["window"], cutoff)
    _require(market["through"] == period and not market["conflicts"] and facts["market"]["trade_day"] == period
             and facts["rolling"].get("through", period) == period
             and facts["fundamentals"].get("close", period) == period
             and (not refresh.get("forecast_prices") or all(refresh["forecast_prices"].get(k) == v
                                                            for k, v in market.items())), "DAILY_BUSINESS_MARKET")
    # 正式刷新回执不自带五日收益。独立复算只进入本次只读比较，绝不改写刷新回执或补签净值。
    return dict(state=state, cutoff=scope.cutoff, market=market, local=facts, rating=rating,
                sources=dict(rows=rows, period=period))


@material_read_cache
def _freeze(directory, backend, state, original, guard, *, isolated_packet=None):
    from app.services.fund_008888_auto_receipts import audit
    from app.services.fund_008888_sandbox_target import verify as target_prices

    guard()
    ledger = read(directory / "supplement-funds" / (CODE + ".json"))
    rows = ledger["items"]
    _require(original == digest(ledger) and ledger["job_id"] == scope_of(state).batch_id
             and ledger["window"] == state["window"] and ledger["fund_code"] == CODE, "DAILY_BUSINESS_LEDGER")
    guard()
    _require(audit(directory, state, rows), "DAILY_BUSINESS_AUTO_RECEIPTS")
    for item in rows:
        if item["field"].startswith("CLOSE:") and not item.get("evidence_index_ref"):
            raise ValueError("DAILY_BUSINESS_UNVERIFIED_" + re.sub("[^A-Z0-9]", "_", item["field"]))
    closes = [r for r in rows if r["field"].startswith("CLOSE:")]
    _require(len(closes) == len({r["field"] for r in closes}) ==
             len({r["evidence_index_ref"]["receipt_id"] for r in closes}) == 14, "DAILY_BUSINESS_CLOSE_COUNT")
    if isolated_packet is None:
        trial, packet, data = _packet(directory, backend, state, guard)
    else:
        from app.services.fund_008888_auto_index import QUOTE_POLICY
        from app.services.fund_008888_sandbox_identity import bound

        _require(backend is None and state.get("quote_policy") == QUOTE_POLICY
                 and state.get("sandbox_only") is True and state.get("formal") is False
                 and bound(directory, state) == state, "DAILY_BUSINESS_ISOLATION")
        trial, packet, data = isolated_packet()
        _require(_read_packet(directory, state, trial) == (trial, packet, data), "DAILY_BUSINESS_INPUT")
    prepared = _inputs(directory, state, rows, guard)
    guard()
    context = review.review_input(directory, prepared, packet, data)
    context["comparisons"] = _comparisons(prepared, rows, context)
    guard()
    context["comparisons"]["five_day"] = review.five_day(directory, prepared, context)
    guard()
    material = read(Path(data["materials_path"]))
    _require(digest(material) == data["materials_hash"], "V2_DAILY_TRIAL_MATERIALS_CHANGED")
    # current_scope 对照本批净值。正式入口按同一截点再次从原净值库读回，不能借隔离准备记录。
    from app.services.fund_008888_round_inputs import _market

    prices = dict(_market(datetime.fromisoformat(prepared["cutoff"]), state["window"]),
                  as_of=prepared["cutoff"], fund_code=CODE)
    compare = dict(state, scheduled_market_refresh=dict(state["scheduled_market_refresh"], forecast_prices=prices))
    context["disclosure_scope"] = review.current_scope(directory, dict(prepared, state=compare), context, material)
    guard()
    context["target_prices"] = target_prices(state, prepared)
    context["input_layout"] = "TABLE_V1"
    context["batch"] = digest([context["batch"], original, identity(state), digest(read(trial / "manifest.json")),
                               prepared["rating"]["sources"], digest(context)])
    _require(fund.supplement_input(directory, CODE) == original, "DAILY_FUND_INPUT_CHANGED_BEFORE_MERGE")
    return trial, packet, data, json.loads(canonical(context))


def prepare(directory, guard):
    """仅原票首次准备。未提供真实四期审阅前不写方向、建议或完成状态。"""
    def check():
        _check(guard())

    try:
        check()
        directory = _original(directory)
        with _locked(directory, "prepare", check) as (state, backend, original):
            context = _freeze(directory, backend, state, original, check)[3]
            check()
            return context
    except WorkStopped:
        raise
    except Exception as exc:
        raise ValueError(_reason(exc)) from None


class _Halt(Exception):
    """避免逐期入口把门禁停止当成一项输入错误后继续写下一期。"""


def _review_file(trial, packet, data, context, answer, guard):
    from app.services.fund_008888_sandbox_release_advice import _assessment
    from app.services.material_file_access import physical_path
    from app.services.prediction_review_v2 import validate_review_v2

    guard()
    reviews = assemble(packet, context, answer)
    _require(len(reviews) == 4 and {r["horizon"] for r in reviews} == set(PERIODS),
             "DAILY_BUSINESS_FOUR_REVIEWS")
    with analysis_pass():
        for row in reviews:
            guard()
            validate_review_v2(packet, data, row, at=now())
    topics = {r["horizon"]: r["fund_analysis"]["topics"] for r in reviews}
    signals = {}
    for field, horizon, topic in (("market", "T5_V1", "breadth"), ("operations", "T20_V1", "operations")):
        signal = answer["advice"][field]
        _require(isinstance(signal, dict) and len(signal["assessment"].strip()) >= 12,
                 "DAILY_BUSINESS_ADVICE_SIGNAL")
        signals[field] = _assessment(topics[horizon][topic], signal)
    path = trial / "reviews.json"
    guard()
    _require(path.resolve() == path, "DAILY_BUSINESS_REVIEW_PATH")
    with physical_path(path).open("x", encoding="utf-8") as stream:
        stream.write(canonical(reviews))
    _require(json.loads(physical_path(path).read_text(encoding="utf-8")) == reviews, "DAILY_BUSINESS_REVIEW_READBACK")
    return digest(reviews), signals


def _advice_evidence(directory, state, periods, release, signals, guard):
    from app.services.prediction_review_v2_publication import advice_evidence_path, current_forecast

    store_advice_evidence(directory, state, periods, release, signals, guard,
                          reader=current_forecast, destination=advice_evidence_path)


def store_advice_evidence(directory, state, periods, release, signals, guard, *, reader, destination):
    """正式和隔离发布均按同一发布编号绑定四期、公司依据及读回结果。"""
    from app.services.fund_008888_sandbox_release_advice import _companies

    guard()
    release_id = release["releaseId"]
    _require(release["status"] == "ADOPTED" and release_id and len(periods) == 4
             and {p["horizon"] for p in periods} == set(PERIODS)
             and all(p["review_complete"] and p["record_ids"] == [f"{release_id}:{CODE}:{p['horizon']}"]
                     for p in periods), "DAILY_BUSINESS_RELEASE_READBACK")
    cutoff = datetime.fromisoformat(scope_of(state).cutoff)
    view = reader(CODE)["review"]
    _require(view and view["adoptedAt"] == release["adoptedAt"] and len(view["periods"]) == 4
             and {p["horizonId"] for p in view["periods"]} == set(PERIODS)
             and all(datetime.fromisoformat(p["sourceCutoff"]) == cutoff for p in view["periods"]),
             "DAILY_BUSINESS_FORECAST_CHANGED")
    guard()
    # 只读原清单和同季披露，按正式发布编号留一份。旧建议、旧发布及原件不修改。
    value = dict(fundCode=CODE, releaseId=release_id, sourceCutoff=view["periods"][0]["sourceCutoff"],
                 **signals, **_companies(directory, cutoff))
    guard()
    save_once(destination(release_id), value)
    guard()
    _require(reader(CODE, include_advice=True).get("adviceEvidence") == value,
             "DAILY_BUSINESS_ADVICE_EVIDENCE_READBACK")


class _Backend(LocalDailyBackend):
    """沿用正式评分和发布，在建议生成前补上本次联合审阅的市场及经营说明。"""

    def __init__(self, directory, check):
        super().__init__(directory)
        self.check = check
        self.trial = self.release = None

    def prepare_monthly(self, scope):
        self.check()
        return super().prepare_monthly(scope)

    def ratings(self, terminal, state=None):
        self.check()
        return super().ratings(terminal, state)

    def _unchanged(self):
        self.check()
        if (fund.supplement_input(self.directory, CODE) != self.original
                or digest(json.loads((self.trial / "reviews.json").read_text(encoding="utf-8"))) != self.review_hash):
            raise _Halt("DAILY_BUSINESS_REVIEW_CHANGED")

    def freeze(self, code, horizon, folder):
        self.check()
        try:
            result = super().freeze(code, horizon, folder)
        except fund.FUND_INPUT_ERRORS as exc:
            # 四期共享同一份审阅，不能在下一期重新尝试已经失败的首次核验。
            raise _Halt(_reason(exc)) from None
        if self.trial is not None:
            checked = result.get("evaluation") or {}
            if (result.get("trial_directory") != str(self.trial) or not checked.get("owner_scope_read_back")
                    or not checked.get("all_result_hashes_read_back") or len(checked.get("results", [])) != 4):
                raise _Halt("DAILY_BUSINESS_EVALUATION_CHANGED")
            self._unchanged()
        return result

    def import_and_archive(self, code, horizon, folder, owner, current_window):
        self._unchanged()
        if self.release is not None or read(folder / "reviewed-trial-ref.json") != {"trial_directory": str(self.trial)}:
            raise _Halt("DAILY_BUSINESS_RELEASE_CONFLICT")
        try:
            receipt = super().import_and_archive(code, horizon, folder, owner, current_window)
        except fund.FUND_INPUT_ERRORS as exc:
            raise _Halt(_reason(exc)) from None
        if read(folder / "v2-import-receipt.json") != receipt:
            raise _Halt("DAILY_BUSINESS_RELEASE_RECEIPT")
        self.release = receipt
        return receipt

    def advice(self, state, final):
        self._unchanged()
        if self.release is None:
            result = read(self.directory / "fund-business" / CODE / "business-status.json")
            cause = next((f["reason"] for f in result.get("failures", [])), "DAILY_BUSINESS_NO_RELEASE")
            raise _Halt(cause)
        _advice_evidence(self.directory, state, final["funds"][0]["horizons"], self.release, self.signals, self.check)
        self.check()
        return super().advice(state, final)


@material_read_cache
def _publish(directory, context, answer, guard):
    with _locked(directory, "publish", guard) as (state, backend, original):
        trial, packet, data, current = _freeze(directory, backend, state, original, guard)
        _require(digest(context) == digest(current) and answer.get("batch") == current["batch"],
                 "DAILY_BUSINESS_CONTEXT_CHANGED")
        backend.trial, backend.original = trial, original
        backend.review_hash, backend.signals = _review_file(trial, packet, data, current, answer, guard)
        guard()
        result = fund.advance_fund(directory, state, CODE, backend, publish=True)
        guard()
        _live(backend, state)
        matches = backend.periods(CODE, state["window"]) == result["periods"]
        _storage(directory)
        with run_lock(wait=True, check_wait=guard):
            guard()
            merged = fund.merge_fund_result(directory, result, original, live_input_matches=matches,
                                            publish_dependent=False)
            history = _before_accept(directory, merged, backend, guard)
        return result, history


def _before_accept(directory, state, backend, guard):
    """先让原到期检查生成本轮凭证，再一次性核对四个后置项，签收后不改清单。"""
    from app.services.fund_008888_auto_receipts import publish
    from app.services.fund_daily_originals import audit_supplement_originals
    from app.services.fund_daily_scope import SINGLE_HOLDING

    guard()
    _require(state["scope"] == [CODE] and state["scope_selection"]["policy"] == SINGLE_HOLDING
             and backend.scope_selection == state["scope_selection"], "DAILY_BUSINESS_HISTORY_SCOPE")
    _require(audit_supplement_originals(directory)["status"] == "PASSED", "DAILY_BUSINESS_ORIGINALS")
    guard()
    history = collect_history(directory, state, backend, [CODE])
    guard()
    if state.get("chip_auto_receipts"):
        publish(directory, state, dependent=True)
    return history


def _commander(directory, action, guard, *, history=None):
    from app.services.fund_daily_execution import save_report
    from app.services.fund_daily_stop_receipt import prepare_for_active, receipt_path

    gate = GATE_ROOT / "funds" / CODE
    guard()
    with run_lock(directory / "commander-control.lock"), run_lock(), fund_execution_lock(directory, CODE):
        guard()
        _storage(directory)
        state = _state(directory)
        if action == "verify":
            with closing(LocalDailyBackend(directory)) as backend:
                result = verify_live(directory, state, backend, history=history)
        else:
            commander = Commander(directory, state, now())
            _require(not any(commander.control.get(k) for k in ("assignments", "work_orders", "pending_receipts")),
                     "DAILY_BUSINESS_OUTSTANDING_WORKER")
            result = commander.change(action, code=CODE if action == "accept" else None)
        guard()
        prepare_for_active(directory, result, action, now())
        _check(before_work(directory, now(), action))
        ticket = read(gate / "armed.json")
        _require(ticket.get("enabled") and ticket["run_dir"] == str(directory)
                 and ticket["identity"] == result["identity"], "DAILY_BUSINESS_TICKET")
        if action == "finish":
            ready = read(receipt_path(gate, ticket))
            _require(ready["phase"] == "FINISH" and ready["snapshot"]["can_finish"]
                     and ready["snapshot"]["verification_fingerprint"] == result["verification_fingerprint"]
                     and read(directory / "run.json")["status"] == "CLOSED", "DAILY_BUSINESS_FINISH_RECEIPT")
    if action in {"verify", "finish"}:
        guard()
        save_report(gate, ticket, now(), phase=action.upper(), snapshot=result)
    return result


def _summary(result, state):
    status = business_result(result, state, CODE)
    rating = next(iter(result.get("ratings", {}).get("readback", [])), {})
    advice = next(iter(result.get("advice", {}).get("items", [])), {})
    execution = result.get("advice", {}).get("f03_execution") or {}
    blockers = ["MISSING_" + k.removesuffix("_delivered").upper()
                for k in ("rating_delivered", "predictions_delivered", "advice_delivered") if not status[k]]
    # 建议已经读回时，账户仍可能不具备验收条件。只转述当批明确的待核原因，不回显账本。
    if (execution.get("code") == CODE and execution.get("status") == "PENDING"
            and "POSITION_REVIEW" in (execution.get("missing") or [])):
        blockers.append("POSITION_REVIEW")
    return dict(periods={p["horizon"]: p["status"] for p in result["periods"]},
                score=dict(status=rating.get("status"), score=rating.get("score"),
                           partial=rating.get("partialScore"), as_of=rating.get("asOfDate"),
                           kind=status.get("rating_coverage", {}).get("kind")),
                advice={k: advice.get(k) for k in ("decision", "status", "read_back", "inputs_current")},
                read_back=all(status[k] for k in ("rating_delivered", "reviews_saved", "advice_delivered")),
                blockers=blockers)


def submit(directory, context, answer, guard):
    """接受一次原会话的真实审阅。通过只表示业务收尾已核，实际结束仍由原 Stop 回调验收。"""
    summary = dict(passed=False, read_back=False, blockers=[], periods={}, score=None, advice=None)

    def check():
        try:
            _check(guard())
        except Exception as exc:
            raise _Halt(_reason(exc)) from None

    try:
        check()
        directory = _original(directory)
        result, history = _publish(directory, context, answer, check)
        check()
        state = _state(directory)
        _require(result["identity"] == identity(state), "DAILY_BUSINESS_MERGED_IDENTITY")
        summary.update(_summary(result, state))
        _commander(directory, "accept", check)
        verified = _commander(directory, "verify", check, history=history)
        if not verified.get("can_finish") or not verified.get("live_verified"):
            summary["read_back"] = False
            summary["blockers"].append(verified["status"])
            live_path = directory / "commander-live-check.json"
            if live_path.exists():
                live = read(live_path)
                if live.get("commander_fingerprint") == verified.get("verification_fingerprint"):
                    summary["blockers"].extend(_reason(ValueError(v)) for v in live.get("issues", [])[:6])
            return summary
        _require(summary["read_back"] and not summary["blockers"], "DAILY_BUSINESS_INCOMPLETE")
        finished = _commander(directory, "finish", check)
        _require(finished.get("can_finish") and finished.get("live_verified") and finished["status"] == "SUCCEEDED"
                 and finished["verification_fingerprint"] == verified["verification_fingerprint"],
                 "DAILY_BUSINESS_FINISH_FAILED")
        summary["passed"] = True
    except Exception as exc:
        summary["blockers"].append(_reason(exc))
    return summary
