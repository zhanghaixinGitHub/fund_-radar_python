"""T17 固定历史样本与隔离缺项核验。只比较，不运行预测、切换任务或写入业务库。"""

import argparse
import json
from hashlib import sha256

from app.commands import fund_daily_f03_review as f03
from app.commands.fund_stage3_review import ROOT, load
from app.services import fund_stage5_history
from app.services.direction_1d_protocol import canonical, digest
from app.services.fund_daily_analysis import PERIODS
from app.services.fund_evidence_index import PILOT
from app.services.fund_exposure_common import now
from app.services.fund_f03_impact import OUTPUTS, impacts
from app.services.fund_f04_archive import require, size
from app.services.fund_f04_brief import FORMAT, LIMIT, _issues
from app.services.fund_stage5_context import compact_gaps, index_items, safe_output
from app.services.fund_stage5_preview import preview
from app.services.prediction_trial_v2 import storage_check

OUT = ROOT / "stage5-review.json"
PINS = {
    "stage4-review": "c413ced56f190062146b43edb64fc99a4139c0e6c25348f08fe85af6296fef98",
    "f04-review": "7813f305c7ac76a91be6c99aba8175dffc414b23250be37ea0f495992565107e",
    "f04-history": "2fc8ecabe5873f51391d574d5b8615b368a13aaae5c460ace4cc924def42684f",
}


def _roundtrip(view):
    """从预览反向还原每一行及七项影响。不能只比较行数或制包器附带的哈希。"""
    items = []
    for number, row in sorted(view["items"].items(), key=lambda pair: int(pair[0])):
        key, field, template, at, evidence = row
        require(evidence is None and number == str(len(items) + 1), "REPLAY_ITEM")
        meta = view["templates"][template]
        effects = {k: dict(zip(("priority", "effect", "reason"), v, strict=True)) for k, v in meta["effects"].items()}
        items.append(dict(meta, id=key, field=field, effects=effects, event_at=at))

    def links(seq):
        return [view["items"][str(i)][0] for i in seq]

    matrix = {key: {k: links(v) if isinstance(v, list) else v for k, v in row.items()}
              for key, row in view["impacts"].items()}
    return dict(items=items, impacts=matrix, pending=links(view["pending"]))


def replay_gaps(code, items):
    """沿用 F03 的原键缺件模拟，只比较同一块清单，不把整份模型用量或旧结论计进来。"""
    raw = dict(items=sorted(items, key=lambda r: r["id"]), impacts=impacts(items, f03.CUT),
               pending=[r["id"] for r in items])
    gaps = {r["id"]: dict(field=r["field"], **_issues(r)) for r in items}
    packet = dict(version=FORMAT, comparison_only=True, evidence_eligible=False, batch="ISOLATED_GAPS",
                  fund=code, cutoff=f03.CUT.isoformat(), ordinary={"blockers": []}, metrics={}, holding=None,
                  previous={}, rating=None, coverage={}, targets={}, changes={}, evidence={}, needs_review=[],
                  gaps=gaps, pending=raw["pending"], impacts=raw["impacts"], specialty_gaps=[], **index_items(items))
    compact_gaps(packet)
    view = preview(packet, trial_checked=False)
    require(canonical(_roundtrip(view)) == canonical(raw), "REPLAY_DIFFERENCE")
    component = {k: view[k] for k in ("items", "item_columns", "templates", "effect_columns", "impacts", "pending")}
    require(size(component) <= LIMIT and view["decision"]["status"] == "FULL_REQUIRED", "REPLAY_LIMIT")
    return dict(items=len(items), effects=len(items)*len(OUTPUTS), templates=len(view["templates"]),
                full_bytes=size(raw), preview_bytes=size(component), identical_after_restore=True,
                full_hash=digest(raw), preview_hash=digest(component))


def _fixed_inputs():
    data = {k: load(ROOT / (k + ".json"), pin) for k, pin in PINS.items()}
    prior = data["f04-review"]
    require(not prior["use_compact_by_default"] and prior["approval_required"]
            and prior["input_sha256"]["history"] == PINS["f04-history"], "REPLAY_BASE")
    summary, groups = f03.mapped_history()
    require(summary == data["stage4-review"]["historical"] and set(groups) == PILOT, "REPLAY_INVENTORY")
    return data["f04-history"], groups


def compare(old, groups, history):
    require(history["status"] == "HISTORICAL_ONLY" and not history["current_batch_verified"]
            and not history["production_accepted"] and not history["switch_approved"]
            and set(history["funds"]) == set(groups) == PILOT, "REPLAY_INCOMPLETE")
    report = {}
    for code, value in history["funds"].items():
        ref = old["funds"][code]
        require(value["status"] == "HISTORICAL_ONLY" and set(value["periods"]) == set(PERIODS)
                and value["reviewed_periods"] == value["frozen_periods"] == ref["review_equal"] == 4
                and all(value[k] == ref[k] for k in ("base_bytes", "full_bytes", "reading_references", "legacy_gaps"))
                and value["original_audit"].get("SOURCE_CHECKED", 0) == ref["evidence_checked"]
                and value["indexed_and_checked"] <= min(ref["evidence_checked"], value["indexed_references"])
                and value["ordinary_equivalence"] == "UNPROVEN" and not value["verified_precutoff_receipts"],
                "REPLAY_HISTORY")
        report[code] = dict(isolated_gaps=replay_gaps(code, groups[code]), historical=value, active_input="FULL",
                            switch_approved=False, reasons=["NO_CURRENT_F02", "PRODUCTION_PAIR_MISSING",
                                                           "ORDINARY_EQUIVALENCE_UNPROVEN"])
    return dict(stage=5, case="T17", mode="READ_ONLY_REPLAY_AND_ISOLATED_GAPS", inputs=PINS, funds=report,
                default_input="FULL", actual_usage=None, production_runs=0, release_approved=False,
                switch_approved=False, comparison_only=True, evidence_eligible=False)


def run(save=False):
    since = now().replace(hour=0, minute=0, second=0, microsecond=0).isoformat()
    storage_check(since)
    old, groups = _fixed_inputs()
    report = compare(old, groups, fund_stage5_history.run())
    report["content_hash"] = digest(report)
    safe_output(report)
    raw = canonical(report).encode()
    require(OUT.resolve() == OUT and len(raw) <= 32768, "REPLAY_OUTPUT")
    storage_check(since)
    if save and not OUT.exists():
        with OUT.open("xb") as handle:
            handle.write(raw)
    if OUT.exists():
        require(load(OUT, sha256(raw).hexdigest(), 32768) == json.loads(raw), "REPLAY_READBACK")
    return dict(read_back=OUT.exists(), bytes=len(raw), sha256=sha256(raw).hexdigest(), default_input="FULL",
                isolated={code: r["isolated_gaps"] for code, r in report["funds"].items()})


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--save", action="store_true", help="仅首次保存核对记录，同名已有文件只读回。")
    print(canonical(run(parser.parse_args().save)))
