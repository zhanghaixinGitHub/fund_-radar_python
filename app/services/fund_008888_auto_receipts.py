"""在 008888 原批次中自动核验可重现的材料。自动核验不授予派工、发布或交易权限。"""

from collections import Counter
from datetime import datetime
from hashlib import sha256
from pathlib import Path

from app.services.direction_1d_protocol import ZONE, digest
from app.services.fund_008888_daily_scope import CODE
from app.services.fund_daily_commander import identity
from app.services.fund_daily_evidence import validate_supplement_sources
from app.services.fund_daily_profiles import SOURCE_RESULTS, VERIFIED_SOURCE_RESULTS
from app.services.fund_daily_refresh import validate_reuse
from app.services.fund_daily_supplements import task_key
from app.services.fund_exposure_common import PROJECT, now, read, save
from app.services.fund_f03_preparation import scope_of
from app.services.material_file_access import original_bytes
from app.services.simulation_recovery import check_storage

VERSION = "CHIP_AUTO_V1"
MARKER = "chip_auto_receipts"
FIRST = "2026-12-22"
WAIT = "NOT_ATTEMPTED"


class _Closed(Exception):
    pass


def _require(ok, cause):
    if not ok:
        raise ValueError("DAILY_AUTO_" + cause)


def _binding(state, tasks):
    scope = scope_of(state)
    binding = identity(state)
    _require(binding["scope"] == [CODE] and scope.fund_code == CODE and binding["owner_hash"] == scope.owner_hash
             and binding["day"] == scope.cutoff[:10] and tasks and all(t["fund_code"] == CODE for t in tasks)
             and len({t["field"] for t in tasks}) == len(tasks), "BINDING")
    # 补件过程会改重试次数和说明。原始日期、用途、截点和查变条件不能换。
    keys = ("field", "required_date", "timing", "information_cutoff", "verification", "refresh_plan")
    contract = {t["field"]: [t.get(k) for k in keys] for t in tasks}
    return digest([VERSION, binding, scope.keys(), contract])


def _proof(folder, binding, name, data, *, write):
    body = dict(protocol=VERSION, binding=binding, group=name, checks=data)
    path = folder.resolve() / "worker-evidence" / CODE / "derived" / ("local-" + digest(body)[:28] + ".json")
    _require(path.resolve() == path and path.is_relative_to(PROJECT.parent), "PROOF_LOCATION")
    if write and not path.is_file():
        save(path, body, share_materials=False)
    _require(read(path) == body, "PROOF_READBACK")
    return str(path), sha256(original_bytes(path)).hexdigest()


def _validate(folder, task, row, cutoff):
    _require(row["status"] != WAIT and row["status"] in (set(SOURCE_RESULTS) | set(VERIFIED_SOURCE_RESULTS))
             and isinstance(row["observations"], dict)
             and all(row.get(k) for k in ("observations", "attempted_source", "summary", "next_source")),
             "INCOMPLETE")
    at = datetime.fromisoformat(row["attempted_at"])
    _require(at.tzinfo and cutoff <= at and at.astimezone(ZONE).date() == cutoff.date(), "ATTEMPT_TIME")
    instant = task.get("information_cutoff")
    _require(not instant or datetime.fromisoformat(instant) == cutoff, "CUTOFF")
    path = (PROJECT / row["evidence_ref"]).resolve()
    _require(path.is_relative_to(PROJECT.parent) and not path.is_relative_to(folder / "supplement-funds"),
             "EVIDENCE_PATH")
    raw = original_bytes(path)
    _require(sha256(raw).hexdigest() == row["evidence_sha256"], "PROOF_CHANGED")
    if row["status"] in VERIFIED_SOURCE_RESULTS:
        validate_supplement_sources(row, CODE, cutoff if instant else None, path, raw)
        validate_reuse(folder, task, row, cutoff)


def _rows(folder, group, binding, tasks, found, cutoff, at, *, write):
    from app.services.fund_008888_auto_disclosures import attach_refresh

    expected = {task_key(t): t for t in tasks}
    _require(found.keys() <= expected.keys(), "UNKNOWN_FIELD")
    output = {}
    for key, value in found.items():
        task = expected[key]
        _require(group != "research" or value["status"] not in VERIFIED_SOURCE_RESULTS, "PARTIAL_AS_VERIFIED")
        row = dict(value)
        if group == "disclosures":
            row = attach_refresh(folder, row, write=write)
        if row.get("attempted_at"):
            _require(cutoff <= datetime.fromisoformat(row["attempted_at"]) <= at, "OBSERVATION_TIME")
        if not row.get("evidence_ref"):
            row["evidence_ref"], row["evidence_sha256"] = _proof(
                folder, binding, group, dict(field=key[1], required_date=key[2], result=row), write=write)
        row.update(fund_code=CODE, field=key[1], required_date=key[2],
                   auto_receipt=VERSION, attempted_at=at.isoformat())
        row.update({k: task[k] for k in ("timing", "observation_start") if k in task})
        if task.get("information_cutoff"):
            row["information_cutoff"] = task["information_cutoff"]
            row.setdefault("public_sources", [])
        _validate(folder, task, row, cutoff)
        output[key] = row
    return output


def _collect(group, directory, state, tasks, *, quotes, guard, clock):
    from app.services import fund_008888_auto_account as account
    from app.services import fund_008888_auto_disclosures as disclosures
    from app.services import fund_008888_auto_quotes as prices
    from app.services import fund_008888_auto_research as research

    if group == "research":
        return research.collect(directory, state, tasks, guard=guard, quotes=quotes, clock=clock)
    if group == "quotes":
        return prices.collect(directory, state, tasks, guard=guard)
    if group == "breadth":
        from app.services.fund_008888_supplement_breadth import collect

        return collect(directory, state, tasks, quotes, guard)
    late = group.removeprefix("dependent_")
    if group.startswith("dependent_"):
        _require(late in account.DEFERRED, "DEPENDENT")
        provider, fields = account, {late}
    else:
        provider = {"disclosures": disclosures, "account": account}[group]
        fields = provider.FIELDS
    selected = [t for t in tasks if t["field"] in fields]
    if group == "account":
        selected = [t for t in selected if t["field"] not in account.DEFERRED]
    result = provider.collect(directory, state, selected, guard=guard) if selected else {}
    if group == "account" and result and quotes:
        account.attach_terms(result, quotes, datetime.fromisoformat(scope_of(state).cutoff))
    return result


def stage(folder, state, tasks, previous, *, source, guard, clock, deadline, dependent=False, formal_quotes=False):
    """只补尚未执行的项目。过时不再开启新工作，已核完的小组保留。"""
    if not deadline or clock() >= deadline:
        return {}
    binding = _binding(state, tasks)
    cutoff = datetime.fromisoformat(scope_of(state).cutoff)
    existing = state.get(MARKER) or dict(version=VERSION, binding=binding, groups={})
    _require(existing["version"] == VERSION and existing["binding"] == binding, "CONTRACT_CHANGED")
    groups = dict(existing["groups"])
    selected = [t for t in tasks if previous[task_key(t)]["status"] == WAIT]
    additions = {}

    def check():
        guard()
        if clock() >= deadline:
            raise _Closed

    order = ("quotes", "disclosures", "breadth", "account", "research")
    if dependent:
        from app.services import fund_008888_auto_account as account

        late = [t for t in selected if t["field"] in account.DEFERRED
                and "dependent_" + t["field"] not in groups]
        order = tuple("dependent_" + t["field"] for t in late)
    try:
        if dependent and order:
            # 只读一次同一账户、建议、评分和四期。逐项留原有独立凭证，验收仍逐项重读。
            check()
            checks = account.collect(source, state, late, guard=check)
            _require(checks.keys() <= {task_key(t) for t in late}, "UNKNOWN_FIELD")
        for group in order:
            if group in groups:
                continue
            check()
            if dependent:
                found = {key: value for key, value in checks.items() if "dependent_" + key[1] == group}
            else:
                requested = [t for t in selected if task_key(t) not in additions]
                found = _collect(group, source, state, requested, quotes=additions, guard=check, clock=clock)
            if not found:
                continue
            if group == "quotes" and formal_quotes:
                from app.services.fund_008888_auto_index import enroll

                _require(source == folder, "INDEX_DIRECTORY")
                found = enroll(folder, state, selected, found, check)
            check()
            check_storage()
            check()
            at = clock()
            if at >= deadline:
                break
            rows = _rows(folder, group, binding, selected, found, cutoff, at, write=True)
            _require(not additions.keys() & rows.keys(), "DUPLICATE")
            verified = sorted(k[1] for k, r in rows.items() if r["status"] in VERIFIED_SOURCE_RESULTS)
            groups[group] = dict(at=at.isoformat(), hashes={k[1]: digest(r) for k, r in rows.items()},
                                 verified=verified)
            additions.update(rows)
    except _Closed:
        pass
    if additions:
        state[MARKER] = dict(version=VERSION, binding=binding, groups=groups)
        state["checked_at"] = max(datetime.fromisoformat(state["checked_at"]),
                                  *(datetime.fromisoformat(r["attempted_at"]) for r in additions.values())).isoformat()
    return additions


def summary(rows):
    counts = Counter(row["status"] for row in rows)
    return dict(total=len(rows), verified=sum(counts[k] for k in VERIFIED_SOURCE_RESULTS),
                pending=sum(v for k, v in counts.items() if k not in VERIFIED_SOURCE_RESULTS and k != WAIT),
                unattempted=counts[WAIT])


def audit(directory, state, rows):
    """正式入口只从原目录重读。没有本地回执的旧批次按旧规则处理。"""
    if not state.get(MARKER) and not any(r.get("auto_receipt") for r in rows):
        return None
    catalog = read(directory / "supplement-catalog.json")
    _require(all(catalog.get(k) == identity(state)[k] for k in ("job_id", "window")), "CATALOG")
    return _audit(directory, state, catalog["tasks"], rows, source=directory)


def accept_replacements(directory, state, rows):
    """原派工模板可能保留自动标记。仅对提交了另一份新证据的待核项解除旧标记。"""
    if not state.get(MARKER):
        return
    prior = read(directory / "supplement-funds" / f"{CODE}.json")
    old = {task_key(r): r for r in prior["items"]}
    for row in rows:
        previous = old.get(task_key(row), {})
        if (previous.get("auto_receipt") == VERSION and previous["status"] not in VERIFIED_SOURCE_RESULTS
                and row.get("status") != WAIT and row.get("evidence_sha256") != previous.get("evidence_sha256")
                and row.get("observations") != previous.get("observations")
                and datetime.fromisoformat(row["attempted_at"]) > datetime.fromisoformat(previous["attempted_at"])):
            row.pop("auto_receipt", None)


def _audit(folder, state, tasks, rows, *, source):
    marker = state.get(MARKER)
    binding = _binding(state, tasks)
    _require(marker and marker["version"] == VERSION and marker["binding"] == binding, "MARKER")
    expected = {task_key(t): t for t in tasks}
    actual = {task_key(row): row for row in rows}
    _require(actual.keys() == expected.keys() and len(rows) == len(actual), "COVERAGE")
    cutoff = datetime.fromisoformat(scope_of(state).cutoff)
    tagged = set()
    for group, record in marker["groups"].items():
        at = datetime.fromisoformat(record["at"])
        _require(cutoff <= at <= datetime.fromisoformat(state["checked_at"]), "CLOCK")
        selected = [t for t in tasks if t["field"] in record["hashes"]]
        from app.services.fund_008888_auto_account import DEFERRED

        known = {"quotes", "disclosures", "breadth", "account", "research"}
        if len(selected) == 1 and selected[0]["field"] in DEFERRED:
            known.add("dependent_" + selected[0]["field"])
        _require(len(selected) == len(record["hashes"]) and selected and group in known, "FIELDS")
        passed = []
        for task in selected:
            row = actual[task_key(task)]
            name = task["field"]
            if row.get("auto_receipt") is None:
                # 只允许以更新的独立回执补交待核项，禁止改状态、沿用同份本地汇总。
                path = Path(row.get("evidence_ref", ""))
                _require(name not in record["verified"] and row["status"] != WAIT
                         and datetime.fromisoformat(row["attempted_at"]) > at
                         and not path.name.startswith("local-"), "STALE_REPLACEMENT")
                continue
            _require(name not in tagged and row["auto_receipt"] == VERSION
                     and row["attempted_at"] == record["at"] and digest(row) == record["hashes"][name], "ROW_CHANGED")
            tagged.add(name)
            _validate(folder, task, row, cutoff)
            if row["status"] in VERIFIED_SOURCE_RESULTS:
                passed.append(name)
        _require(sorted(passed) == record["verified"], "VERIFIED")
        if passed:
            inputs = {}
            if group == "breadth":
                for source_group in ("quotes", "disclosures"):
                    evidence = marker["groups"].get(source_group, {})
                    _require(evidence and datetime.fromisoformat(evidence["at"]) <= at, "BREADTH_TIME")
                    inputs.update({key: r for key, r in actual.items() if key[1] in evidence["verified"]})
            found = _collect(group, source, state, selected, quotes=inputs, guard=lambda: None, clock=now)
            if group == "account" or group.startswith("dependent_"):
                # 审阅期间，其他持仓结算也会改变组合分母。先核账户版本，不能把新摘要当成丢失的旧文件。
                for key, value in found.items():
                    if key[1] in passed:
                        prior = actual[key]["observations"].get("account_version")
                        _require(prior == value["observations"].get("account_version"), "ACCOUNT_CHANGED")
            if group == "quotes":
                from app.services.fund_008888_auto_index import QUOTE_POLICY, verify

                indexed = {key: row for key, row in actual.items()
                           if key[1] in passed and row.get("evidence_index_ref")}
                if (state.get("quote_policy") == QUOTE_POLICY
                        or folder.parent == PROJECT / ".local-runs" and state["checked_at"][:10] >= FIRST):
                    _require(len(indexed) == len(passed), "MISSING_INDEX")
                verify(state, indexed.values(), directory=folder)
                for key, row in indexed.items():
                    _require(key in found, "INDEX_SOURCE")
                    found[key] = dict(found[key], evidence_index_ref=row["evidence_index_ref"])
            refreshed = _rows(folder, group, binding, selected,
                              {k: v for k, v in found.items() if k[1] in passed}, cutoff, at, write=False)
            _require(len(refreshed) == len(passed) and all(actual[k] == row for k, row in refreshed.items()),
                     "SOURCE_CHANGED")
    _require(tagged == {r["field"] for r in rows if r.get("auto_receipt") is not None}, "UNBOUND")
    return summary(rows)


def publish(directory, state, *, dependent=False):
    """调用方持有本基金执行锁。只在新单基金原票下写回，已关闭的旧批次不补签。"""
    from app.services.fund_daily_budget import assert_daily_budget
    from app.services.fund_daily_commander import publish_material_rows
    from app.services.fund_daily_guard import collection_deadline
    from app.services.fund_daily_profiles import read_checklist_profile, save_fund_receipts_checklist
    from app.services.fund_daily_scope import SINGLE_HOLDING

    if (state.get("scope") != [CODE] or not state.get("research_runtime") or not state.get("f03_preparation")
            or state.get("scope_selection", {}).get("policy") != SINGLE_HOLDING
            or state["checked_at"][:10] < FIRST or state.get("status") == "CLOSED"):
        return None
    if dependent:
        if not state.get(MARKER):
            return None
    elif (state.get("status") != "READY_FOR_DISPATCH" or state.get(MARKER)
          or (directory / "commander.json").is_file()):
        return None
    deadline = collection_deadline(directory, state["window"])
    if not deadline or now() >= deadline:
        return None

    def guard():
        assert_daily_budget(directory, now())

    guard()
    catalog = read(directory / "supplement-catalog.json")
    ledger = directory / "supplement-funds" / f"{CODE}.json"
    prior = read(ledger)
    saved = read(directory / "run.json")
    binding = identity(state)
    source = read(directory / "source-rechecks.json")
    _require(identity(saved) == binding and state.get(MARKER) == saved.get(MARKER)
             and saved["status"] == state["status"] and all(
                 item[k] == binding[k] for item in (prior, catalog) for k in ("job_id", "window"))
             and prior["fund_code"] == CODE and prior["day"] == binding["day"]
             and source["job_id"] == binding["job_id"] and source["items"] == prior["items"], "LEDGER")
    tasks = catalog["tasks"]
    previous = {task_key(row): row for row in prior["items"]}
    _require(len(previous) == len(prior["items"]) == len(tasks)
             and previous.keys() == {task_key(t) for t in tasks}, "COVERAGE")
    updated = dict(state)
    if not dependent:
        from app.services.fund_008888_auto_index import QUOTE_POLICY

        updated["quote_policy"] = QUOTE_POLICY
    added = stage(directory, updated, tasks, previous, source=directory, guard=guard,
                  clock=now, deadline=deadline, dependent=dependent, formal_quotes=not dependent)
    if not added:
        return None
    rows = [added.get(k, row) for k, row in previous.items()]
    guard()
    _require(read(directory / "run.json") == saved and read(ledger) == prior
             and read(directory / "supplement-catalog.json") == catalog, "RACE")
    profile = read_checklist_profile(directory, CODE)
    check_storage()
    guard()
    publish_material_rows(directory, updated, catalog, rows, preserve_status=True)
    save_fund_receipts_checklist(directory, CODE, profile, updated["window"], binding["day"], rows)
    _require(read(ledger)["items"] == rows and read(directory / "source-rechecks.json")["items"] == rows
             and read(directory / "run.json")[MARKER] == updated[MARKER], "PUBLISH_READBACK")
    state.update(updated)
    return summary(rows)
