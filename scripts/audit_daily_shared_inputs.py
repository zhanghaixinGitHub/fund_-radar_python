"""只读核对首个实际共用资料的每日批次；不启动业务或改动正式记录。"""

import json
from datetime import datetime
from pathlib import Path

from app.services.daily_shared_inputs import FORMAT, PROJECT, STORE_ROOT, get_object, shared_reads
from app.services.direction_1d_protocol import ZONE, digest
from app.services.fund_exposure_common import read
from app.services.prediction_trial_v2 import HORIZONS, load_source
from sqlalchemy.exc import SQLAlchemyError

LOCAL = PROJECT / ".local-runs"
DAY = "2026-11-27"
RUN = LOCAL / "daily-prediction-20261127"
AUDIT = LOCAL / "shared-input-audit-20261127"


def inventory():
    files = [path.stat().st_size for path in STORE_ROOT.glob("*/*.json") if path.is_file()]
    return {"object_count": len(files), "file_bytes": sum(files)}


def shared_groups(scope):
    complete, pending = [], []
    for directory in sorted(RUN.glob("analysis/*/*/sources/funds/*")):
        if not directory.is_dir():
            continue
        if directory.name not in scope:
            raise ValueError("发现不属于本轮持仓的资料目录")
        paths = {period: directory / period / "input.json" for period in HORIZONS}
        present = {period: path for period, path in paths.items() if path.is_file()}
        if set(present) != set(paths):
            pending.append({"fund_code": directory.name, "missing": sorted(set(paths) - set(present))})
            continue
        rows = [read(path, resolve_shared=False) for path in paths.values()]
        if any(row.get("storage_format") != FORMAT for row in rows):
            raise ValueError(f"本轮四周期有输入未用共用存法：{directory.relative_to(RUN)}")
        identities = {row["manifest"] for row in rows}
        if len(identities) != 1:
            raise ValueError(f"同一组四周期的资料编号不同：{directory.relative_to(RUN)}")
        complete.append((directory.name, identities.pop(), paths))
    return complete, pending


def old_input_readback():
    # 直接走现有读入方法，与旧批次当时记录的完整资料摘要核对。
    old = LOCAL / "daily-prediction-20261126" / "analysis" / "006730"
    for summary_path in sorted(old.glob("*/sources/freeze-summary.json"), reverse=True):
        summary = read(summary_path)["funds"][0]
        if summary.get("source_hash"):
            path = Path(summary["source_path"])
            packet, _ = load_source(path, "FROZEN")
            if digest(packet) != summary["source_hash"]:
                raise ValueError("旧批次资料读回摘要不一致")
            return {"read_back": True, "path": str(path)}
    return {"read_back": False, "reason": "找不到旧批次的原输入记录"}


def published_readback(state):
    from app.services.prediction_review_v2_publication import daily_records

    expected = set()
    for code in state["scope"]:
        path = RUN / "fund-business" / code / "business-status.json"
        if path.is_file():
            for period in read(path)["periods"]:
                if period.get("direction_available"):
                    expected.update(period.get("record_ids", []))
    if not expected:
        return {"status": "WAITING_FOR_PUBLISHED_DIRECTION", "published_records": 0}
    try:
        rows = daily_records(state["owner_user_id"], state["scope"], state["window"]["target_nav_date"])
    except SQLAlchemyError as error:
        return {"status": "READ_FAILED", "error_type": type(error).__name__, "published_records": len(expected)}
    actual = {row["id"] for row in rows if row["decision"] in {"UP", "DOWN"} and row["snapshot_verified"]}
    return {"status": "PASSED" if expected <= actual else "MISSING",
            "published_records": len(expected), "read_back": len(expected & actual)}


def audit():
    baseline = json.loads((AUDIT / "baseline.json").read_bytes())
    current = inventory()
    result = {"day": DAY, "checked_at": datetime.now(ZONE).isoformat(),
              "shared_bytes_before": baseline["file_bytes"], "shared_bytes_now": current["file_bytes"],
              "new_shared_bytes": current["file_bytes"] - baseline["file_bytes"],
              "new_shared_objects": current["object_count"] - baseline["object_count"]}
    state_path = RUN / "run.json"
    if not state_path.is_file():
        return {**result, "status": "WAITING_FOR_SCHEDULED_RUN"}
    state = read(state_path)
    if state.get("checklist_day") != DAY or state["created_at"][:10] != DAY:
        raise ValueError("批次日期不符")
    scope = set(state["scope"])
    groups, pending = shared_groups(scope)
    identities = {identity for _, identity, _ in groups}
    for identity in identities:
        # 每组引用至少能查到已通过内容校验的资料清单。
        get_object(identity)
    checked_sample = None
    if groups:
        code, identity, paths = groups[-1]
        with shared_reads():
            _, sample = load_source(paths["T1"], "FROZEN")
            for period in HORIZONS[1:]:
                if read(paths[period])["input"]["data"] != sample:
                    raise ValueError("共用资料抽样读回与一日的原输入不同")
        checked_sample = {"fund_code": code, "manifest": identity, "periods": len(paths)}
    covered = {code for code, _, _ in groups}
    return {**result, "status": "CHECKED", "run_status": state["status"],
            "holdings": len(scope), "funds_with_shared_four_inputs": len(covered),
            "complete_four_period_groups": len(groups), "distinct_shared_versions": len(identities),
            "funds_without_complete_group": sorted(scope - covered), "partial_groups": pending,
            "period_pointer_bytes": sum(path.stat().st_size for _, _, paths in groups for path in paths.values()),
            "checked_new_input_sample": checked_sample, "old_input": old_input_readback(),
            "formal_new_predictions": published_readback(state)}


if __name__ == "__main__":
    print(json.dumps(audit(), ensure_ascii=False, indent=2))
