"""建议单独核对本人当前份额和同轮交易条件。未核实的销售页面及上次建议不能替代本轮原件。"""

import json
from copy import deepcopy
from datetime import datetime
from hashlib import sha256

from app.services.direction_1d_protocol import ZONE, canonical, digest
from app.services.fund_008888_account import trade_review_active
from app.services.fund_daily_analysis import PERIODS
from app.services.fund_daily_budget import assert_daily_budget
from app.services.fund_daily_commander import identity
from app.services.fund_daily_evidence import _original_path, _public_source, _raw_bytes, validate_supplement_sources
from app.services.fund_daily_profiles import VERIFIED_SOURCE_RESULTS
from app.services.fund_daily_quality import CROSS_MARKET_FIELDS
from app.services.fund_daily_refresh import validate_reuse
from app.services.fund_daily_supplements import task_key
from app.services.fund_evidence_index import stamp
from app.services.fund_exposure_common import PROJECT, read, save
from app.services.fund_f03_preparation import scope_of
from app.services.fund_f03_us import _execution
from app.services.fund_pilot_analysis import exposure
from app.services.material_file_access import original_bytes, physical_path


def _require(ok, reason):
    if not ok:
        raise ValueError("READY_EXECUTION_" + reason)


def _conditions(directory, scope, cutoff, at):
    code = scope.fund_code
    run = directory / "run.json"
    catalog = directory / "supplement-catalog.json"
    ledger = directory / "supplement-funds" / f"{code}.json"
    if not all(physical_path(p).is_file() for p in (run, catalog, ledger)):
        return None
    state = read(run)
    _require(scope_of(state).keys() == scope.keys(), "RUN")
    tasks, receipts = read(catalog), read(ledger)
    _require(all(d["job_id"] == scope.batch_id and d["window"] == state["window"] for d in (tasks, receipts)),
             "BATCH")
    entries = [r for r in receipts["items"] if r["field"] == "advice_conditions"]
    if not entries:
        return None
    row = entries[0]
    matches = [t for t in tasks["tasks"] if task_key(t) == task_key(row)]
    _require(len(entries) == len(matches) == 1 and row["fund_code"] == code, "CATALOG")
    if row["status"] not in VERIFIED_SOURCE_RESULTS or not row.get("evidence_sha256"):
        return None
    attempted = datetime.fromisoformat(row["attempted_at"])
    _require(cutoff <= attempted <= at and attempted.astimezone(ZONE).date() == cutoff.date(), "TIME")
    path = (PROJECT / row["evidence_ref"]).resolve()
    _require(path.is_relative_to(PROJECT.parent)
             and not path.is_relative_to((directory / "supplement-funds").resolve()), "PROOF_PATH")
    original = original_bytes(path)
    _require(sha256(original).hexdigest() == row["evidence_sha256"], "PROOF_CHANGED")
    validate_supplement_sources(row, code, None, path, original)
    validate_reuse(directory, matches[0], row, cutoff)
    # 既有补件可仅有文字说明。执行必须读到同份额、同轮、有结构的原件，不从摘要猜测限制。
    try:
        proof = json.loads(original)
    except (UnicodeDecodeError, ValueError):
        return None
    if isinstance(proof, dict) and set(proof) == {"payload", "hash"}:
        _require(digest(proof["payload"]) == proof["hash"], "PROOF_HASH")
        proof = proof["payload"]
    if not isinstance(proof, dict) or not (proof.get("trade_conditions") or proof.get("periods")):
        return None
    _require(proof["job_id"] == scope.batch_id and proof["fund_code"] == code
             and stamp(proof["cutoff"]) == scope.keys()["cutoff"]
             and proof["owner_scope"] == scope.owner_hash, "PROOF_BINDING")
    if trade_review_active(code, cutoff):
        _require(proof.get("sources_hash") == digest(row.get("public_sources")), "SOURCE_BINDING")
    return proof, row["evidence_sha256"], attempted, _originals(row, code, attempted, cutoff=cutoff)


def _originals(row, code, attempted, *, cutoff=None):
    originals = {}
    for source in row.get("public_sources") or []:
        _public_source(source, code, attempted)
        location, sha = _original_path(source)
        _require(sha != row["evidence_sha256"], "SELF_REFERENCE")
        _raw_bytes(location, sha)
        if trade_review_active(code, cutoff or attempted):
            _require(sha not in originals or source == originals[sha], "SOURCE_CONFLICT")
        originals[sha] = source
    return originals


def _source_matches(item, originals, code):
    source = originals.get(item.get("source_ref"))
    if not source:
        return False
    _public_source(source, code, datetime.fromisoformat(item["checked_at"]))
    if code == "017437":
        _require(stamp(source["published_at"]) == stamp(item["published_at"]), "PUBLICATION")
    return True


def _positions(held, scope, at):
    """保留按披露能确认的交集；未知权重留空，不能按无重叠处理。"""
    positions = []
    for fund, row in held.items():
        disclosed = exposure(fund, at)
        weights = {x["security"]: x["combined_pct"] for x in disclosed["watch"] if x["combined_pct"] is not None}
        if fund == "008888" and not weights:
            return None
        positions.append(dict(fund_code=fund, owner_hash=scope.owner_hash, shares=row["shares"],
                              version=digest([row["version"], disclosed]), checked_at=at.isoformat(), weights=weights))
    return positions


def execution(directory, scope, held, cutoff, clock):
    verified = _conditions(directory, scope, cutoff, clock()) if scope.fund_code in held else None
    current = _checked(scope, held, cutoff, clock, verified)
    if scope.fund_code != "008888" or verified or current.get("pending") != ["advice_conditions"]:
        return current
    from app.services.fund_008888_research_estimate import evidence

    # 保留渠道待核状态。公开条款仅能补充研究建议，不能替代已提交但不合格的渠道凭证。
    at = clock()
    estimate = evidence(directory, scope, held, cutoff, at)
    if not estimate:
        return current
    positions = _positions(held, scope, at)
    if positions is None:
        return dict(current, pending=["advice_conditions", "disclosed_overlap"])
    versions = {row["fund_code"]: (row["version"], row["shares"], row["weights"]) for row in positions}
    return dict(current, positions=positions, research_estimate=estimate, advice_as_of=clock().isoformat(),
                business_version=digest([held, estimate, versions]))


def _checked(scope, held, cutoff, clock, verified):
    code = scope.fund_code
    current = dict(owner_scope=scope.owner_hash, binding=digest(scope.keys()), business_version=digest(held))
    if code not in held:
        return dict(current, advice_as_of=clock().isoformat(), pending=["NO_POSITIVE_POSITION"])
    if (code == "008888" or trade_review_active(code, cutoff)) and held[code].get("pending"):
        return dict(current, advice_as_of=clock().isoformat(), pending=[*held[code]["pending"], "advice_conditions"])
    if not verified:
        return dict(current, advice_as_of=clock().isoformat(), pending=["advice_conditions"])
    proof, proof_hash, attempted, originals = verified
    if proof.get("ledger_hash") != current["business_version"]:
        return dict(current, advice_as_of=clock().isoformat(), pending=["advice_ledger", "advice_conditions"])
    if code == "017437":
        current["periods"] = proof.get("periods", {})
        missing = []
        for period in PERIODS:
            for field in CROSS_MARKET_FIELDS:
                item = current["periods"].get(period, {}).get("cross_market", {}).get(field) or {}
                if item.get("status") != "VERIFIED" or not (
                    item.get("source_ref") == current["business_version"] if field == "overlap"
                    else _source_matches(item, originals, code)
                ):
                    missing.append(period + "." + field)
                    continue
                _execution(current, period, field, attempted, cutoff)
        if missing:
            return dict(current, advice_as_of=clock().isoformat(), pending=missing)
    else:
        conditions = proof.get("trade_conditions") or {}
        if conditions.get("verified") is not True or not _source_matches(conditions, originals, code):
            return dict(current, advice_as_of=clock().isoformat(), pending=["advice_conditions"])
        _require(conditions["fund_code"] == code and cutoff <= datetime.fromisoformat(conditions["checked_at"])
                 <= attempted, "TRADE_CONDITIONS")
        current["trade_conditions"] = conditions
        if trade_review_active(code, cutoff):
            from app.services.fund_008888_account import trade_gaps

            gaps = trade_gaps(conditions, originals, cutoff, _source_matches, code=code)
            if gaps:
                return dict(current, advice_as_of=clock().isoformat(), pending=gaps)
        if code == "008888":
            current["positions"] = _positions(held, scope, clock())
            if current["positions"] is None:
                return dict(current, advice_as_of=clock().isoformat(), pending=["disclosed_overlap"])
    versions = current.get("positions")
    if code == "008888" and trade_review_active(code, cutoff):
        # 读回时刻保留在回执内，不把每次检查的新时间当作持仓变动。
        versions = {row["fund_code"]: (row["version"], row["shares"], row["weights"]) for row in versions}
    current["business_version"] = digest([held, proof_hash, versions])
    return dict(current, advice_as_of=clock().isoformat())


def stage_conditions(directory, scope, held, cutoff, clock, *, receipt, terms, public_sources, summary):
    """从已审阅的本轮完整工单生成新证明。原始网页只引用，不覆写、复制或自动核准。"""
    directory = directory.resolve()
    at = clock()
    _require(directory.parent == PROJECT / ".local-runs" and cutoff <= at
             and at.astimezone(ZONE).date() == cutoff.date(), "DIRECTORY")
    assert_daily_budget(directory, at)
    result, proof, raw, path = _reviewed_conditions(directory, scope, held, cutoff, clock, at, receipt=receipt,
                                                    terms=terms, public_sources=public_sources, summary=summary)
    assert_daily_budget(directory, clock())
    _save_conditions(path, proof, raw)
    return result


def _reviewed_conditions(directory, scope, held, cutoff, clock, at, *, receipt, terms, public_sources, summary):
    """校验原件、账本及全部工单，只返回候选数据。目录和运行预算由各入口单独把关。"""
    code = scope.fund_code
    state = read(directory / "run.json")
    catalog = read(directory / "supplement-catalog.json")
    _require(scope_of(state).keys() == scope.keys() and receipt.get("identity") == identity(state)
             and receipt["fund_code"] == code and receipt.get("reviewed_by", "").strip()
             and catalog["job_id"] == scope.batch_id and catalog["window"] == state["window"], "RECEIPT_SCOPE")
    result = deepcopy(receipt)
    index = {task_key(t): t for t in catalog["tasks"]}
    rows = {task_key(row): row for row in result["items"]}
    _require(len(rows) == len(result["items"]) == len(index) == len(catalog["tasks"])
             and rows.keys() == index.keys() and all(k[0] == code for k in rows), "COVERAGE")
    selected = [k for k in rows if k[1] == "advice_conditions"]
    _require(len(selected) == 1 and code in held and isinstance(summary, str) and summary.strip()
             and isinstance(public_sources, list) and public_sources, "INPUTS")
    key = selected[0]
    kind = "periods" if code == "017437" else "trade_conditions"
    _require(set(terms) == {kind}, "TERMS")
    proof = dict(job_id=scope.batch_id, owner_scope=scope.owner_hash, cutoff=scope.cutoff, fund_code=code,
                 ledger_hash=digest(held), **terms)
    if trade_review_active(code, cutoff):
        proof["sources_hash"] = digest(public_sources)
    if code == "017437":
        _require(set(proof[kind]) == set(PERIODS), "PERIODS")
        for period in proof[kind].values():
            _require(set(period) == {"cross_market"} and set(period["cross_market"]) == set(CROSS_MARKET_FIELDS),
                     "FIELDS")
    raw = canonical(dict(hash=digest(proof), payload=proof)).encode()
    _require(len(raw) <= 96 * 1024, "PROOF_SIZE")
    sha = sha256(raw).hexdigest()
    path = directory / "worker-evidence" / code / "advice" / f"{sha}.json"
    _require(path.resolve() == path, "PROOF_PATH")
    row = rows[key]
    # 有本轮正式渠道原件后，替换初始化时的待核说明，不沿用自动核验标记。
    row.pop("auto_receipt", None)
    row.update(status="NEW_VERIFIED", attempted_at=at.isoformat(), attempted_source="本轮已核交易原件和本人账本",
               summary=summary, next_source="交易条件变化时重新核对原件和账户版本", evidence_ref=str(path),
               evidence_sha256=sha, public_sources=public_sources, observations=dict(job_id=scope.batch_id,
               fund_code=code, field=key[1], cutoff=scope.cutoff, record=sha))
    if code == "017437":
        # 旧清单只认逐项核查状态。若各周期内容不同，完整细节仍留在四周期证明内。
        row["observations"]["cross_market"] = {
            field: dict(status="VERIFIED", source=sha, result="；".join(
                f"{p} {proof[kind][p]['cross_market'][field]['result']}" for p in PERIODS))
            for field in CROSS_MARKET_FIELDS}
    validate_supplement_sources(row, code, None, path, raw)
    validate_reuse(directory, index[key], row, cutoff)
    verified = (proof, sha, at, _originals(row, code, at, cutoff=cutoff))
    _require(not _checked(scope, held, cutoff, clock, verified).get("pending"), "INCOMPLETE")
    return result, proof, raw, path


def _save_conditions(path, proof, raw):
    # Windows 长路径必须与实际写入、读回使用同一路径。并发生成同名证明也要逐字节复核。
    if not physical_path(path).exists():
        try:
            save(path, proof, share_materials=False)
        except FileExistsError:
            if not physical_path(path).is_file():
                raise
    _require(original_bytes(path) == raw, "PROOF_READBACK")
