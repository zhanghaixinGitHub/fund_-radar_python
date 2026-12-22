"""支付宝公开条款仅用于本轮研究建议。不同于本人渠道核实，不生成交易凭证。"""

from datetime import datetime

from app.services.direction_1d_protocol import ZONE, digest
from app.services.fund_008888_account import CODE, CONDITIONS, CONFIRMED_PLATFORM, PLATFORM_FROM
from app.services.fund_008888_local_checks import PROSPECTUS
from app.services.fund_evidence_index import hashed, stamp
from app.services.fund_exposure_common import now, read
from app.services.fund_f03_impact import require
from app.services.fund_f03_preparation import Preparation, scope_of

MISSING = ["advice_conditions." + key for key in CONDITIONS]
NOTE = "支付宝按公开条款近似估算，仅供参考。开放状态、限额、分笔费用和实际到账须在办理时确认。"
PUBLIC = dict(platform=CONFIRMED_PLATFORM, share_class="C", source="AN202612181832850334",
              published_date="2026-12-18", original=PROSPECTUS, subscription_pct="0",
              redemption_lt7_pct="1.50", redemption_ge7_pct="0.00", transfer_by_t_plus=7,
              transfer_is_arrival=False, other_channels_set_limits=True)


def reference_report(report):
    gaps = report.get("missingOptionalFactors")
    return (report.get("fundCode") == CODE and report.get("alipayEstimate") is True
            and report.get("dailyReferenceAdvice") is True and report.get("adviceState") == "QUALIFIED"
            and isinstance(gaps, list) and gaps.count(NOTE) == 1)


def _signed(directory, state, catalog, ledger, cutoff, at):
    """只重放所需的两组原件和绑定，避免验收建议时再次递归计算建议。"""
    from app.services import fund_008888_auto_receipts as auto
    from app.services.fund_daily_supplements import task_key

    marker = state[auto.MARKER]
    binding = auto._binding(state, catalog["tasks"])
    require(marker["version"] == auto.VERSION and marker["binding"] == binding, "ESTIMATE_BINDING")
    selected = {}
    through = min(at, datetime.fromisoformat(state["checked_at"]))
    for field in ("advice_conditions", "advice_ledger", "advice_funding", "discovery_basics"):
        task, = [t for t in catalog["tasks"] if t["field"] == field]
        row, = [r for r in ledger["items"] if r["field"] == field]
        group = "disclosures" if field == "discovery_basics" else "account"
        record = marker["groups"][group]
        require(task_key(row) == task_key(task) and row["auto_receipt"] == auto.VERSION
                and digest(row) == record["hashes"][field] and row["attempted_at"] == record["at"]
                and (field in record["verified"]) == (field in {"advice_ledger", "advice_funding"})
                and cutoff <= datetime.fromisoformat(record["at"]) <= through,
                "ESTIMATE_RECEIPT")
        # 按签收时的原格式核对文件名、正文、来源和摘要，不能只检查摘要字段。
        result = {k: row[k] for k in ("status", "observations", "summary", "attempted_source", "next_source")}
        if "public_sources" in row:
            result["public_sources"] = row["public_sources"]
        path, sha = auto._proof(directory, binding, group, dict(
            field=field, required_date=row["required_date"], result=result), write=False)
        require(path == row["evidence_ref"] and sha == row["evidence_sha256"], "ESTIMATE_ORIGINAL")
        selected[field] = row
    return selected


def _live_version(owner, scope, held, at):
    from app.services.fund_008888_account import _inspect
    from app.services.fund_008888_auto_account import _load

    raw, portfolio, _ = _load(owner, at, report=False)
    position = portfolio[CODE]
    review = _inspect(raw, digest([CODE, position["snapshot"], position["updated_at"]]), at, settled=True)
    require(not review["pending"] and review["version"] == held[CODE]["version"]
            and held.keys() == portfolio.keys() and all(
                code == CODE or held[code]["version"] == digest([code, p["snapshot"], p["updated_at"]])
                for code, p in portfolio.items()), "ESTIMATE_ACCOUNT_CHANGED")
    return digest([scope.keys(), review["version"], portfolio])


def evidence(directory, scope, held, cutoff, at):
    """有未核账户条件、过期版本、替换件或原文缺失时，不能用公开资料解除限制。"""
    from app.services.fund_008888_auto_receipts import MARKER, VERSION
    from app.services.fund_008888_rehearsal_account import reference_terms
    from app.services.fund_daily_evidence import _original_path, _public_source, _raw_bytes
    from app.services.fund_daily_profiles import VERIFIED_SOURCE_RESULTS

    if (scope.fund_code != CODE or cutoff.date() < PLATFORM_FROM or cutoff.date() != at.astimezone(ZONE).date()
            or held.get(CODE, {}).get("pending") != [] or not (directory / "run.json").is_file()):
        return None
    state = read(directory / "run.json")
    if not state.get(MARKER):
        return None
    require(scope_of(state).keys() == scope.keys() and stamp(scope.cutoff) == stamp(cutoff), "ESTIMATE_SCOPE")
    ledger = read(directory / "supplement-funds" / (CODE + ".json"))
    catalog = read(directory / "supplement-catalog.json")
    require(all(d["job_id"] == scope.batch_id and d["window"] == state["window"] for d in (ledger, catalog)),
            "ESTIMATE_BATCH")
    fields = {r["field"]: r for r in ledger["items"]}
    if (not all(fields.get(k, {}).get("auto_receipt") == VERSION
                for k in ("advice_ledger", "advice_funding", "advice_conditions", "discovery_basics"))
            or any(fields[k]["status"] not in VERIFIED_SOURCE_RESULTS for k in ("advice_ledger", "advice_funding"))
            or any(fields[k]["status"] != "REVIEW_REQUIRED" for k in ("advice_conditions", "discovery_basics"))):
        return None
    terms = reference_terms(directory, scope.cutoff)
    if not terms or terms["source"] != PUBLIC["source"]:
        return None
    rows = _signed(directory, state, catalog, ledger, cutoff, at)
    base, conditions = rows["discovery_basics"], rows["advice_conditions"]
    observed = conditions["observations"]
    require(base["information_cutoff"] == scope.cutoff and digest(base) == terms["version"]
            and observed["unconfirmed"] == ["channel", *CONDITIONS] and observed["terms_version"] == digest(base)
            and all(observed["prospectus"][k] == PUBLIC[k] for k in (
                "published_date", "subscription_pct", "redemption_lt7_pct", "redemption_ge7_pct",
                "transfer_by_t_plus", "transfer_is_arrival", "other_channels_set_limits")), "ESTIMATE_TERMS")
    source, = [s for s in base["public_sources"] if s.get("article_id") == PUBLIC["source"]]
    require(source["kind"] == "ANNOUNCEMENT" and source["published_date"] == PUBLIC["published_date"]
            and source["raw_sha256"] == PROSPECTUS and datetime.fromisoformat(source["available_at"]) <= cutoff,
            "ESTIMATE_DOCUMENT")
    _public_source(source, CODE, cutoff)
    _raw_bytes(*_original_path(source))
    version = _live_version(state["owner_user_id"], scope, held, at)
    require(all(rows[k]["observations"]["account_version"] == version for k in (
        "advice_ledger", "advice_funding", "advice_conditions")), "ESTIMATE_ACCOUNT_CHANGED")
    return dict(PUBLIC, binding=digest(scope.keys()), account=version, receipts=digest(rows),
                signed_at=conditions["attempted_at"])


def validate(record, binding, code, cutoff):
    estimate = record["estimate"]
    cutoff = datetime.fromisoformat(stamp(cutoff)).astimezone(ZONE)
    checked = datetime.fromisoformat(record["checked_at"])
    expected = dict(PUBLIC, binding=binding, signed_at=estimate["signed_at"],
                    account=hashed(estimate["account"]), receipts=hashed(estimate["receipts"]))
    require(set(record) == {"code", "binding", "status", "advice_only", "execution_approved", "platform",
                            "missing", "estimate", "conditions", "checked_at", "version", "overlap"}
            and code == record["code"] == CODE and cutoff.date() >= PLATFORM_FROM
            and record["status"] == "ESTIMATED" and record["advice_only"] is True
            and record["execution_approved"] is False and record["platform"] == CONFIRMED_PLATFORM
            and record["missing"] == MISSING and isinstance(record["overlap"], dict)
            and record["binding"] == binding == estimate["binding"] and record["conditions"] == digest(estimate)
            and checked.astimezone(ZONE).date() == cutoff.date()
            and cutoff <= datetime.fromisoformat(estimate["signed_at"]) <= checked
            and digest(estimate) == digest(expected),
            "ESTIMATE_READBACK")
    hashed(record["version"])


def verify_current(directory, state, receipt, *, clock=now):
    """发布读回要重新定位同一批原件和当前账户，不能仅采信自报的估算摘要。"""
    from app.services.fund_ready_account import AccountReaders

    original = dict(receipt)
    require(original.pop("receipt_hash") == digest(original), "ESTIMATE_HASH")
    reader = AccountReaders(directory, clock=clock)
    service = Preparation(account_reader=reader.account_reader, clock=clock)
    copy = dict(state)
    service.bind(copy)
    current = service.execution(copy)
    require(current["status"] == original["status"] == "ESTIMATED"
            and stamp(original["checked_at"]) <= stamp(current["checked_at"])
            and current == dict(original, checked_at=current["checked_at"]), "ESTIMATE_CHANGED")
