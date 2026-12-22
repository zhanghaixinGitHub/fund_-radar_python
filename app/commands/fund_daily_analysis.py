"""只读计算单基金专项资料和待审阅字段。不会生成方向或写入业务回执。"""

import argparse
import json
from pathlib import Path

from app.services.fund_daily_analysis import PERIODS, calculate, limited_topics, metric_gaps
from app.services.fund_daily_profiles import VERIFIED_SOURCE_RESULTS
from app.services.fund_daily_topics import TOPICS
from app.services.fund_exposure_common import read
from app.services.prediction_trial_v2 import load_source, local_path


def _load_json(path):
    return json.loads(local_path(path).read_text(encoding="utf-8-sig"))


def prepare(data, *, inputs=None, reviews=(), statuses=None):
    """空白模板刻意不能直接通过。每个缺项映射到本周期具体的证据不足情形。"""
    report = calculate(data, inputs)
    code = data["fund_code"]
    draft = {row["horizon"]: row for row in reviews if row.get("fund_code") == code}
    topics = TOPICS[code]
    limited = limited_topics(report)
    prompts = {}
    for name in topics:
        status = (statuses or {}).get(name)
        verified = status in VERIFIED_SOURCE_RESULTS and name not in limited
        prompts[name] = {"status": "VERIFIED" if verified else "LIMITED", "refs": [], "effect": ""}
    periods = {}
    for horizon in PERIODS:
        row = draft.get(horizon, {})
        keys = metric_gaps(report, horizon)
        if code == "008888" and (data.get("source_manifest") or {}).get("unregistered_nav_dates"):
            keys.add("nav_version")
        keys.update("check." + key for key, check in row.get("checks", {}).items()
                    if check.get("status") in {"LIMITED", "MISSING"})
        keys.update("item." + key for key, topic in prompts.items() if topic["status"] == "LIMITED")
        periods[horizon] = {"basis_hash": report["basis_hash"], "inputs": inputs, "confidence": "LOW",
                            "topics": {k: {**v, "refs": []} for k, v in prompts.items()},
                            "gap_cases": {k: None for k in sorted(keys)}}
    return {**report, "topic_requirements": {k: v[2] for k, v in topics.items()}, "fund_analysis": periods,
            "unattempted": [k for k in topics if (statuses or {}).get(k) in {None, "NOT_ATTEMPTED"}],
            "instructions": "按各周期实际审阅填写 effect 和 refs，把 gap_cases 的空值改为本周期"
                            " sensitivity_cases 中 EVIDENCE_GAP 的下标，从 0 开始。未尝试的专项先查证。"
                            "本输出是核对工具，不能作为资料原件、正式预测或验收结果。"}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input", required=True, type=Path, help="本轮 sources/funds/代码/T1/input.json")
    parser.add_argument("--inputs", type=Path, help="本轮专项计算输入 JSON，仅含假设、引用或盘中快照定位")
    parser.add_argument("--reviews", type=Path, help="本轮四周期审阅草稿，按现有 checks 展开待核缺口")
    args = parser.parse_args()
    source = local_path(args.input)
    _, data = load_source(source, "FROZEN")
    code = data["fund_code"]
    statuses = {}
    for parent in source.parents:
        if parent.name == ".local-runs":
            break
        if not (parent / "run.json").is_file():
            continue
        state = read(parent / "run.json")
        if (state.get("scope") != [code] or state.get("window") != (data.get("planning_window") or data["window"])):
            raise ValueError("DAILY_ANALYSIS_WRONG_RUN")
        ledger = read(parent / "supplement-funds" / f"{code}.json")
        if ledger["window"] != state["window"] or ledger["job_id"] != state["supplement_run_id"]:
            raise ValueError("DAILY_ANALYSIS_WRONG_LEDGER")
        statuses = {row["field"][9:]: row["status"] for row in ledger["items"] if row["field"].startswith("analysis_")}
        break
    inputs = _load_json(args.inputs) if args.inputs else None
    reviews = _load_json(args.reviews) if args.reviews else []
    print(json.dumps(prepare(data, inputs=inputs, reviews=reviews, statuses=statuses), ensure_ascii=False))


if __name__ == "__main__":
    main()
