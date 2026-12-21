"""008888 整轮隔离演练的评分步骤。按原月评方法重算，只读核对原发布，另存临时试算。"""

import json
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory

from sqlalchemy.exc import SQLAlchemyError

from app.services.direction_1d_protocol import ZONE, canonical, digest
from app.services.fund_008888_daily_scope import CODE, FIRST
from app.services.fund_daily_quality import rating_breakdown
from app.services.fund_exposure_common import PROJECT, read
from app.services.fund_f03_preparation import scope_of
from app.services.fund_f03_rating import calculate_rating, plan_rating
from app.services.fund_rating_chip_composite import NAMES, WEIGHTS
from app.services.fund_rating_reviewed_snapshot import KEYS, archive_root
from app.services.fund_ready_account import AccountReaders, _owner, _session
from app.services.fund_ready_account_rating import dossier, read_rating
from app.services.simulation_recovery import check_storage


def _require(condition):
    if not condition:
        raise ValueError("CHIP_TRIAL_RATING_MISMATCH")


def _render(scope, cutoff, plan, computed, prior):
    public, result = computed["public"], computed["calculation"]
    coverage = rating_breakdown(CODE, public, day=cutoff.date())
    _require(plan["fund_code"] == computed["fund_code"] == public["fundCode"] == CODE
             and plan["as_of"] == computed["as_of"] == public["asOfDate"] == coverage["as_of"]
             and computed["coverage"] == coverage and datetime.fromisoformat(computed["checked_at"]) == cutoff
             and public["status"] == result["status"] == "SCORED" and public["score"] == result["score"])
    if prior is not None:
        _require(prior["owner_hash"] == scope.owner_hash and prior["fund_code"] == CODE and prior["read_back"] is True
                 and prior["batch_id"] != scope.batch_id and datetime.fromisoformat(prior["published_at"]) <= cutoff
                 and prior["version"] == digest([prior["batch_id"], public]) and prior["value"] == public)
    by_key = {row["key"]: row for row in public["dimensions"]}
    rows = result["dimensions"]
    dimensions = []
    for key, name in NAMES.items():
        original, visible = rows[key], by_key[KEYS[key]]
        _require(visible["name"] == name and original["weight"] == WEIGHTS[key]
                 and f"取值状态：{original['state']}。" in visible["explanation"]
                 and f"{Decimal(original['candidate']):.2f}" == visible["score"])
        dimensions.append(dict(name=name, weight=original["weight"], state=original["state"], score=visible["score"]))
    # 本机复权序列只交叉核对收益排名，不能据此把空白的分红日期或证明补成已核。
    parts = plan["maintenance"]
    if parts.get("return_basis") and rows["return"]["state"] == "当期":
        adjusted = parts["checks"]["adjusted_return"]
        _require(adjusted["status"] == "CHECKED"
                 and Decimal(adjusted["result"]["score"]) == Decimal(rows["return"]["candidate"]))
    pending = sorted(plan["missing"])
    gaps = []
    if not prior:
        gaps.append("缺同版历史发布读回，只能核对原评分观测的计算。")
    if pending:
        gaps.append(f"本轮仍缺 {len(pending)} 项评分依赖核验，月评分值不能代替这些凭据。")
    if any(k.partition(":")[0] == "dividend" for k in pending):
        gaps.append("三年分红事件与区间证明待核，不能因空表认定没有分红。")
    if set(pending) & {"peer_benchmarks", "official_benchmark", "cash_rate"}:
        gaps.append("合同基准、同类基准或税后利率未核齐。")
    if any(parts["checks"].get(key, {}).get("status") == "NO_PERMISSION" for key in pending):
        gaps.append("部分历史原件尚缺用于本期正式评分的授权。")
    weights = {k: v for k, v in coverage.items() if k.endswith("_pct")}
    sources = dict(scope=digest(scope.keys()), plan=digest(plan), inputs=computed["input_hash"],
                   computation=digest(result), previous=prior["version"] if prior else None)
    return dict(status="ESTIMATED" if coverage["kind"] == "估算分" else "REFERENCE", kind=coverage["kind"],
                fund_code=CODE, as_of=computed["as_of"], score=public["score"], weights=weights,
                dimensions=dimensions, prior_read_back=bool(prior), pending=pending, gaps=gaps,
                formal=False, published=False, sources=sources)


def _calculate(scope, cutoff, options):
    ref, record = dossier(CODE, cutoff)
    _require(record and ref and ref == options.get("dossier_ref") and record["raw_input_id"] == ref["sha256"]
             and record["as_of"] == options["month_end"] and datetime.fromisoformat(record["bundle"]["verified_at"])
             <= cutoff)
    plan = plan_rating(CODE, cutoff.date(), **{k: v for k, v in options.items() if k != "dossier_ref"})
    computed = calculate_rating(CODE, cutoff.date(), record["bundle"], frozen_at=cutoff, root=archive_root())
    with _session() as session:
        prior = read_rating(session, scope, cutoff)
    return _render(scope, cutoff, plan, computed, prior)


def _roundtrip(summary):
    """只保存无身份信息的临时演练数据，不创建业务结果、发布编号或正式工单。"""
    check_storage()
    with TemporaryDirectory(prefix=".trial-008888-rating-", dir=PROJECT.parent) as location:
        path = Path(location) / "reference-only.json"
        path.write_text(canonical(summary), encoding="utf-8")
        restored = json.loads(path.read_text(encoding="utf-8"))
        _require(restored == summary and restored["formal"] is False and restored["published"] is False)
        return dict(restored, read_back=True)


def review(directory, cutoff, *, options=None):
    """仅接收本轮已核的原始评分输入，独立调用时从同一持仓的只读事务取得。"""
    from app.services.fund_008888_round_prepare import DAYS, cutoff_for

    directory = Path(directory)
    day = cutoff.astimezone(ZONE).date().isoformat()
    _require(day in DAYS and cutoff.tzinfo is not None and cutoff == cutoff_for(day)
             and directory == directory.resolve()
             and directory == PROJECT / ".local-runs" / f"daily-prediction-{cutoff_for(day):%Y%m%d}-fund-{CODE}"
             and (cutoff == FIRST or options is not None))
    cutoff = cutoff.astimezone(ZONE)
    state = read(directory / "run.json")
    scope = scope_of(state)
    _require(scope.fund_code == CODE and datetime.fromisoformat(scope.cutoff) == cutoff
             and [r["fund_code"] for r in state["scope_selection"]["ranked"]] == [CODE])
    _owner(scope)
    try:
        if options is None:
            options = AccountReaders(directory).rating_options(scope)
        return _roundtrip(_calculate(scope, cutoff, options))
    except (ValueError, TypeError, AttributeError, KeyError, IndexError, ArithmeticError, SQLAlchemyError):
        return dict(status="REVIEW_REQUIRED", formal=False, published=False, read_back=False, prior_read_back=False,
                    fund_code=CODE, score=None, as_of=None, dimensions=[], weights={}, pending=None, sources={},
                    gaps=["评分原件、月份、数值或读回未通过核对。保留评分缺口，不取旧分代替。"])
