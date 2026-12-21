"""F04 对照包。基础事实由 F02 读回，计算和逐项影响从 F03 重算，永不充当发布凭据。"""

from collections import Counter
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal

from app.repositories import fund_evidence_index as repo
from app.services.daily_shared_inputs import shared_reads
from app.services.direction_1d_protocol import ZONE, canonical, digest
from app.services.fund_daily_analysis import PERIODS
from app.services.fund_daily_quality import rating_breakdown
from app.services.fund_daily_refresh import cadence
from app.services.fund_evidence_index import PUBLIC, hashed, inspect_use, stamp
from app.services.fund_f03_impact import OUTPUTS, VERIFIED, report, verify_rating
from app.services.fund_f04_archive import Archive, require, size
from app.services.fund_stage5_context import (
    compact_gaps,
    index_items,
    project_ordinary,
    safe_output,
    verify_ordinary,
)
from app.services.fund_stage5_preview import measure

LEGACY = "F04_SHADOW_V1"
FORMAT = "F04_SHADOW_V2"
REASONS = {"MISSING_TERM", "CONFLICT", "MATERIAL_CHANGE", "VERIFY_COUNTER", "MISSING_EVIDENCE"}
LIMIT = 96 * 1024
EXCLUDED = {"raw", "html", "body", "pages", "page_text", "log", "logs", "password", "token", "account",
            "owner_user_id", "owner_hash", "positions", "history", "daily_series", "full_text", "raw_response",
            "api_key", "cookie", "authorization", "request_headers", "request", "response", "url", "documents"}


def text(value, limit=256):
    require(isinstance(value, str) and value.strip() and len(value) <= limit and "<html" not in value.lower(),
            "UNSAFE_TEXT")
    return value


def _compact(value, *, depth=0, expand=False):
    """只展开短值。大序列留编号和首尾，不把日志、网页或整段原文复制到摘要中。"""
    if depth > 5:
        return {"lookup_required": True}
    if isinstance(value, dict):
        return {k: _compact(v, depth=depth + 1, expand=expand) for k, v in value.items()
                if k.lower() not in EXCLUDED and not any(word in k.lower() for word in
                ("password", "secret", "token", "credential", "apikey", "api_key", "account", "cookie"))}
    if isinstance(value, list):
        if not expand and len(value) > 10:
            return dict(count=len(value), first=_compact(value[0], depth=depth + 1),
                        last=_compact(value[-1], depth=depth + 1), lookup_required=True)
        return [_compact(v, depth=depth + 1, expand=expand) for v in value]
    if isinstance(value, str) and ((len(value) > 400 and not expand) or "<html" in value.lower()):
        return {"lookup_required": True}
    return value


def _holding(reader, scope, clock):
    """调用受信的本人账本读取器。最新正份额只决定范围，预测摘要另核截点前版本。"""
    row = reader(scope)
    require(row["owner_hash"] == scope.owner_hash and row["fund_code"] == scope.fund_code
            and row["binding"] == digest(scope.keys()), "HOLDING_OWNER")
    at = stamp(row["checked_at"])
    require(scope.keys()["cutoff"] <= at <= stamp(clock()), "HOLDING_TIME")
    hashed(row["business_version"])
    if "units" in row:
        units = Decimal(str(row["units"]))
        require(units.is_finite(), "HOLDING_UNITS")
        positive = units > 0
    else:
        positive = row["positive"]
        require(type(positive) is bool, "HOLDING_UNITS")
    if not positive:
        return None
    as_of = row.get("snapshot")
    if not as_of or stamp(as_of["as_of"]) > scope.keys()["cutoff"]:
        return dict(status="ADVICE_ONLY")
    require(as_of["owner_hash"] == scope.owner_hash and as_of["fund_code"] == scope.fund_code, "HOLDING_OWNER")
    pct = Decimal(str(as_of["weight_pct"]))
    require(pct.is_finite() and 0 <= pct <= 100 and stamp(as_of["as_of"]) <= stamp(as_of["known_at"])
            <= scope.keys()["cutoff"], "HOLDING_VERSION")
    return dict(status="AT_CUTOFF", weight_pct=str(pct), as_of=as_of["as_of"],
                version=hashed(as_of["business_version"]))


def _prior(reader, scope, result):
    """只收既有发布读回服务返回的同账户、截点前结论和本期合法评分。"""
    current = reader(scope) if reader else {}
    previous, rating = current.get("previous"), current.get("rating")
    cutoff = scope.keys()["cutoff"]
    for item in (previous, rating):
        if item is not None:
            require(item["owner_hash"] == scope.owner_hash and item["fund_code"] == scope.fund_code
                    and stamp(item["published_at"]) <= cutoff and item["read_back"] is True
                    and item["batch_id"] != scope.batch_id, "REFERENCE_SCOPE")
            hashed(item["version"])
    judgments, coverage = {}, None
    if previous:
        require(stamp(previous["cutoff"]) < cutoff and stamp(previous["cutoff"]) <= stamp(previous["published_at"])
                and set(previous["periods"]) == set(PERIODS), "PREVIOUS_TIME")
        for key, old in previous["periods"].items():
            require(old["direction"] in {"UP", "DOWN", "BLOCKED"} and old["conditions"]
                    and old["support"] and (old["counter"] or old.get("search_scope")), "PREVIOUS_BASIS")
            judgments[key] = dict(direction=old["direction"], support=text(old["support"]),
                                  counter=text(old["counter"] or old["search_scope"]),
                                  persistence=text(old["persistence"]), confidence=text(old["confidence"]),
                                  conditions=[text(v) for v in old["conditions"]], version=previous["version"])
    if rating:
        value = rating["value"]
        require(value["fundCode"] == scope.fund_code, "RATING_FUND")
        day = datetime.fromisoformat(scope.cutoff).astimezone(ZONE).date()
        coverage = rating_breakdown(scope.fund_code, value, day=day)
        verify_rating(coverage, result)
        coverage.update(score=value.get("score"), partial=value.get("partialScore"),
                        score_range=value.get("scoreRange"), version=rating["version"])
    return judgments, coverage


def _field(plan, item, ref, *, legacy=False):
    """每个编号只在当前清单里有效。字段条目不存原件，变更时保留旧版本。"""
    store, scope = plan.store, plan.scope
    receipt = item["receipt_id"]
    bound, proof = inspect_use(store.conn, scope, receipt)
    require(ref == bound and proof["purpose"] == "PREDICTION"
            and proof["checked_at"] <= stamp(store.clock()) < proof["expires_at"], "EVIDENCE_USE")
    fact = repo.read_node(store.conn, ref["fact_version_id"], "FACT")["data"]
    origin = repo.read_node(store.conn, ref["source_version_id"], "SOURCE")["data"]
    require(fact["kind"] in PUBLIC and fact["field"] == item["field"] and fact["value_hash"] == digest(fact["value"])
            and item["ref"] in (proof["raw_sha256"], ref["fact_version_id"], ref["source_version_id"])
            and stamp(proof["published_at"]) <= scope.keys()["cutoff"], "FACT")
    trigger, _ = cadence(fact["field"], {}, {})
    field = dict(field=fact["field"], entity=fact["entity"], basis=fact["basis"], kind=fact["kind"],
                 source=origin["provider"], source_version=ref["source_version_id"], version=ref["fact_version_id"],
                 effective=fact["period"], published=proof["published_at"], trigger=trigger)
    value = _compact(fact["value"])
    if size(value) > 1536:
        value = {"lookup_required": True}
    entry = dict(checked=proof["checked_at"], value=value, receipt=receipt)
    if not legacy:
        entry.update({k: field[k] for k in ("basis", "kind", "published", "source_version", "version")})
        entry.update(raw_sha256=proof["raw_sha256"], deferred=canonical(value) != canonical(fact["value"]))
    if fact["kind"] == "REPORT":
        as_of = datetime.fromisoformat(scope.cutoff).astimezone(ZONE).date()
        entry["report_age_days"] = (as_of - date.fromisoformat(fact["period"])).days
        require(entry["report_age_days"] >= 0, "REPORT_DATE")
    return field, entry


def _issues(item):
    return dict(phase=item["phase"], status=item["status"], reason=text(item["reason"], 512),
                next=text(item["next"], 512), recheck=text(item["recheck"], 512),
                effects={key: [effect["priority"], effect["effect"], text(effect["reason"], 512)]
                         for key, effect in item["effects"].items() if effect["effect"] != "NONE"})


def _metrics(value):
    """缩短日序列，不截断贡献、风险反证或证券清单。保留精确序列摘要供程序复核。"""
    if isinstance(value, dict):
        return {k: _metrics(v) for k, v in value.items()}
    if isinstance(value, list):
        if len(value) > 5 and all(isinstance(v, str) and len(v) == 10 and v[4:5] == "-" for v in value):
            return dict(count=len(value), first=value[0], last=value[-1], digest=digest(value))
        return [_metrics(v) for v in value]
    return value


def _targets(packets):
    data = packets["T1"]["input"]
    window, proof = data.get("window") or {}, data.get("calendar_evidence") or {}
    base = window.get("base_nav_date") or proof.get("base_date")
    target = window.get("target_nav_date") or proof.get("target_date")
    out = {"T1": dict(base=base, target=target, status="BOUND" if base and target else "UNVERIFIED")}
    for key in PERIODS:
        if key != "T1":
            dates = packets[key]["input"]["dates"]
            require(dates["horizonId"] == key and (not base or dates.get("baseNavDate") == base)
                    and (not target or dates.get("startDate") == target), "WINDOW")
            out[key] = dates
    return out


@shared_reads(fresh=True)
def _check_trial(trial, scope, frozen, packets):
    """比较模型实际入口，防止同目录的旧审阅指向另一份资料或其他账户。"""
    from app.services.fund_exposure_common import read
    from app.services.prediction_trial_v2 import checked_input

    manifest = read(trial / "manifest.json")
    require(manifest["inventory"]["owner_hash"] == scope.owner_hash
            and scope.fund_code in manifest["inventory"]["scope"] and len(manifest["selection"]) == 1,
            "TRIAL_OWNER")
    entry, = manifest["selection"]
    require(entry["fund_code"] == scope.fund_code, "TRIAL_FUND")
    row, = frozen["funds"]
    if "packet_hash" in entry:
        require(frozen["owner_hash"] == scope.owner_hash and row["fund_code"] == scope.fund_code, "TRIAL_OWNER")
        # 在 checked_input 跟随任何来源路径之前，限定为同一分析目录、基金和四个周期。
        from app.services.daily_shared_inputs import check_object_path

        root = trial.parent / "sources" / "funds" / scope.fund_code
        main = trial / "inputs" / (scope.fund_code + ".json")
        require(main.resolve() == main and root.resolve() == root, "TRIAL_PATH")
        check_object_path(trial, trial / "inputs", main)
        candidate = read(main)
        require(digest(candidate) == entry["packet_hash"] and candidate["fund_code"] == scope.fund_code
                and candidate["source_kind"] == "FROZEN" and set(candidate["periods"]) == set(PERIODS)
                and candidate["source_path"] == row["source_path"] == str(root / "T1" / "input.json"),
                "TRIAL_PATH")
        for key, period in candidate["periods"].items():
            path = root / key / "input.json"
            check_object_path(root, path.parent, path)
            require(path.resolve() == path and (
                (key == "T1" and "source_path" not in period) or period.get("source_path") == str(path)), "TRIAL_PATH")
    packet, data = checked_input(trial, entry)
    require(packet["fund_code"] == scope.fund_code and packet["source_kind"] == "FROZEN"
            and packet["source_path"] == row["source_path"] and data == packets["T1"]["input"]
            and packet["source_hash"] == row["source_hash"] == digest(packets["T1"])
            and set(packet["periods"]) == set(PERIODS), "TRIAL_SOURCE")
    if "packet_hash" in entry:
        from app.services.prediction_v2_baseline import baseline_ready

        target = _targets(packets)["T1"]
        require(packet["source_ready"] is baseline_ready(data)
                and packet["source_cutoff"] == (data.get("as_of") or data.get("workflow_reviewed_at")),
                "TRIAL_READINESS")
        for key, period in packet["periods"].items():
            require(period["base_date"] == target["base"] and period["start_date"] == target["target"],
                    "TRIAL_WINDOW")
            if key == "T1":
                require(period["status"] == ("RESOLVED" if packet["source_ready"] else "UNVERIFIED")
                        and period["end_date"] == (target["target"] if packet["source_ready"] else None),
                        "TRIAL_WINDOW")
            else:
                dates = packets[key]["input"]["dates"]
                require(period["status"] == dates["endDateStatus"] and period["end_date"] == dates["endDate"]
                        and period.get("nominal_end_date") == dates.get("nominalEndDate")
                        and period.get("end_date_basis") == dates.get("endDateBasis"), "TRIAL_WINDOW")
    for key, period in packet["periods"].items():
        if key != "T1":
            require(period.get("source_path") and period["source_hash"] == digest(packets[key]), "TRIAL_PERIOD")


def _project(plan, restored, data, *, manifest, holding, references, legacy=False):
    scope = plan.scope
    result = report(data)
    payload = data["f03_research"]
    require(payload["binding"] == digest(scope.keys()) and not restored["changed_inputs"], "BINDING")
    refs = {r["receipt_id"]: r for r in restored["references"]}
    fields, evidence, gaps, ids = {}, {}, {}, {}
    for item in payload["items"]:
        key = text(item["id"], 180)
        if item["status"] in VERIFIED:
            ref = refs.get(item["receipt_id"])
            require(ref is not None, "MISSING_RECEIPT")
            field, entry = _field(plan, item, ref, legacy=legacy)
            number = ids.setdefault(item["receipt_id"], str(len(ids) + 1))
            fields[key] = field
            evidence.setdefault(number, dict(field=field["field"], entity=field["entity"],
                                             day=field["effective"], source=field["source"], **entry))
            evidence[number].setdefault("uses", []).append(key)
        else:
            require(not item.get("receipt_id"), "PENDING_RECEIPT")
            gaps[key] = dict(field=item["field"], **_issues(item))
    require(ids.keys() == refs.keys(), "MISSING_RECEIPT")
    previous, coverage = _prior(references, scope, result)
    specialty = result["specialty"]
    outputs = result["outputs"]
    # 计算结果、反证和每个周期的缺口不得截断。只压缩原始长序列和非关键展示字段。
    info = dict(version=FORMAT, comparison_only=True, evidence_eligible=False, fund=scope.fund_code,
                batch=scope.batch_id, cutoff=scope.cutoff, binding=digest(scope.keys()), manifest=manifest,
                rules={k: restored[k] for k in ("rule_version", "model_version", "calculation_version")},
                evidence=evidence, gaps=gaps, pending=restored["pending"], metrics=_metrics(specialty["metrics"]),
                specialty_gaps=specialty["gaps"], impacts=outputs, holding=holding, previous=previous, rating=coverage,
                coverage=Counter(r["status"] for r in payload["items"]),
                targets=_targets(restored["packets"]),
                checks=dict(facts=digest(payload["facts"]), items=digest(payload["items"]),
                            inputs={k: v["input_hash"] for k, v in restored["packets"].items()},
                            analysis=payload["analysis_hash"]))
    require(set(outputs) == set(OUTPUTS) and set(info["targets"]) == set(PERIODS), "OUTPUTS")
    missing = [key for key, present in (("rating", coverage), ("prior", previous),
                                       ("holding_at_cutoff", holding["status"] == "AT_CUTOFF")) if not present]
    info["needs_review"] = missing
    if info["targets"]["T1"]["status"] != "BOUND":
        missing.append("window")
    for number, entry in evidence.items():
        if "lookup_required" in canonical(entry["value"]):
            missing.append("evidence:" + number)
    if legacy:
        # 旧摘要只按原格式读回，不能用旧对照申请新批切换。
        info["version"] = LEGACY
        safe_output(info)
        return fields, info, None
    from app.services.fund_stage5_equivalence import verify_equivalence

    info.update(index_items(payload["items"]), ordinary=project_ordinary(data))
    audit = verify_equivalence(plan, restored, data, info, holding=holding, previous=previous, rating=coverage)
    require(audit["exact"] is True, "EQUIVALENCE")
    audit["ordinary"] = verify_ordinary(data, info["ordinary"])
    compact_gaps(info)
    safe_output(info)
    require(size(info) <= LIMIT, "EXPANSION_REQUIRED")
    return fields, info, audit


def current_position(scope):
    """只向既有 Java 接口查询本人正份额名单。未给出历史快照时，绝不倒填今日持仓权重。"""
    import json

    from app.commands.fund_prediction_followthrough import owner_scope
    from app.core.config import get_settings
    from app.services.fund_exposure_common import PROJECT, now

    binding = digest(scope.keys())
    path = PROJECT / ".local-runs/automation-owner/account.json"
    require(path.resolve() == path and path.stat().st_size <= 4096, "OWNER_FILE")
    owner = json.loads(path.read_bytes())["owner_user_id"]
    require(digest(owner) == scope.owner_hash, "HOLDING_OWNER")
    held = scope.fund_code in owner_scope(get_settings(), owner)
    return dict(owner_hash=scope.owner_hash, fund_code=scope.fund_code, binding=binding,
                checked_at=now().isoformat(), positive=held, business_version=digest([binding, held]))


@dataclass(frozen=True)
class ShadowReview:
    archive: Archive
    positions: object = current_position
    references: object = None

    def in_scope(self, plan):
        return _holding(self.positions, plan.scope, plan.store.clock) is not None

    def _build(self, research, frozen, *, legacy=False):
        plan = research.plan
        holding = _holding(self.positions, plan.scope, plan.store.clock)
        if not holding:
            return None
        manifest, restored, data = research.replay(frozen)
        fields, info, audit = _project(plan, restored, data, manifest=manifest, holding=holding,
                                       references=self.references, legacy=legacy)
        return fields, info, restored, audit

    def prepare(self, research, frozen, *, trial=None):
        """默认入口继续给出旧 prepared_input。对照只向调用方返回摘要和版本索引。"""
        built = self._build(research, frozen)
        if not built:
            return dict(status="NO_POSITIVE_HOLDING", comparison_only=True, evidence_eligible=False)
        fields, info, restored, audit = built
        scope = research.plan.scope
        if trial is not None:
            _check_trial(trial, scope, frozen, restored["packets"])
        identity, delta = self.archive.save(scope, info["manifest"], fields, info, limit=LIMIT)
        packet = dict(profile=identity, changes=delta, **info)
        safe_output(packet)
        return dict(status="COMPARISON_ONLY", packet=packet, packet_hash=digest(packet),
                    compared=dict(full_bytes=sum(size(v) for v in restored["packets"].values()),
                                  base_bytes=size(restored["packets"]["T1"]["input"]), brief_bytes=size(packet),
                                  evidence=len(info["evidence"]), outputs=len(info["impacts"]),
                                  manifest=info["manifest"], profile=identity,
                                  fields=len(fields), readback=True, trial_checked=trial is not None,
                                  equivalence=audit, production_accepted=0,
                                  **measure(packet, trial_checked=trial is not None, limit=LIMIT)))

    def compare(self, research, frozen, packet, *, trial=None):
        """每次采用或展开前重新读权属、授权、固定原件和历史引用，禁止只比摘要自带的哈希。"""
        built = self._build(research, frozen, legacy=packet.get("version") == LEGACY)
        require(built is not None, "NO_POSITIVE_HOLDING")
        fields, info, restored, audit = built
        scope = research.plan.scope
        if trial is not None:
            _check_trial(trial, scope, frozen, restored["packets"])
        delta = self.archive.compare(scope, packet["profile"], info, fields)
        require(canonical(packet) == canonical(dict(profile=packet["profile"], changes=delta, **info)), "BRIEF_CHANGED")
        safe_output(packet)
        return dict(exact=True, checked_receipts=len(restored["references"]), fields=len(fields), equivalence=audit,
                    packet_hash=digest(packet), production_accepted=0)

    def expand(self, research, frozen, packet, number, reason, *, offset=0, length=480, trial=None):
        """按当前包内编号读回一个已核原件的解析片段。无任意路径、网址或自由查询入口。"""
        require(reason in REASONS and type(number) is int and number > 0
                and type(offset) is int and offset >= 0 and type(length) is int and 1 <= length <= 1024, "LOOKUP")
        self.compare(research, frozen, packet, trial=trial)
        entry = packet["evidence"].get(str(number))
        require(entry is not None, "LOOKUP")
        plan = research.plan
        ref, _ = inspect_use(plan.store.conn, plan.scope, entry["receipt"])
        fact = repo.read_node(plan.store.conn, ref["fact_version_id"], "FACT")["data"]
        selected = _compact(fact["value"], expand=True)
        safe_output(selected)
        value = canonical(selected)
        require('"lookup_required":true' not in value, "EXPANSION_INCOMPLETE")
        require(offset < len(value), "OFFSET")
        return dict(number=number, reason=reason, offset=offset, excerpt=value[offset:offset + length],
                    more=offset + length < len(value), version=ref["fact_version_id"], receipt=entry["receipt"],
                    filtered=value != canonical(fact["value"]), packet_hash=digest(packet),
                    comparison_only=True, evidence_eligible=False)
