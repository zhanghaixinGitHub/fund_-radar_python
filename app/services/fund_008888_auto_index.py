"""原派发和桌面演练均在写主清单前查变，凭据随主清单签收。"""

from datetime import datetime

from app.repositories import fund_evidence_index as repo
from app.services import fund_008888_auto_quotes as prices
from app.services.direction_1d_protocol import digest
from app.services.fund_daily_profiles import VERIFIED_SOURCE_RESULTS
from app.services.fund_daily_supplements import task_key
from app.services.fund_evidence_index import inspect_use, stamp
from app.services.fund_exposure_common import PROJECT, now
from app.services.fund_f03_preparation import scope_of
from app.services.fund_f03_sources import CONFLICT, DENIED, INVALID, TEMPORARY
from app.services.fund_ready_runtime import BINDING, REV, ReadyPreparation
from app.services.fund_ready_sources import ReadySources

QUOTE_POLICY = "LIVE_FREE_ONLY_V1"


def _require(ok):
    if not ok:
        raise ValueError("DAILY_AUTO_INDEX_BINDING")


def _compare(key, before, after, result):
    """查变只确认截点前同一版本，决不把这次的新行情替换成入选输入。"""
    if (result.get("status") in VERIFIED_SOURCE_RESULTS and result.get("evidence_index_ref")
            and task_key(result) == key and after["status"] in VERIFIED_SOURCE_RESULTS
            and before["evidence_sha256"] == result["evidence_sha256"] == after["evidence_sha256"]):
        return dict(after, evidence_index_ref=result["evidence_index_ref"])
    failure = (result.get("observations") or {}).get("reason")
    mismatch = (result.get("status") in {*VERIFIED_SOURCE_RESULTS, "MISMATCH"} or failure in CONFLICT
                or after["status"] not in VERIFIED_SOURCE_RESULTS)
    reason = "VERSION_CHANGED" if mismatch else failure if failure in DENIED | INVALID | TEMPORARY else "UNVERIFIED"
    status = "MISMATCH" if mismatch else "ACCESS_REQUIRED" if reason in DENIED else "REVIEW_REQUIRED"
    return dict(before, status=status, summary=f"首收原件已查，本轮正式查变未通过（{reason}），暂不采用。",
                observations=dict(before["observations"], formal_check=reason, gap_effect="BLOCK"))


def enroll(directory, state, tasks, found, guard):
    selected = [t for t in tasks if t["field"].startswith("CLOSE:")
                and found.get(task_key(t), {}).get("status") in VERIFIED_SOURCE_RESULTS]
    from app.services.fund_daily_scope import single_run_name

    scope = scope_of(state)
    cutoff = datetime.fromisoformat(scope.cutoff)
    runtime = state["research_runtime"]
    _require(runtime["version"] == BINDING and runtime["schema"] == REV
             and runtime["binding"] == digest([scope.keys(), state["window"]]))
    if state.get("sandbox_008888"):
        from app.services.fund_008888_sandbox_sources import isolated_consumer

        _require(state.get("quote_policy") == QUOTE_POLICY)
        with isolated_consumer(directory, state, guard) as consumer:
            return _enroll(directory, state, selected, found, guard, consumer)
    _require(directory == PROJECT / ".local-runs" / single_run_name(cutoff, prices.chip.CODE))
    if not selected:
        return found
    guard()
    service = ReadyPreparation(directory)
    service.guard = guard
    try:
        service.open(scope)
        consumer = service._sources(scope)
        return _enroll(directory, state, selected, found, guard, consumer)
    finally:
        service.close()


def _enroll(directory, state, selected, found, guard, consumer):
    scope = scope_of(state)
    if state.get("quote_policy") == QUOTE_POLICY:
        from app.services import fund_008888_free_close as free

        for task in selected:
            symbol = task["field"][6:]
            if symbol in free.public.SOURCES:
                query = free.request(symbol, task["required_date"])
                _require(found[task_key(task)]["attempted_source"] == query["url"])
    checks = {}
    for task in selected:
        guard()
        _require(consumer.supports(prices.chip.CODE, task["field"]))
        checks[task_key(task)] = consumer.consume(task, scope=scope)
    # 远端响应可能刚更新最近登记，按更新后的本机版本重核，不能沿用查变之前的指针。
    guard()
    current = prices.collect(directory, state, selected, guard=guard)
    return {**found, **{key: _compare(key, found[key], current[key], result) for key, result in checks.items()}}


def verify(state, rows, *, directory=None):
    """复查只读已保存的签收、授权、原始字节与时间。禁止重新请求或登记。"""
    bound = [r for r in rows if r.get("evidence_index_ref")]
    if not bound:
        return
    scope = scope_of(state)
    if state.get("sandbox_008888") and state.get("quote_policy") == QUOTE_POLICY:
        from app.services.fund_008888_sandbox_sources import verify_references

        verify_references(directory, state, bound)
        return
    with prices.chip._session() as session:
        conn = session.connection()
        store = ReadySources(conn, budget=lambda: None, clock=now).store
        verify_store(store, scope, bound)


def verify_store(store, scope, rows):
    for row in rows:
        ref = row["evidence_index_ref"]
        key = ref["receipt_id"]
        _require(store.verify(scope, key) == ref)
        _, proof = inspect_use(store.conn, scope, key)
        fact = repo.read_node(store.conn, ref["fact_version_id"], "FACT")["data"]
        _require(not repo.changed_inputs(store.conn, ref["fact_version_id"]) and fact["field"] == row["field"]
                 and fact["period"] == row["required_date"] and proof["purpose"] == "PREDICTION"
                 and proof["raw_sha256"] == row["evidence_sha256"]
                 and scope.keys()["cutoff"] <= proof["checked_at"] <= stamp(row["attempted_at"])
                 and stamp(now()) < proof["expires_at"])
