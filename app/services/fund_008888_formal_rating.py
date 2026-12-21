"""008888 月评补件的独立回执。仅认可经同一轮原件重放的指标，现金事件、排名和月评发布各自验收。"""

from datetime import datetime
from decimal import Decimal
from hashlib import sha256
from pathlib import Path

from app.services import fund_rating_adjusted_return as returns
from app.services.direction_1d_protocol import ZONE, digest
from app.services.fund_008888_daily_scope import CODE, FIRST
from app.services.fund_daily_profiles import VERIFIED_SOURCE_RESULTS
from app.services.fund_exposure_common import read, save
from app.services.fund_f03_preparation import scope_of
from app.services.fund_f03_rating import plan_rating, rating_gaps
from app.services.fund_rating_reviewed_snapshot import KEYS
from app.services.fund_stage4_runtime import checked
from app.services.material_file_access import original_bytes

VERSION = "CHIP_MONTHLY_ORIGINALS_V1"
RETURN = "rating_return"
FIELDS = (RETURN, "rating_execution", "rating_risk", "rating_holdings", "rating_cost", "rating_product_detail")
SOURCE = "本轮月评原件、授权及逐项重算记录"
FILE = "rating-replay.json"


def require(ok, message):
    if not ok:
        raise ValueError("CHIP_RECEIPT_" + message)


def _path(directory, key):
    path = Path(directory).resolve() / "worker-evidence" / CODE / "derived" / "rating" / key / FILE
    require(path == path.resolve(), "PATH")
    return path


def _plan(state, options, directory):
    """从本轮实际请求重建计划，不接受模型自报的覆盖率或操作系统中的上一份摘要。"""
    scope = scope_of(state)
    cutoff = datetime.fromisoformat(scope.cutoff).astimezone(ZONE)
    frozen = state["f03_preparation"]
    require(scope.fund_code == CODE and cutoff >= FIRST and frozen["binding"] == digest([scope.keys(), state["window"]])
            and frozen["coverage_version"] == digest(options)
            and frozen["dossier_version"] == digest(options.get("dossier_ref")), "OPTIONS")
    market = state["scheduled_market_refresh"]
    require(read(Path(directory) / "simulation-market-refresh.json") == market, "MARKET_READBACK")
    checked(scope, market, directory=directory)
    reg = market["maintenance"]["parts"]["rating"]
    plan = plan_rating(CODE, cutoff.date(), **{k: v for k, v in options.items() if k != "dossier_ref"})
    require(reg["plan_hash"] == digest(plan) and reg["as_of"] == plan["as_of"]
            and frozen["missing"] == plan["missing"] and frozen["dependencies"] == plan["dependencies"],
            "PLAN_CHANGED")
    return scope, plan


def _replay(scope, plan, options):
    """三只份额的净值和除息查询需与原始回执一致。复权收益不签发无分红证明。"""
    maintenance = plan["maintenance"]
    if maintenance.get("return_basis") != "REPLAY_ADJUSTED_NAV":
        return None
    checks = maintenance["checks"]
    proof = returns.replay(scope, options, checks["adjusted_return"])
    require(proof == checks["adjusted_return"] and proof["scope"] == digest(scope.keys())
            and proof["published"] is False and proof["event_coverage"] is False
            and proof["zero_inferred"] is False and proof["as_of"] == plan["as_of"]
            and proof["result"]["weight_pct"] == 25, "RETURN_ORIGINALS")
    for code in returns.GROUP:
        item = checks["dividend" if code == CODE else "dividend:" + code]
        require(item["directory_proof"] == proof["directory"]
                and {"nav": item["nav"], "events": item["dividend"], "curve": item["adjusted_curve"]}
                == proof["receipts"][code], "RETURN_CURVE")
    return proof


def _findings(plan):
    checks = plan["maintenance"]["checks"]
    return {key: checks[key]["local_verification"] for key in plan["missing"]
            if checks.get(key, {}).get("local_verification")}


def compute(state, options, directory):
    scope, plan = _plan(state, options, directory)
    proof = _replay(scope, plan, options)
    fields = {}
    for field in FIELDS:
        gap = rating_gaps({"plan": plan}, field, plan["as_of"])
        if field == RETURN and proof:
            require(not gap["missing"] and "adjusted_return" in gap["dependencies"], "RETURN_GAPS")
            fields[field] = dict(status="REUSED_VERIFIED", missing=[], restricted=[],
                                 source_version=digest(proof), score=proof["result"]["score"],
                                 ranks=proof["result"]["ranks"], basis=proof["method"])
            continue
        if gap["missing"]:
            denied = gap.get("restricted", [])
            fields[field] = dict(status="ACCESS_REQUIRED" if denied else "REVIEW_REQUIRED",
                                 missing=gap["missing"], restricted=denied, triggers=gap.get("triggers", {}))
    # 额外核验的实际跌幅只进入风险披露，风险评分仍需同类合同基准。
    if proof and "rating_risk" in fields:
        fields["rating_risk"]["actual_drawdown_pct"] = proof["result"]["windows"]["three_year"]["max_drawdown_pct"]
    from app.services.fund_008888_applicable import brief

    if "tracking_review" in plan["maintenance"] and "rating_execution" in fields:
        fields["rating_execution"]["tracking_review"] = plan["maintenance"]["tracking_review"]
    if "risk_review" in plan["maintenance"] and "rating_risk" in fields:
        fields["rating_risk"]["risk_review"] = plan["maintenance"]["risk_review"]
    view = brief(plan)
    if view:
        # 仅按新版公式生成。旧批次仍以当时的原始回执逐字重放。
        from app.services.fund_008888_supplement_rating import enrich

        enrich(scope, plan, options, proof, fields)
    return dict(version=VERSION, binding=digest(scope.keys()), as_of=plan["as_of"], cutoff=scope.cutoff,
                **({"applicability": view} if view else {}),
                coverage_version=digest(options), plan_hash=digest(plan), fields=fields,
                missing=plan["missing"], findings=_findings(plan), adjusted_return=proof, published=False)


def _observations(bundle, field):
    return dict(protocol=VERSION, version=digest(bundle), scope=bundle["binding"], as_of=bundle["as_of"],
                plan_hash=bundle["plan_hash"], details=bundle["fields"][field])


def _entry(bundle, field, path, checksum, at):
    part = bundle["fields"][field]
    if field == RETURN and part["status"] in VERIFIED_SOURCE_RESULTS:
        label = "已逐份回读同指数三只 C 类份额复权净值及授权，复算收益排名。分红事件和总分发布另核。"
        follow = "本月原件、授权、比较组或版本变更时重算。"
    else:
        label = f"逐项核对后仍缺 {len(part['missing'])} 项，涉及许可的有 {len(part['restricted'])} 项。"
        follow = "按本轮核验表列出的原件、许可和披露变化复查，不重复查空表。"
    return dict(fund_code=CODE, field=field, required_date=bundle["as_of"], attempted_at=at.isoformat(),
                status=part["status"], attempted_source=SOURCE, summary=label, next_source=follow,
                evidence_ref=str(path), evidence_sha256=checksum, observations=_observations(bundle, field))


def collect(directory, state, options, tasks, previous, *, clock, guard, deadline=None):
    """初始化阶段只处理确实执行过的项目，已有回执不覆盖。"""
    if deadline and clock() >= deadline:
        return {}
    guard()
    bundle = compute(state, options, directory)
    guard()
    at = clock()
    if deadline and at >= deadline:
        return {}
    require(datetime.fromisoformat(bundle["cutoff"]) <= at and at.astimezone(ZONE).date().isoformat()
            == state["checked_at"][:10], "CLOCK")
    selected = [t["field"] for t in tasks if t["fund_code"] == CODE and t["field"] in bundle["fields"]
                and t.get("required_date") == bundle["as_of"] and not t.get("information_cutoff")
                and (CODE, t["field"], t["required_date"]) not in previous]
    require(len(set(selected)) == len(selected), "DUPLICATE")
    if not selected:
        return {}
    path = _path(directory, digest(bundle))
    if not path.is_file():
        from app.services.simulation_recovery import check_storage

        check_storage()
        save(path, bundle, share_materials=False)
    require(read(path) == bundle, "WRITE_READBACK")
    checksum = sha256(original_bytes(path)).hexdigest()
    return {(CODE, name, bundle["as_of"]): _entry(bundle, name, path, checksum, at) for name in selected}


def initialize(directory, state, preparation, tasks, previous, *, deadline):
    """只接入本月有专用原件核验的批次。原工单已执行过的内容不可重签。"""
    from app.services.fund_008888_history import NEXT_MONTH

    if (state.get("scope") != [CODE] or not state.get("research_runtime")
            or not state.get("scheduled_market_refresh", {}).get("maintenance")
            or not any(task["field"] in FIELDS for task in tasks)):
        return {}
    cutoff = datetime.fromisoformat(scope_of(state).cutoff)
    if not FIRST <= cutoff < NEXT_MONTH:
        return {}
    if state.get("chip_rating_receipt"):
        audit(directory, state, list(previous.values()))
        return {}
    if not deadline or preparation.clock() >= deadline:
        return {}
    options = preparation.bound_rating_options(state, CODE)
    rows = collect(directory, state, options, tasks, previous, clock=preparation.clock,
                   guard=preparation.guard, deadline=deadline)
    if rows:
        state["chip_rating_receipt"] = marker(rows)
        state["checked_at"] = max(datetime.fromisoformat(state["checked_at"]),
                                  datetime.fromisoformat(next(iter(rows.values()))["attempted_at"])).isoformat()
    return rows


def _check_score(proof, rating):
    """不准把与当期已核排名不一致的总分当作同批读回。"""
    if not proof:
        return
    require(rating.get("fundCode") == CODE and rating["asOfDate"] == proof["as_of"], "SCORE_MONTH")
    row, = [r for r in rating["dimensions"] if r["key"] == KEYS["return"]]
    require("取值状态：当期。" in row["explanation"]
            and Decimal(str(row["score"])) == Decimal(proof["result"]["score"]), "RETURN_SCORE")


def audit(directory, state, rows, *, rating=None, options_reader=None):
    """合并和最终验收均重建原始计算。跨轮、变版、篡改或授权失效时不得通过。"""
    from app.services.fund_ready_account import AccountReaders

    tagged = [r for r in rows if r.get("fund_code") == CODE and (
        (isinstance(r.get("observations"), dict) and r["observations"].get("protocol") == VERSION)
        or r.get("attempted_source") == SOURCE or Path(str(r.get("evidence_ref"))).name == FILE)]
    marker = state.get("chip_rating_receipt")
    if not tagged and not marker:
        if state.get("scope") == [CODE] and state.get("research_runtime") and state.get("f03_preparation"):
            for row in rows:
                if row.get("field") == RETURN and row.get("status") in VERIFIED_SOURCE_RESULTS:
                    scope = scope_of(state)
                    if datetime.fromisoformat(scope.cutoff) >= FIRST:
                        require("adjusted_return" not in state["f03_preparation"]["dependencies"].get(RETURN, []),
                                "MISSING_RECEIPT")
        return None
    require(state.get("scope") == [CODE] and marker and marker["version"] == VERSION, "SCOPE")
    require(len(tagged) == len(set(r["field"] for r in tagged)), "DUPLICATE")
    checked_fields = {row["field"] for row in tagged}
    require(checked_fields and set(marker["verified"]) <= checked_fields <= set(marker["fields"]) <= set(FIELDS)
            and set(marker["fields"]) <= {r.get("field") for r in rows},
            "FIELDS")
    # 允许补交新的待核说明，去掉标记不能把尚无原件或许可的项目改成成功。
    for row in rows:
        if row.get("field") in marker["fields"] and row.get("field") not in checked_fields:
            require(row["status"] not in VERIFIED_SOURCE_RESULTS, "UNBOUND_VERIFIED")
    reader = options_reader or AccountReaders(directory).rating_options
    options = reader(scope_of(state))
    bundle = compute(state, options, directory)
    version = digest(bundle)
    require(marker["digest"] == version, "REPLAY_CHANGED")
    path = _path(directory, version)
    require(read(path) == bundle, "ORIGINAL_CHANGED")
    sha = sha256(original_bytes(path)).hexdigest()
    verified = []
    for row in tagged:
        field = row["field"]
        expected = bundle["fields"][field]
        at = datetime.fromisoformat(row["attempted_at"])
        require(at.tzinfo is not None and datetime.fromisoformat(bundle["cutoff"]) <= at
                <= datetime.fromisoformat(state["checked_at"]) and row["attempted_at"] == marker["at"]
                and row["required_date"] == bundle["as_of"] and Path(row["evidence_ref"]).resolve() == path
                and row["evidence_sha256"] == sha and row["status"] == expected["status"]
                and row["observations"] == _observations(bundle, field), "ROW_CHANGED")
        if row["status"] in VERIFIED_SOURCE_RESULTS:
            verified.append(field)
    require(sorted(verified) == marker["verified"], "VERIFIED")
    if rating is not None and RETURN in verified:
        _check_score(bundle["adjusted_return"], rating)
    return dict(version=version, verified=sorted(verified), pending=sorted(set(marker["fields"]) - set(verified)),
                **({"applicability": bundle["applicability"]} if "applicability" in bundle else {}),
                remaining=len(bundle["missing"]), checked_dependencies=len(bundle["findings"]),
                fully_verified=not bundle["missing"], published=False)


def marker(rows):
    return dict(version=VERSION, digest=next(iter(rows.values()))["observations"]["version"],
                at=next(iter(rows.values()))["attempted_at"],
                verified=sorted(r["field"] for r in rows.values() if r["status"] in VERIFIED_SOURCE_RESULTS),
                fields=sorted(r["field"] for r in rows.values()))
