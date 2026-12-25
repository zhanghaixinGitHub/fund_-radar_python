"""正式采用第二版分析：本机显式发布、数据库追加留档、页面只读公共字段。"""

import copy
import hashlib
import json
import os
import re
from collections import Counter
from datetime import date, datetime, time
from pathlib import Path
from uuid import uuid4

from sqlalchemy import text

from app.db.session import get_engine
from app.services.daily_shared_inputs import FORMAT as SHARED_INPUT_FORMAT
from app.services.daily_shared_inputs import shared_reads
from app.services.direction_1d_protocol import ZONE, canonical, digest, label
from app.services.fund_daily_analysis import analysis_pass
from app.services.fund_exposure_common import read
from app.services.material_file_access import physical_path
from app.services.material_packet_storage import FORMAT as TEXT_REFERENCE_FORMAT
from app.services.prediction_review_v2 import policy_v2
from app.services.prediction_trial_v2 import current_holdings, storage_check
from app.services.shared_material_packages import FORMAT as SHARED_MATERIAL_FORMAT

PROJECT = Path(__file__).resolve().parents[2]
SOURCE_ROOT = PROJECT / ".local-runs"
HORIZONS = ("T1", "T5_V1", "T20_V1", "M6_V1")
VERSION = "COMPREHENSIVE_REVIEW_V2"
MAX_SOURCE_BYTES = 64 * 1024 * 1024


def _stamp(value):
    result = datetime.fromisoformat(value)
    if result.tzinfo is None:
        raise ValueError("V2_PUBLICATION_TIMEZONE_REQUIRED")
    return result.astimezone(ZONE)


def _load(path, cache):
    path = Path(path).resolve()
    if not path.is_relative_to(SOURCE_ROOT.resolve()):
        raise ValueError("V2_PUBLICATION_SOURCE_OUTSIDE_WORKSPACE")
    key = str(path)
    if key not in cache:
        source = physical_path(path)
        if source.stat().st_size > MAX_SOURCE_BYTES:
            raise ValueError("V2_PUBLICATION_SOURCE_TOO_LARGE")
        raw = source.read_bytes()
        value = json.loads(raw.decode("utf-8-sig"))
        if isinstance(value, dict) and "hash" in value and "payload" in value:
            if digest(value["payload"]) != value["hash"]:
                raise ValueError("V2_PUBLICATION_ENVELOPE_HASH_MISMATCH")
            value = value["payload"]
            # 正式发布按还原后的资料核对内容摘要，同时保留磁盘上引用文件的字节摘要。
            if isinstance(value, dict) and value.get("storage_format") in (
                SHARED_INPUT_FORMAT, SHARED_MATERIAL_FORMAT, TEXT_REFERENCE_FORMAT,
            ):
                value = read(path)
        cache[key] = (value, hashlib.sha256(raw).hexdigest())
    return cache[key][0]


def _strings(value):
    if isinstance(value, str):
        return [value] if value.strip() else []
    if isinstance(value, list):
        return list(dict.fromkeys(item for item in value if isinstance(item, str) and item.strip()))
    return []


def _case_source(row, source):
    if row["source"]["kind"] == "ORIGINAL_RESULT":
        return source
    matches = [
        a
        for a in source.get("assessments", [])
        if a.get("fund_code") == row["fund_code"] and a.get("horizon") == row["horizon"]
    ]
    if len(matches) != 1:
        raise ValueError("V2_PUBLICATION_ASSESSMENT_NOT_UNIQUE")
    return matches[0]


def _public_period(row, assessment, original, source, reviewed_at):
    review = assessment.get("review", {})
    period_review = assessment.get("period_assessment", {})
    period = row["period"]
    decision = "ABSTAIN" if row["decision"] == "BLOCKED" else row["decision"]
    primary = assessment.get("primary_driver") or period_review.get("primary_driver")
    counter = assessment.get("counter_tradeoff") or period_review.get("counter_tradeoff") or review.get("tradeoff")
    conditions = _strings(
        assessment.get("reversal_conditions")
        or assessment.get("change_conditions")
        or review.get("change_conditions")
        or review.get("recovery_conditions")
    )
    limitations = _strings(assessment.get("limitations"))
    limitations += _strings(
        assessment.get("remaining")
        or assessment.get("remaining_specific")
        or assessment.get("missing_effect")
        or period_review.get("missing_effect")
    )
    if row["decision"] == "BLOCKED":
        limitations += _strings(period.get("reason")) or ["本周期日期或资料尚未核齐，暂不判断。"]
    if period.get("end_date_basis") == "CALENDAR_MONTH":
        limitations.append("目标日按六个自然月计算，不要求当天交易；到期按目标日或之前最近估值日的真实净值核对，缺该日净值时等待。")
    if not primary or not counter or not conditions:
        raise ValueError("V2_PUBLICATION_REASON_OR_CONDITIONS_MISSING")
    source_cutoff = (
        assessment.get("information_cutoff")
        or assessment.get("source_cutoff")
        or source.get("source_cutoff")
        or source.get("as_of")
        or source.get("created_at")
        or source.get("reviewed_at")
        or reviewed_at
    )
    source_cutoff = _stamp(source_cutoff).isoformat()
    conditional = row["horizon"] == "M6_V1" and (
        period.get("end_date") is None or assessment.get("output_kind") == "CONDITIONAL_OUTLOOK"
    )
    estimate = review.get("estimated_target") if assessment.get("output_kind") == "ESTIMATED_OUTLOOK" else None
    if conditional and period.get("end_date") is not None:
        raise ValueError("V2_PUBLICATION_CONDITIONAL_END_DATE_INVALID")
    nominal = period.get("nominal_end_date")
    if conditional and nominal is None:
        from app.services.prediction_contract import add_months

        nominal = str(add_months(date.fromisoformat(period["base_date"]), 6))
    result = {
        "horizonId": row["horizon"],
        "decision": decision,
        "kind": "ESTIMATED_OUTLOOK" if estimate else "CONDITIONAL_OUTLOOK" if conditional else "DATED_ANALYSIS",
        "confidence": "LOW",
        "baseNavDate": period["base_date"],
        "startDate": period["start_date"],
        "endDate": period.get("end_date"),
        **({"estimatedEndDate": estimate["day"], "estimatedEndDateBasis": estimate["basis"]} if estimate else {}),
        "nominalEndDate": nominal,
        "endDateBasis": period.get("end_date_basis"),
        "outcomeRule": period.get("outcome_rule"),
        "analysisAt": reviewed_at,
        "sourceCutoff": source_cutoff,
        "summary": assessment.get("summary") or primary,
        "primaryReason": primary,
        "counterReason": counter,
        "conditions": conditions,
        "limitations": list(dict.fromkeys(limitations)),
        "awaitingReason": ("；".join(limitations) or "正反因素尚未形成明确优势，暂不判断。")
        if decision == "ABSTAIN"
        else "官方未来日历尚未核齐，保留半年条件展望。"
        if conditional
        else None,
        "originallyForecast": (
            row["horizon"] == "T1"
            and row["source"]["kind"] == "ORIGINAL_RESULT"
            and original["decision"] in {"UP", "DOWN"}
        ),
        "excludedFromAccuracy": True,
    }
    return result


def _check_raw_receipts(verification, cache):
    for receipt in verification.get("raw_receipt_checks", []):
        path = Path(receipt["path"]).resolve()
        if not path.is_relative_to(SOURCE_ROOT.resolve()):
            raise ValueError("V2_PUBLICATION_RECEIPT_PATH_INVALID")
        if receipt["scheme"] == "PAYLOAD":
            actual = digest(_load(path, cache))
        else:
            with path.open("rb") as stream:
                actual = hashlib.file_digest(stream, "sha256").hexdigest()
        if actual != receipt["hash"]:
            raise ValueError("V2_PUBLICATION_RAW_RECEIPT_CHANGED")


def prepare_release(ledger_path: Path, *, holdings=None, clock=None):
    """复用已验收的研究，不生成新方向；把本机依据封入可审计正式档案。"""
    clock = clock or datetime.now(ZONE)
    cache = {}
    ledger_path = Path(ledger_path).resolve()
    ledger = _load(ledger_path, cache)
    manifest = _load(ledger_path.parent / "case-manifest.json", cache)
    if digest(manifest) != ledger["parent_manifest_hash"]:
        raise ValueError("V2_PUBLICATION_MANIFEST_MISMATCH")
    parent = _load(manifest["parent_ledger_path"], cache)
    original = _load(manifest["original_summary_path"], cache)
    if digest(parent) != manifest["parent_ledger_hash"] or digest(original) != manifest["original_summary_hash"]:
        raise ValueError("V2_PUBLICATION_PARENT_HASH_MISMATCH")
    verification = ledger["verification"]
    if (
        verification.get("old_36_results_unchanged") is not True
        or verification.get("previous_23_ledger_unchanged") is not True
        or verification.get("exact_reading_spans_checked", 0) <= 0
        or verification.get("passed_related_tests", 0) <= 0
        or verification.get("storage_check", {}).get("count") != 0
    ):
        raise ValueError("V2_PUBLICATION_PREVIOUS_VERIFICATION_INCOMPLETE")
    rows = ledger["latest_36"]
    codes = {r["fund_code"] for r in rows}
    if (
        len(rows) != 36
        or len(codes) != 9
        or len({(r["fund_code"], r["horizon"]) for r in rows}) != 36
        or any({r["horizon"] for r in rows if r["fund_code"] == c} != set(HORIZONS) for c in codes)
    ):
        raise ValueError("V2_PUBLICATION_36_UNIQUE_CASES_REQUIRED")
    if any(not re.fullmatch(r"[0-9]{6}", c) for c in codes):
        raise ValueError("V2_PUBLICATION_FUND_CODE_INVALID")
    inventory = holdings if holdings is not None else current_holdings()
    if inventory["owner_hash"] != manifest["owner_hash"] or not codes <= set(inventory["scope"]):
        raise ValueError("V2_PUBLICATION_CURRENT_OWNER_OR_HOLDINGS_MISMATCH")
    originals = {}
    policy = policy_v2()
    policy_hash = digest(policy)
    for old in original["results"]:
        record = _load(old["result_path"], cache)
        if digest(record) != old["result_hash"] or record["policy_hash"] != policy_hash:
            raise ValueError("V2_PUBLICATION_ORIGINAL_RESULT_OR_POLICY_CHANGED")
        originals[record["fund_code"], record["horizon"]] = record
    if set(originals) != {(r["fund_code"], r["horizon"]) for r in rows}:
        raise ValueError("V2_PUBLICATION_ORIGINAL_CASE_SET_MISMATCH")
    # 原件和引文的深验收已经留档；这里逐一重核其内容摘要，防止验收后被替换。
    _check_raw_receipts(verification, cache)
    views, cases, packets = {}, [], {}
    for row in rows:
        if row["decision"] not in {"UP", "DOWN", "ABSTAIN"} or row["confidence"] != "LOW":
            raise ValueError("V2_PUBLICATION_DECISION_INVALID")
        old = originals[row["fund_code"], row["horizon"]]
        if digest(old) != row["original_result_hash"]:
            raise ValueError("V2_PUBLICATION_ORIGINAL_RESULT_MISMATCH")
        source = _load(row["source"]["path"], cache)
        if digest(source) != row["source"]["hash"]:
            raise ValueError("V2_PUBLICATION_SOURCE_HASH_MISMATCH")
        assessment = _case_source(row, source)
        if assessment["decision"] != row["decision"] or assessment["confidence"] != "LOW":
            raise ValueError("V2_PUBLICATION_SOURCE_DECISION_MISMATCH")
        period, old_period = row["period"], old["period"]
        if any(period.get(k) != old_period.get(k) for k in ("base_date", "start_date")):
            raise ValueError("V2_PUBLICATION_PERIOD_IDENTITY_CHANGED")
        if period.get("end_date") != old_period.get("end_date"):
            # 唯一日期修复必须指向已验收、与总回执绑定的官方日历；其他周期复用原验收。
            evidence = _load(period["source_path"], cache)
            if (
                digest(evidence) != period["source_hash"]
                or digest(evidence) != verification["calendar_verification_hash"]
                or evidence["periods"][row["horizon"]]["endDate"] != period["end_date"]
            ):
                raise ValueError("V2_PUBLICATION_PERIOD_REPAIR_MISMATCH")
        reviewed = (
            assessment.get("reviewed_at")
            or assessment.get("research_at")
            or assessment.get("evaluated_at")
            or source.get("reviewed_at")
            or source.get("created_at")
        )
        reviewed = _stamp(reviewed)
        if reviewed > clock or _stamp(ledger["created_at"]) > clock:
            raise ValueError("V2_PUBLICATION_FUTURE_REVIEW_TIME")
        code = row["fund_code"]
        view = views.setdefault(
            code,
            {
                "fundCode": code,
                "reviewedAt": reviewed.isoformat(),
                "marketAsOf": row["period"]["base_date"],
                "periods": [],
            },
        )
        if view["marketAsOf"] != row["period"]["base_date"]:
            raise ValueError("V2_PUBLICATION_BASE_DATE_MISMATCH")
        view["reviewedAt"] = max(_stamp(view["reviewedAt"]), reviewed).isoformat()
        view["periods"].append(_public_period(row, assessment, old, source, reviewed.isoformat()))
        cases.append(
            {
                "case": row,
                "analysis": assessment,
                "original_record": old,
                "original_source_cutoff": old.get("source_cutoff"),
                "source_hash": digest(source),
            }
        )
        # 原始数值放在JSON字符串中，避免JSONB把-0.0归一为0.0后破坏原件摘要。
        packets[digest(source)] = {"canonical_json": canonical(source)}
    for view in views.values():
        view["periods"].sort(key=lambda r: HORIZONS.index(r["horizonId"]))
    archive = {
        "version": VERSION,
        "policy": policy,
        "policy_hash": policy_hash,
        "ledger": ledger,
        "manifest": manifest,
        "cases": cases,
        "source_packets": packets,
        "source_receipts": [
            {"path": k, "file_sha256": v[1], "payload_hash": digest(v[0])} for k, v in sorted(cache.items())
        ],
        "owner_audit": {"owner_hash": inventory["owner_hash"], "current_fund_codes": sorted(inventory["scope"])},
        "excluded_from_accuracy": True,
    }
    content_hash = digest(archive)
    return {
        "version": VERSION,
        "policyHash": policy_hash,
        "contentHash": content_hash,
        "archive": archive,
        "views": views,
        "summary": {
            "records": len(cases),
            "funds": len(views),
            "decisions": dict(Counter(r["decision"] for r in rows)),
            "t1RetrospectivesAtAdoption": sum(r["horizon"] == "T1" for r in rows),
            "excludedFromAccuracy": True,
        },
    }


def adopt_release(ledger_path: Path, *, adopt=False):
    """默认预览；显式采用才追加数据库记录，不触碰旧预测和准确率。"""
    prepared = prepare_release(ledger_path)
    return _publish(prepared, adopt=adopt)


def _check_live_reference_nav(connection, cases):
    from app.repositories import direction_1d as repo
    from app.services.fund_prediction_nav_identity import available_prediction_nav
    from app.services.prediction_window_v2 import publication_deadline

    timed = [case["workflow_identity"] for case in cases if case.get("workflow_identity", {}).get("deadline_at")]
    references = {
        case["case"]["fund_code"]: case["workflow_identity"]
        for case in cases
        if case.get("workflow_identity", {}).get("reference_nav_date")
    }
    if not references and not timed:
        return
    instant = connection.scalar(text("SELECT clock_timestamp()"))
    if any(instant >= publication_deadline(identity) for identity in timed):
        raise ValueError("V2_PUBLICATION_WINDOW_EXPIRED")
    if not references:
        return
    source_id = repo.source(connection)["source_id"]
    for profile in repo.profiles(connection, references):
        identity = references[profile["fund_code"]]
        deadline = publication_deadline(identity)
        if instant >= deadline:
            continue
        selected, _ = available_prediction_nav(
            connection, profile, source_id, date.fromisoformat(identity["base_date"]), instant
        )
        if selected != identity["reference_nav_date"]:
            raise ValueError("V2_PUBLICATION_REFERENCE_NAV_CHANGED")


def _verify_sources(archive):
    """提交新发布前重开引用文件及底层对象。读取历史发布无需原工作目录。"""
    receipts = archive.get("source_receipts")
    if not receipts:
        raise ValueError("V2_PUBLICATION_SOURCE_RECEIPTS_REQUIRED")
    strict = archive.get("publication_type") == "STRICT_V2_TRIAL"
    manifest_verified = False
    with shared_reads(fresh=True):
        # 旧研究台账的原件字节回执在 verification 下，并不一定出现在 JSON 文件清单中。
        _check_raw_receipts(archive.get("ledger", {}).get("verification", {}), {})
        for receipt in receipts:
            cache = {}
            path = Path(receipt["path"]).resolve()
            value = _load(path, cache)
            if cache[str(path)][1] != receipt["file_sha256"] or digest(value) != receipt["payload_hash"]:
                raise ValueError("V2_PUBLICATION_SOURCE_CHANGED_BEFORE_COMMIT")
            if strict and path.name == "manifest.json" and receipt["payload_hash"] == digest(archive["manifest"]):
                manifest_verified = True
                for entry in value["selection"]:
                    code = entry["fund_code"]
                    packet = _load(path.parent / "inputs" / (code + ".json"), {})
                    if digest(packet) != entry["packet_hash"]:
                        raise ValueError("V2_PUBLICATION_TRIAL_INPUT_CHANGED")
                    for period in packet["periods"].values():
                        source = period.get("source_path")
                        if source and digest(_load(source, {})) != period["source_hash"]:
                            raise ValueError("V2_PUBLICATION_PERIOD_SOURCE_CHANGED")
    if strict and not manifest_verified:
        raise ValueError("V2_PUBLICATION_MANIFEST_CHANGED")


def _publish(prepared, *, adopt=False, expected_current=None, daily_directory=None):
    if not adopt:
        return {"status": "PREVIEW", **{k: prepared[k] for k in ("version", "policyHash", "contentHash", "summary")}}

    def check_daily_gate():
        if daily_directory is not None:
            from app.services.fund_daily_budget import assert_daily_budget

            assert_daily_budget(daily_directory, datetime.now(ZONE))

    check_daily_gate()
    storage_check(
        prepared["archive"].get("ledger", {}).get("created_at") or prepared["archive"]["manifest"]["captured_at"]
    )
    current = current_holdings()
    if current["owner_hash"] != prepared["archive"]["owner_audit"]["owner_hash"] or not set(prepared["views"]) <= set(
        current["scope"]
    ):
        raise ValueError("V2_PUBLICATION_HOLDINGS_CHANGED_BEFORE_ADOPTION")
    with get_engine().begin() as connection:
        from app.services.prediction_release_evidence import ReleaseEvidence

        connection.execute(text("SELECT pg_advisory_xact_lock(hashtext('prediction_review_v2_release'))"))
        check_daily_gate()
        for code, expected in (expected_current or {}).items():
            active = _active(connection, code)
            if active is None or str(active["release_id"]) != expected:
                raise ValueError("V2_PUBLICATION_PRIOR_RELEASE_CHANGED")
        _check_live_reference_nav(connection, prepared["archive"]["cases"])
        release_id = uuid4()
        evidence = ReleaseEvidence(connection)
        stored = (
            connection.execute(
                text("SELECT * FROM prediction_review_v2_release WHERE content_hash=:hash"),
                {"hash": prepared["contentHash"]},
            ).mappings().first()
        )
        if stored is None:
            archive = prepared["archive"]
            # 回切只影响新写，已有引用仍按原版本读。默认沿用现有共享路径。
            if (os.getenv("FUND_RELEASE_SHARED_WRITES", "1") == "1"
                    and connection.scalar(text("SELECT to_regclass('prediction_release_evidence')")) is not None):
                archive = evidence.write_archive(archive)
            archive_json, views_json = canonical(archive), canonical(prepared["views"])
            # 大资料拆分和写证据可能跨过截止时间。正式行入库前再用数据库时钟校验。
            _check_live_reference_nav(connection, prepared["archive"]["cases"])
            check_daily_gate()
            stored = connection.execute(
                text("""INSERT INTO prediction_review_v2_release
              (release_id,version,policy_hash,content_hash,archive,views)
              VALUES(:id,:version,:policy,:hash,CAST(:archive AS jsonb),CAST(:views AS jsonb))
              ON CONFLICT(content_hash) DO NOTHING RETURNING *"""),
                {
                    "id": release_id,
                    "version": VERSION,
                    "policy": prepared["policyHash"],
                    "hash": prepared["contentHash"],
                    "archive": archive_json,
                    "views": views_json,
                },
            ).mappings().first()
            if stored is None:
                # 非协作写入者抢先发布时，不允许留下无引用的证据对象。
                raise ValueError("V2_PUBLICATION_CONCURRENT_INSERT_RETRY")
        restored = evidence.read_archive(stored["archive"])
        if digest(restored) != prepared["contentHash"] or stored["views"] != prepared["views"]:
            raise ValueError("V2_PUBLICATION_DATABASE_READBACK_MISMATCH")
        # 读回期间到点或原票据变更也要回滚，同一事务内的证据与正式结果一起撤回。
        check_daily_gate()
        if (stored["version"] != VERSION or stored["policy_hash"] != prepared["policyHash"]
                or restored.get("version", VERSION) != VERSION
                or restored.get("policy_hash", prepared["policyHash"]) != prepared["policyHash"]):
            raise ValueError("V2_PUBLICATION_STORED_VERSION_MISMATCH")
        reused = stored["release_id"] != release_id
        storage = evidence.receipt(stored["archive"], restored, stored["views"], reused=reused)
        if not reused:
            _verify_sources(restored)
            _check_live_reference_nav(connection, prepared["archive"]["cases"])
        check_daily_gate()
    # 先提交并读回正式结果，再完成同一期的新请求；重复采用也可补完先前中断的进度。
    from app.services.prediction_review_v2_requests import complete_from_release

    check_daily_gate()
    complete_from_release(prepared, stored["release_id"], stored["adopted_at"])
    return {
        "status": "ADOPTED",
        "version": VERSION,
        "releaseId": str(stored["release_id"]),
        "adoptedAt": stored["adopted_at"].isoformat(),
        "policyHash": prepared["policyHash"],
        "contentHash": prepared["contentHash"],
        "reused": reused,
        "storage": storage,
        "summary": prepared["summary"],
    }


def _active(connection, fund_code=None, deadline=None):
    # 统一启动迁移前的只读检查允许尚无新表；其他数据库错误原样上报。
    if connection.scalar(text("SELECT to_regclass('prediction_review_v2_release')")) is None:
        return None
    where = "WHERE views ? :code" if fund_code is not None else ""
    params = {"code": fund_code} if fund_code is not None else {}
    if deadline is not None:
        where += """ AND adopted_at < :cutoff AND EXISTS (
            SELECT 1 FROM jsonb_array_elements(archive->'cases') AS item
            WHERE item->'case'->>'fund_code' = :code
              AND item->'workflow_identity'->>'deadline_at' = :deadline
              AND item->'workflow_identity'->>'ex_ante_eligible' = 'true'
        )"""
        params.update(deadline=deadline, cutoff=datetime.fromisoformat(deadline))
    return (
        connection.execute(
            text(f"""SELECT release_id,version,policy_hash,adopted_at,views
      FROM prediction_review_v2_release {where} ORDER BY adopted_at DESC,release_id DESC LIMIT 1"""),
            params,
        )
        .mappings()
        .first()
    )


def adoption_status():
    """正式入口按数据库采用记录判断版本；不靠版本字符串或本机试验文件。"""
    with get_engine().connect() as connection:
        row = _active(connection)
    if row is None:
        return None
    return {
        "version": row["version"],
        "policyHash": row["policy_hash"],
        "adoptedAt": row["adopted_at"].isoformat(),
        "releaseId": str(row["release_id"]),
    }


def public_view(view, adopted_at, *, clock=None):
    """读取只改变展示种类；不改原分析时刻、方向和旧记录。"""
    result = copy.deepcopy(view)
    result["adoptedAt"] = adopted_at.isoformat() if isinstance(adopted_at, datetime) else adopted_at
    clock = clock or datetime.now(ZONE)
    for period in result["periods"]:
        # 页面使用日常中文；原审阅及其校验值仍留在只追加的审计原文中。
        def display_text(value):
            if not isinstance(value, str):
                return value
            value = re.sub(r"(?<![A-Za-z0-9_])LOW(?![A-Za-z0-9_])", "低把握", value)
            return value.replace("CONDITIONAL_OUTLOOK", "半年条件展望").replace(
                "本项不是ASSET_INCOME收益模型", "不能按利息收入推算回报"
            )

        for field in ("summary", "primaryReason", "counterReason", "awaitingReason"):
            if field in period:
                period[field] = display_text(period[field])
        for field in ("conditions", "limitations"):
            period[field] = [display_text(value) for value in period.get(field, [])]
        if period["horizonId"] == "T1":
            end = period.get("endDate") or period.get("startDate")
            ended = end and clock >= datetime.combine(datetime.fromisoformat(end).date(), time(15), ZONE)
            if ended or period.get("kind") == "RETROSPECTIVE":
                period["kind"] = "RETROSPECTIVE"
                note = "这个一日分析的旧区间已经结束，仅供回看，不是下一交易日预测。"
                if note not in period["limitations"]:
                    period["limitations"].append(note)
                period["note"] = note
    return result


def current_review(fund_code):
    """页面只从正式数据库读取，不接触.local-runs、个人持仓或外部资料。"""
    if not re.fullmatch(r"[0-9]{6}", fund_code):
        raise ValueError("V2_PUBLICATION_FUND_CODE_INVALID")
    with get_engine().connect() as connection:
        row = _active(connection, fund_code)
    if row is None or fund_code not in row["views"]:
        return None
    return public_view(row["views"][fund_code], row["adopted_at"])


def advice_evidence_path(release_id, *, root=None):
    """008888 的专项建议按正式发布编号独立保存，不覆盖历史资料。"""
    key = digest(str(release_id))
    path = (PROJECT / ".local-runs" if root is None else root) / "holding-advice-evidence" / "008888" / f"{key}.json"
    if not release_id or path.resolve() != path:
        raise ValueError("V2_ADVICE_EVIDENCE_PATH")
    return path


def _advice_evidence(fund_code, release_id, cutoff, *, root=None):
    if fund_code == "008888" and (path := advice_evidence_path(release_id, root=root)).exists():
        evidence = read(path, resolve_shared=False, resolve_history=False)
    elif root is not None:
        return None
    else:
        path = PROJECT / "app" / "data" / "holding_advice_evidence" / f"{fund_code}.json"
        if not path.is_file():
            return None
        evidence = json.loads(path.read_text(encoding="utf-8"))
    if (evidence["fundCode"] == fund_code and evidence["releaseId"] == str(release_id)
            and evidence["sourceCutoff"] == cutoff):
        return evidence
    return None


def current_forecast(fund_code, *, clock=None, include_advice=False):
    """趋势页读本期已发布的判断，未发布时只显示已核实的预计日期。"""
    def active(code, deadline):
        with get_engine().connect() as connection:
            return _active(connection, code, deadline=deadline)

    return forecast_from_store(fund_code, clock=clock, include_advice=include_advice, active=active)


def forecast_from_store(fund_code, *, clock, include_advice, active, evidence_root=None):
    """同一发布投影。演练只换只读存储和原件目录，禁止回落到正式目录。"""
    from datetime import timedelta

    from app.services.prediction_window_v2 import window

    clock = (clock or datetime.now(ZONE)).astimezone(ZONE)
    next_open = clock.replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(days=1)
    response = {"fundCode": fund_code, "window": {"baseNavDate": None, "targetNavDate": None,
                 "nextWindowOpenAt": next_open.isoformat(), "periods": []}, "review": None}
    try:
        planning = window(clock)
    except ValueError as error:
        if str(error) != "CALENDAR_UNAVAILABLE":
            raise
        return response
    row = active(fund_code, planning["deadline_at"])
    if row is not None:
        review = public_view(row["views"][fund_code], row["adopted_at"], clock=clock)
        first = review["periods"][0]
        response["review"] = review
        response["window"].update(baseNavDate=first["baseNavDate"], targetNavDate=first["startDate"],
                                  calendarVersion=planning["calendar_version"])
        if include_advice:
            # 专项持有分析只随它实际核对过的预测版本提供。
            if evidence := _advice_evidence(fund_code, row["release_id"], first["sourceCutoff"], root=evidence_root):
                response["adviceEvidence"] = evidence
        return response

    from app.services.prediction_window_v2 import public_dates

    response["window"].update(public_dates(fund_code, clock, planning))
    return response


def read_review(fund_code):
    """供页面与新请求入口共用的正式读函数。"""
    return current_review(fund_code)


def _attach_daily_history_outcomes(connection, fund_code, items, clock):
    """只在历史页，用原定日期的正式单位净值对照事前方向。"""
    candidates = []
    for item in items:
        for period in item["periods"]:
            # marketAsOf 是原比较日。部分旧记录的 baseNavDate 曾改为出具时可见的净值日。
            base = item.get("marketAsOf") or period.get("baseNavDate")
            target = period.get("endDate")
            if (
                period["horizonId"] == "T1"
                and period["kind"] == "RETROSPECTIVE"
                and period.get("originallyForecast") is True
                and period.get("decision") in {"UP", "DOWN", "FLAT"}
                and not period.get("endDateBasis")
                and base and target and target == period.get("startDate") and base < target
                and _stamp(item["adoptedAt"]) < datetime.combine(date.fromisoformat(target), time(15), ZONE)
            ):
                candidates.append((period, date.fromisoformat(base), date.fromisoformat(target)))
    if not candidates:
        return
    dates = sorted({day for _, base, target in candidates for day in (base, target)})
    navs = dict(connection.execute(text("""
        SELECT n.nav_date, n.unit_nav FROM nav_daily n JOIN source_registry s USING (source_id)
        WHERE n.fund_code=:code AND n.nav_date=ANY(:dates) AND n.unit_nav > 0 AND n.unit_nav <> 'NaN'::numeric
          AND n.ann_date <= :today AND s.source_code='TUSHARE_PRO_FUND' AND s.enabled
          AND s.authorized_api_names ? 'fund_nav' AND s.retention_days > 0
    """), {"code": fund_code, "dates": dates, "today": clock.date()}).tuples().all())
    for period, base, target in candidates:
        if base not in navs or target not in navs:
            period["historyOutcome"] = {"status": "WAITING_NAV"}
            continue
        actual = label(navs[base], navs[target])
        period["historyOutcome"] = {
            "status": "CHECKED",
            "actualDirection": actual["actual_direction"],
            "navReturn": actual["nav_return"],
            "matches": period["decision"] == actual["actual_direction"],
        }


def review_history(fund_code, *, before=None, before_id=None, limit=30):
    """按采用时刻和编号翻页，保留每天及同日修订；只读正式档案的公开视图。"""
    from uuid import UUID

    if not re.fullmatch(r"[0-9]{6}", fund_code) or not 1 <= limit <= 100:
        raise ValueError("V2_HISTORY_ARGUMENT_INVALID")
    if (before is None) != (before_id is None):
        raise ValueError("V2_HISTORY_CURSOR_INVALID")
    params = {"code": fund_code, "limit": limit + 1}
    cursor = ""
    if before is not None:
        params.update(before=_stamp(before.isoformat()), id=UUID(str(before_id)))
        cursor = """ AND (views->:code->'periods'->0->>'startDate',adopted_at,release_id) <
          ((SELECT views->:code->'periods'->0->>'startDate' FROM prediction_review_v2_release
            WHERE release_id=:id AND adopted_at=:before AND views ? :code),:before,:id)"""
    clock = datetime.now(ZONE)
    with get_engine().connect() as connection:
        if connection.scalar(text("SELECT to_regclass('prediction_review_v2_release')")) is None:
            return {"items": [], "nextCursor": None}
        rows = (
            connection.execute(
                text(
                    "SELECT release_id,adopted_at,views FROM prediction_review_v2_release "
                    "WHERE views ? :code" + cursor + " ORDER BY views->:code->'periods'->0->>'startDate' DESC,"
                    "adopted_at DESC,release_id DESC LIMIT :limit"
                ),
                params,
            )
            .mappings()
            .all()
        )
        items = [
            dict(public_view(row["views"][fund_code], row["adopted_at"], clock=clock), releaseId=str(row["release_id"]))
            for row in rows[:limit]
        ]
        _attach_daily_history_outcomes(connection, fund_code, items, clock)
    last = rows[limit - 1] if len(rows) > limit else None
    return {
        "items": items,
        "nextCursor": {"before": last["adopted_at"].isoformat(), "beforeId": str(last["release_id"])} if last else None,
    }


@shared_reads()
@analysis_pass()
def prepare_trial_release(directory: Path, *, holdings=None, clock=None):
    """任意当前持仓的严格第二版审阅结果，重新验收后封包；不重新生成观点。"""
    from app.services.fund_prediction_snapshot_compat import materials_input_identity
    from app.services.prediction_review_v2 import validate_cross_horizons, validate_review_v2
    from app.services.prediction_trial_v2 import checked_input

    clock = clock or datetime.now(ZONE)
    directory = Path(directory).resolve()
    cache = {}
    manifest = _load(directory / "manifest.json", cache)
    policy = policy_v2()
    if manifest["policy_hash"] != digest(policy):
        raise ValueError("V2_PUBLICATION_POLICY_CHANGED")
    inventory = holdings if holdings is not None else current_holdings()
    entries = manifest["selection"]
    selected = {e["fund_code"] for e in entries}
    if (
        not entries
        or len(selected) != len(entries)
        or len(entries) > 500
        or manifest["inventory"]["owner_hash"] != inventory["owner_hash"]
        or not selected <= set(inventory["scope"])
    ):
        raise ValueError("V2_PUBLICATION_CURRENT_OWNER_OR_HOLDINGS_MISMATCH")
    candidates = list((directory / "summaries").glob("*.json"))
    if not candidates or len(candidates) > 100:
        raise ValueError("V2_PUBLICATION_EVALUATED_SUMMARY_REQUIRED")
    summaries = [_load(p, cache) for p in candidates]
    summary = max(summaries, key=lambda s: _stamp(s["checked_at"]))
    expected = {(c, h) for c in selected for h in HORIZONS}
    if (
        summary.get("all_result_hashes_read_back") is not True
        or summary.get("owner_scope_read_back") is not True
        or len(summary["results"]) != len(expected)
        or {(r["fund_code"], r["horizon"]) for r in summary["results"]} != expected
    ):
        raise ValueError("V2_PUBLICATION_ALL_EVALUATED_PERIODS_REQUIRED")
    inputs, validated, cases, views = {}, [], [], {}
    for entry in entries:
        packet, data = checked_input(directory, entry)
        if digest(packet) != entry["packet_hash"]:
            raise ValueError("V2_PUBLICATION_TRIAL_INPUT_CHANGED")
        inputs[entry["fund_code"]] = (packet, data)
    for row in summary["results"]:
        record = _load(row["result_path"], cache)
        if digest(record) != row["result_hash"] or record["decision"] != row["decision"]:
            raise ValueError("V2_PUBLICATION_RESULT_CHANGED")
        code, h = row["fund_code"], row["horizon"]
        packet, data = inputs[code]
        review = record["review"]
        evaluated = _stamp(record["evaluated_at"])
        identity = digest({"packet": digest(packet), "review": review, "policy": manifest["policy_hash"]})
        if (
            evaluated > clock
            or evaluated > _stamp(summary["checked_at"])
            or record.get("identity") != identity
            or record.get("review_hash") != digest(review)
            or record.get("packet_hash") != digest(packet)
            or record["policy_hash"] != digest(policy)
            or record["fund_code"] != code
            or record["horizon"] != h
            or record["period"] != packet["periods"][h]
            or record.get("information_cutoff") != data.get("information_cutoff")
        ):
            raise ValueError("V2_PUBLICATION_STRICT_RESULT_IDENTITY_INVALID")
        checked = validate_review_v2(packet, data, review, at=evaluated)
        if checked.decision not in {"UP", "DOWN", "ABSTAIN", "BLOCKED"} or checked.decision != record["decision"]:
            raise ValueError("V2_PUBLICATION_DECISION_INVALID")
        validated.append(checked)
        review_path = directory / "reviews" / (record["review_hash"] + ".json")
        if _load(review_path, cache) != review:
            raise ValueError("V2_PUBLICATION_REVIEW_ORIGINAL_CHANGED")
        source = _load(packet["source_path"], cache)
        if digest(source) != packet["source_hash"]:
            raise ValueError("V2_PUBLICATION_SOURCE_CHANGED")
        row_view = {
            "fund_code": code,
            "horizon": h,
            "decision": record["decision"],
            "period": record["period"],
            "source": {"kind": "ORIGINAL_RESULT"},
        }
        view = views.setdefault(
            code,
            {
                "fundCode": code,
                "reviewedAt": evaluated.isoformat(),
                "marketAsOf": record["period"]["base_date"],
                "periods": [],
            },
        )
        view["reviewedAt"] = max(_stamp(view["reviewedAt"]), evaluated).isoformat()
        if view["marketAsOf"] != record["period"]["base_date"]:
            raise ValueError("V2_PUBLICATION_BASE_DATE_MISMATCH")
        item = _public_period(row_view, record, record, record, evaluated.isoformat())
        from app.services.prediction_window_v2 import is_midnight, publication_deadline

        planning = data.get("window", {})
        early = is_midnight(planning)
        reference = None if early else data.get("reference_nav_date")
        if early and not any(nav["nav_date"] == record["period"]["base_date"] for nav in data.get("nav", [])):
            item["limitations"].insert(0, f"出具时尚未取得 {view['marketAsOf']} 正式净值，到期用该日正式净值核对。")
        if reference:
            item["baseNavDate"] = reference
            item["limitations"].insert(
                0, f"{view['marketAsOf']}正式净值尚未取得，本次参考{reference}已公布净值。"
            )
        estimate = (data.get("valuation_status") or {}).get("prediction_reference_fx")
        if estimate:
            item["referenceFx"] = estimate
            item["limitations"].insert(
                0, f"使用{estimate['date']}汇丰参考汇率，1 美元兑 {estimate['usd_vnd']} 越南盾。"
                "已用 Wise 和越南央行参考价交叉核对，本数据用于方向参考。"
            )
        # 材料归属留在私有审计。没有原材料绑定时照实展示分析，但不能完成每日事前任务。
        material_path, material_hash = data.get("materials_path"), data.get("materials_hash")
        materials_identity = None
        if material_path and material_hash:
            material = _load(material_path, cache)
            if digest(material) != material_hash or material.get("fund_code") != code:
                raise ValueError("V2_PUBLICATION_MATERIAL_IDENTITY_MISMATCH")
            materials_identity = materials_input_identity(material)
        end = record["period"].get("end_date")
        timing = {"deadline_at": planning["deadline_at"]} if early else {}
        grouping = data.get("planning_window", planning)
        deadline = publication_deadline({**timing, "target_date": record["period"]["start_date"]})
        ex_ante = bool(
            packet.get("source_ready")
            and materials_identity
            and end
            and evaluated < deadline
            and _stamp(record["source_cutoff"]) <= evaluated
            and record["period"].get("status") == "RESOLVED"
        )
        item["originallyForecast"] = bool(h == "T1" and ex_ante and record["decision"] in {"UP", "DOWN"})
        view["periods"].append(item)
        cases.append(
            {
                "case": row_view,
                "analysis": record,
                "original_record": record,
                "workflow_identity": {
                    "owner_hash": inventory["owner_hash"],
                    "materials_hash": material_hash,
                    "materials_input_hash": materials_identity,
                    "snapshot_verified": True,
                    "ex_ante_eligible": ex_ante,
                    "analysis_version": VERSION,
                    "base_date": record["period"]["base_date"],
                    **({"reference_nav_date": reference} if reference else {}),
                    "target_date": record["period"]["start_date"],
                    "end_date": end,
                    **timing,
                    **({"planning_base_date": grouping["base_nav_date"],
                        "planning_target_date": grouping["target_nav_date"]} if early else {}),
                },
            }
        )
    validate_cross_horizons(validated)
    for view in views.values():
        view["periods"].sort(key=lambda v: HORIZONS.index(v["horizonId"]))
    archive = {
        "version": VERSION,
        "publication_type": "STRICT_V2_TRIAL",
        "policy": policy,
        "policy_hash": digest(policy),
        "manifest": manifest,
        "summary": summary,
        "cases": cases,
        "source_packets": {
            c: {"canonical_json": canonical({"packet": packet, "data": data})} for c, (packet, data) in inputs.items()
        },
        "source_receipts": [
            {"path": k, "file_sha256": v[1], "payload_hash": digest(v[0])} for k, v in sorted(cache.items())
        ],
        "owner_audit": {"owner_hash": inventory["owner_hash"], "current_fund_codes": sorted(inventory["scope"])},
        "excluded_from_accuracy": True,
    }
    return {
        "version": VERSION,
        "policyHash": digest(policy),
        "contentHash": digest(archive),
        "archive": archive,
        "views": views,
        "summary": {
            "records": len(cases),
            "funds": len(views),
            "excludedFromAccuracy": True,
            "decisions": dict(Counter(r["decision"] for r in summary["results"])),
        },
    }


def publish_trial(directory: Path, *, adopt=False, daily_directory=None):
    """只有完成严格审阅的目录可发布；显式采用仍保留当时的真实窗口。"""
    if adopt:
        from app.services.fund_daily_budget import INDEPENDENT_RERUN_TICKET, assert_daily_budget
        from app.services.fund_daily_scope import SINGLE_RUN_NAME

        # 命令行也可直接发布试算。按真实路径查找单基金原目录；外部试算由调用方传入原目录。
        root = SOURCE_ROOT.resolve()
        trial = Path(directory).resolve()
        if trial != root and trial.is_relative_to(root):
            parent = root / trial.relative_to(root).parts[0]
            if (SINGLE_RUN_NAME.fullmatch(parent.name) or (parent / INDEPENDENT_RERUN_TICKET).is_file()
                    or (parent / "run.json").is_file() and
                    (read(parent / "run.json").get("scope_selection") or {}).get("policy") == "SINGLE_HOLDING"):
                if daily_directory is not None and Path(daily_directory).resolve() != parent:
                    raise ValueError("V2_PUBLICATION_DAILY_DIRECTORY_MISMATCH")
                daily_directory = parent
        if daily_directory is not None:
            assert_daily_budget(daily_directory, datetime.now(ZONE))
            prepared = prepare_trial_release(directory)
            state = read(Path(daily_directory) / "run.json")
            if not set(prepared["views"]) <= set(state["scope"]):
                raise ValueError("V2_PUBLICATION_DAILY_SCOPE_MISMATCH")
            from app.services.fund_daily_analysis import before_adoption

            before_adoption(Path(daily_directory), state, prepared)
            return _publish(prepared, adopt=True, daily_directory=daily_directory)
    return _publish(prepare_trial_release(directory), adopt=adopt)


def daily_records(owner, codes, target):
    """每日任务的私有核对接口；不读取本机文件，不把历史研究当成本期事前方向。"""
    codes = list(dict.fromkeys(codes))
    if not codes:
        return []
    owner_hash = digest(owner)
    from app.services.prediction_release_evidence import ReleaseEvidence
    from app.services.prediction_window_v2 import publication_deadline

    result = []
    with get_engine().connect() as connection:
        evidence = ReleaseEvidence(connection)
        if connection.scalar(text("SELECT to_regclass('prediction_review_v2_release')")) is None:
            return []
        db_clock = connection.scalar(text("SELECT clock_timestamp()"))
        # 每只基金取自身最近采用的版本；单只新发布不会使其他基金的结果消失。
        for code in codes:
            stored = (
                connection.execute(
                    text("""SELECT release_id,adopted_at,archive,policy_hash
              FROM prediction_review_v2_release WHERE views ? :code
              ORDER BY adopted_at DESC,release_id DESC LIMIT 1"""),
                    {"code": code},
                )
                .mappings()
                .first()
            )
            if stored is None or stored["archive"].get("publication_type") != "STRICT_V2_TRIAL":
                continue
            from app.services.fund_prediction_nav_identity import nav_identity

            packet = stored["archive"].get("source_packets", {}).get(code, {})
            frozen = evidence.read_packet(packet, archive=stored["archive"]).get("canonical_json")
            frozen_nav = json.loads(frozen).get("data", {}).get("nav", []) if frozen else None
            for item in stored["archive"]["cases"]:
                row, identity = item["case"], item.get("workflow_identity", {})
                if (
                    row["fund_code"] != code
                    or identity.get("owner_hash") != owner_hash
                    or identity.get("planning_target_date", identity.get("target_date")) != str(target)
                ):
                    continue
                cutoff = publication_deadline(identity)
                carried = item.get("carried_forward") or {}
                release_id = carried.get("release_id", stored["release_id"])
                adopted_at = _stamp(carried["adopted_at"]) if carried else stored["adopted_at"]
                eligible = identity.get("ex_ante_eligible") is True and adopted_at < cutoff
                # 区间结束后的旧结果可审计，但不再作为待生成的未来方向。
                expired = db_clock >= cutoff
                review = item["analysis"].get("review") or {}
                estimated_end = (review.get("estimated_target") or {}).get("day")
                estimated = (
                    review.get("output_kind") == "ESTIMATED_OUTLOOK"
                    and bool(estimated_end)
                    and not identity.get("end_date")
                    and row["decision"] in {"UP", "DOWN"}
                    and adopted_at < cutoff
                    and not expired
                )
                kind = (
                    "ESTIMATED_OUTLOOK"
                    if estimated
                    else "CONDITIONAL_OUTLOOK"
                    if (row["horizon"] == "M6_V1" and not identity.get("end_date")
                        and review.get("output_kind") != "ESTIMATED_OUTLOOK")
                    else "DATED_FORECAST"
                    if eligible and not expired
                    else "RETROSPECTIVE"
                )
                result.append(
                    {
                        "id": str(release_id) + ":" + code + ":" + row["horizon"],
                        "fund_code": code,
                        "horizon": row["horizon"],
                        "decision": "ABSTAIN" if row["decision"] == "BLOCKED" else row["decision"],
                        "source_decision": row["decision"],
                        "source_reason": item["analysis"].get("summary") or row.get("period", {}).get("reason"),
                        "adopted_at": adopted_at.isoformat(),
                        "base_date": identity["base_date"],
                        "reference_nav_date": identity.get("reference_nav_date"),
                        "target_date": identity["target_date"],
                        "planning_base_date": identity.get("planning_base_date", identity["base_date"]),
                        "planning_target_date": identity.get("planning_target_date", identity["target_date"]),
                        "deadline_at": identity.get("deadline_at"),
                        "end_date": identity.get("end_date"),
                        **({"estimated_end_date": estimated_end} if estimated else {}),
                        "owner_verified": True,
                        "snapshot_verified": identity.get("snapshot_verified") is True,
                        "materials_input_hash": identity.get("materials_input_hash"),
                        "materials_hash": identity.get("materials_hash"),
                        "nav_input_hash": nav_identity(
                            frozen_nav, identity.get("reference_nav_date") or identity["base_date"]
                        )
                        if frozen_nav is not None else None,
                        "analysis_version": VERSION,
                        "record_kind": kind,
                        "ex_ante_eligible": bool(eligible and not expired),
                        "review_complete": identity.get("snapshot_verified") is True,
                        "reviewed_at": item["analysis"].get("evaluated_at"),
                        "policy_hash": stored["policy_hash"],
                    }
                )
    return result
