"""T01 至 T18 的定点复核。只读归档和隔离回执，不能签发试跑许可或改写旧报告。"""

import argparse
import json
import os
import re
from datetime import datetime
from decimal import Decimal
from hashlib import sha256
from pathlib import Path
from uuid import UUID

from app.commands.fund_stage3_review import ROOT, load
from app.services.direction_1d_protocol import canonical, digest
from app.services.fund_daily_analysis import PERIODS
from app.services.fund_evidence_index import PILOT, Scope
from app.services.fund_exposure_common import now
from app.services.prediction_trial_v2 import storage_check
from app.services.prediction_window_v2 import window

OUT = ROOT / "stage6-review.json"
WORKSPACE = Path(__file__).resolve().parents[3]
PINS = {
    "resource-usage": "ebb8993582d98d2463ea81818cff797debb9d9ca59fd7b1972579b86f69219d0",
    "r02-storage": "46917a1bd37be489860f6903eb73ee9446a4698dfed74ac6ee13f925bd746e57",
    "r03-java-runtime": "c5974da15c33c59fe04ad7f1d47853834ceb2a09044943c34f96b2548d60bc0f",
    "r04-verification": "29d9dc835fc18f66fb80f97422c5fb591f4c58402cb3209812205230fd1ac68c",
    "r05-verification": "13f79cf4e6400c4b1ddae3c132e2ab68995b7c1672e8f449fea081e291d92371",
    "stage3-review": "ce58615fb5232dda73408c2b8ed606ebff15c94ee45f69d9aafd322fe001baab",
    "stage3-validation": "391042cd8a7ac45cefe10a2ec188c7c311b20cbce8d8da8ef0a34267a81a774a",
    "stage3-candidates": "3991caa48fee9cbbb149e8705f726ff2a31a7a092cc11c50bf6c3443e1c809e7",
    "stage4-review": "c413ced56f190062146b43edb64fc99a4139c0e6c25348f08fe85af6296fef98",
    "stage4-validation": "eb47d2b8a85afd9300b571aa35450d3a33e89c829c58e7f06861f091fe20e19b",
    "stage5-review": "58ec0c543c1f192856ad920ee2bd288142fb74d5821d81070f5896d1c8f0143b",
    "stage5-validation": "bebf2751ff9e032411afebe2c8ac5d501409d6d567612fee20c29197b29f48c0",
    "f02-transfer": "f9ddd55ae200643768e64a094221a80553b0f862119d46ae7eedd8c648abd72e",
    "f04-execution": "506166c098dae0254f5398fd0d97972eb8612f5eede3d8c11daae2ae775a0736",
    "f04-vue": "7a7ea556a31a04353bdaaef2c36bac16426c87d0d3be9c97e4afec15af1f3b25",
    "stage6-observations": "a9589031f91a2895355e1f65d3b7bcae65853a215b3b2d7e76229f41e731adbe",
}


def require(ok, reason):
    if not ok:
        raise ValueError("STAGE6_" + reason)


def checked(value, name="content_hash"):
    require(digest({k: v for k, v in value.items() if k != name}) == value[name], "DIGEST")
    return value


def fixed():
    result = {}
    for name, pin in PINS.items():
        base = ROOT.parent / "2026-12-16" if name == "f02-transfer" else ROOT
        result[name] = load(base / (name + ".json"), pin, 1_048_576)
    # 各阶段回执还引用独立输入，不能只看汇总标记。
    for stage in (3, 4, 5):
        check = checked(result[f"stage{stage}-validation"], "digest")
        reviewed = checked(result[f"stage{stage}-review"])
        for file, pin in check.get("reports", check.get("report_hashes")).items():
            require(Path(file).name == file and file.endswith(".json"), "REPORT_PATH")
            load(ROOT / file, pin, 1_048_576)
        for key, pin in reviewed.get("inputs", reviewed.get("input_sha256")).items():
            require(re.fullmatch("[a-z0-9-]+", key), "SOURCE_PATH")
            load(ROOT / (key + ".json"), pin, 1_048_576)
    checked(result["stage6-observations"])
    for name in ("resource-usage", "r02-storage"):
        require(digest(result[name]["payload"]) == result[name]["hash"], "ARCHIVE")
    return result


def history(data):
    """对照 12 月 16 日旧轮。归档复算、隔离演练、待现场项分别保留。"""
    usage = data["resource-usage"]["payload"]
    main = usage["previous_day"]["by_role"]["scheduled"]
    require((main["events"], main["total_tokens"], main["cached_input_tokens"],
             main["uncached_input"] + main["output_tokens"]) == (861, 142748951, 140675238, 2073713), "T01")
    delta = usage["delta"]
    require(delta["to"] > delta["from"] and not delta["issues"]
            and delta["accounted_net"] + delta["unassigned"] == delta["drive_net"], "T02")
    shared = data["r02-storage"]["payload"]
    reuse = data["stage4-review"]["T04"]
    require(shared["scope"].startswith("008888/2026-12-16/") and not shared["historical_files_replaced"], "T03")
    require(shared["repeat"]["complete"] and shared["repeat"]["allocated_bytes"] == reuse["repeat_added_bytes"] == 0
            and shared["one_base"] == reuse["base"] and reuse["restored"] == shared["repeat"]["reference_hits"] == 4,
            "T04")
    engines = data["r03-java-runtime"]["t05"]
    require(len(engines["engines"]) == 2 and all(e["passed"] == engines["distinctChecks"] == 63
                                               for e in engines["engines"]), "T05")
    gate = data["r05-verification"]
    require(gate["status"] == "ISOLATED_PASS_PRODUCTION_OBSERVE" and gate["regression"]["failed"] == 0
            and gate["integration"]["modeDefault"] == "observe" and gate["regression"]["newR05Cases"] == 99, "T06")
    require(gate["conditions"]["timeoutCause008888"] == "UNCONFIRMED"
            and gate["integration"]["wrapperChildDeadlineSeconds"] < gate["integration"]["hookTimeoutSeconds"], "T07")
    db = data["r04-verification"]["isolated_postgres"]
    require(db["repeat"]["inserted"] == 0 and {"MIXED", "FULL", "SHARED"} == set(db["modes"])
            and db["restore"]["evidence"] > 0 and {"interruption", "missing_object"} <= set(db["rollback"]), "T08")
    sources, automatic = data["stage3-review"], data["stage4-review"]
    old = sources["counts"]["states"]
    observed = data["stage3-candidates"]["rows"]
    require(len({tuple(r["key"]) for r in sources["rows"] if r["action"]}) == len(sources["rows"]) == 216
            and old["NOT_ATTEMPTED"] == 30 and old["REUSED_VERIFIED"] == len(observed) == 109
            and sum(r["kind"] in {"REPORT", "QUOTE"} for r in observed) == 103
            and all(r["next_check"] and not r["accepted"] for r in observed)
            and sum(old.values()) == 203 and not sources["automatic_grants_issued"], "T09")
    cases = automatic["isolated"]
    samples = cases["T10"]["samples"]
    require(samples["conflict"]["status"] == "FAILED" and samples["normal"]["status"] == "SUCCEEDED"
            and samples["denied"]["primary"] == "DENIED" and samples["truncated"]["primary"] == "TRUNCATED"
            and sources["replay"]["f01"]["simulated"] == 20, "T10")
    transfer = data["f02-transfer"]
    shared_sources = automatic["domestic"]
    require({i["symbol"] for i in transfer["indices"]} == {"000300.SH", "000905.SH"}
            and transfer["trial_receipts"] == 4 and transfer["trial_impacted"] == 2
            and not transfer["trial_unrelated_impacted"] and not transfer["production_accepted"]
            and shared_sources["requests"] == 4 and shared_sources["consumers"] == 6
            and not shared_sources["repeat_requests"] and not shared_sources["production_use"], "T11")
    require(len(cases["T12"]["index_gaps"]) == 4 and set(cases["T12"]["stress"]) == {"lower", "higher", "disclosed"}
            and shared_sources["verified"]["000171.SH"]["reason"] == "NO_PERMISSION", "T12")
    flow = cases["T13"]["flow"]
    require(flow["hint_only"] and flow["net_cash"] is None and 0 < Decimal(cases["T13"]["coverage"]) < 100, "T13")
    require(cases["T14"]["periods"] == 4 and cases["T14"]["advice_refs"] == 24
            and sources["overseas"]["matched_grants"] == 0, "T14")
    ratings = cases["T15"]["samples"]
    require(set(ratings) == PILOT and all(sum(Decimal(v) for k, v in row["coverage"].items()
                                               if k.endswith("_pct")) == 100 for row in ratings.values()), "T15")
    decisions = cases["T16"]["outputs"]
    require(set(PERIODS) <= decisions.keys() and not decisions["outcome"]["eligible"]
            and any(not decisions[p]["eligible"] for p in PERIODS), "T16")
    compact = data["stage5-validation"]["T17"]
    require(compact["isolated_effects"] == 216 * 7 and compact["historical_periods"] == 12
            and all(compact[k] for k in ("zero_holding_skipped", "missing_original_rejected",
                                        "foreign_account_rejected", "identical_after_restore"))
            and not compact["current_qualified_from_historical"]
            and not data["stage5-review"]["switch_approved"], "T17")
    return dict(T01=main, T02=dict(whole_drive=delta["drive_net"], unassigned=delta["unassigned"], daily_pass=None),
                T03=dict(route=shared["scope"], tests="test_daily_shared_binding_r02.py"),
                T04=reuse, T05=[e["passed"] for e in engines["engines"]], T06="OBSERVE", T07="CAUSE_UNCONFIRMED",
                T08=dict(restored=db["restore"]["evidence"], production_restore_proven=False),
                T09=dict(original=sum(old.values()), extra=13, reused=len(observed), candidates=103),
                T10=sorted(samples), T11=dict(trial_receipts=transfer["trial_receipts"], production_accepted=0),
                T12=sorted(cases["T12"]["stress"]), T13=flow, T14=cases["T14"], T15=ratings,
                T16={p: v["eligible"] for p, v in decisions.items()}, T17=compact)


def joint(code, item, data):
    """把前后两种结果分别验收到结束。校验外层摘要后，还要逐个核对账号、批次、页面与发布号。"""
    checked(item)
    due = data["stage3-review"]["cutoffs"][code]
    scope = Scope(digest("owner"), code, item["batch_id"], due)
    require(item["scope"] == scope.keys() and item["binding"] == digest(scope.keys()), "SCOPE")
    require(item["fixture_only"] and not item["approved"] and not item["production_accepted"]
            and item["window"] == window(datetime.fromisoformat(due))
            and item["position_day"] == item["market"]["dates"][-1] < due[:10]
            and item["market"]["status"] == "SUCCEEDED" and item["market"]["receipts"] > 0
            and item["repeat_requests"] == item["market"]["repeat_requests"] == 0, "INPUT")
    require(set(item["input_hashes"]) == set(PERIODS) and sorted(item["blocked_periods"]) == sorted(PERIODS)
            and item["preview"] == "FULL_REQUIRED", "FROZEN")
    published, done, blocked = (item[key] for key in ("release", "close", "blocked"))
    for row in (item, published, done, blocked):
        require(row["fund_code"] == code and row["batch_id"] == scope.batch_id and row["cutoff"] == due
                and row["binding"] == item["binding"] and not row["production_accepted"], "CROSS_HANDOFF")
    for row in (done, blocked):
        require(row["simulation"] and not row["real_end_verified"] and not row["evidence_eligible"], "REAL_CLAIM")
    expected_id = str(UUID(digest(["isolated-release", item["isolated_input"]])[:32]))
    require(published["passed"] and not published["evidence_eligible"] and published["fixture_only"]
            and published["release_id"] == expected_id and published["release_id_hash"] == digest(expected_id)
            and published["release_hash"] == done["release_hash"] and published["periods"] == published["dated"] == 4
            and not published["estimated"] and published["cross_market_checks"] == (24 if code == "017437" else 0),
            "RELEASE")
    require(item["rating_readback"] and item["rating_day"] == item["rating_coverage"]["as_of"] == "2026-11-30"
            and item["rating_coverage"] == data["stage4-review"]["isolated"]["T15"]["samples"][code]["coverage"]
            and published["rating_delivered"] and published["advice_delivered"] and published["daily_reference_advice"]
            and not published["rating_complete"] and not published["advice_complete"] and item["missing"] > 0
            and published["advice_state"] == item["generated"] == "QUALIFIED", "REFERENCE")
    view = item["vue"]
    require(item["java"] == dict(foreignRejected=True, reads=2, rejectedChanges=2)
            and all(view[k] == published[k] for k in ("visible_hash", "views", "reopened_at"))
            and len(view["visible_hash"]) == 64 and view["views"] == 2
            and (view["companies"], view["periods"]) == ((0, 4) if code == "017437" else (10, 0)), "DISPLAY")
    require(done["status"] == "SIMULATED_CONFIRMED" and done["callback"] == "ACCEPTED" and not done["blockers"]
            and done["model"] == "MATCH" and done["before_finish"] == "BLOCKED_INCOMPLETE"
            and all(done[k] for k in ("verify", "finish", "event_confirmed", "final", "timely", "configured")), "END")
    require(blocked["status"] == "BLOCKED" and "RELEASE_UNVERIFIED" in blocked["blockers"]
            and not any(blocked[k] for k in ("verify", "finish", "event_confirmed", "final", "release_hash")), "BLOCK")


def eligibility(code, data):
    """本次快照仅能给出暂缓依据。现场试跑需要另行授权和现场证据。"""
    actual = data["stage6-observations"]["funds"][code]
    prior = data["f04-execution"]["days"]["2026-12-16"]["items"][code]
    paused = data["f04-execution"]["days"]["2026-12-17"]["items"][code]
    config, current, page = actual["config"], actual["services"], actual["browser"]
    require(config["status"] == paused["status"] == "PAUSED" and not paused["dispatch_count"]
            and not paused["actual_models"]
            and (config["model"], config["reasoning_effort"]) == ("gpt-6.3-astra", "xhigh")
            and config["rrule"] == paused["config_now"]["rrule"] and paused["schedule_matches_target"]
            and prior["model_check"] == "DIFFERENT" and current["cutoff"] == "2026-12-16T00:30:00+08:00", "SCHEDULE")
    previous = data["f04-vue"]["items"][code]
    require(current["fund_code"] == code and current["batch_hash"] == prior["binding_hash"]
            and current["report_hash"] == previous["report_hash"]
            and previous["shown_generated"] == page["shown_generated"]
            and current["java_applicability"] == "CHANGED" and not current["current_forecast"] and not current["passed"]
            and all(current[key] for key in ("java_report_matches", "rating_matches", "java_rating_matches"))
            and actual["unchanged"] and page["same_after_reload"] and page["heading"] == "已有建议需重新评估"
            and page["route"] == f"/portfolio/{code}?tab=advice" and not page["actual_current_accepted"], "LEGACY")
    gaps = actual["preflight"]
    baseline = data["stage4-review"]["rating"][code]
    require(gaps["positive"] and not baseline["ready"] and gaps["cutoff"] == baseline["cutoff"]
            and gaps["missing_inputs"] == baseline["missing"] and gaps["execution_pending"], "PREFLIGHT")
    reasons = {
        "002112": ["INDEX_RIGHTS_PRECISION", "BOND_IDENTITY", "BENCHMARK_TERMS", "ALLOCATION", "OLD_TIMEOUT"],
        "008888": ["BENCHMARK_HISTORY", "PEER_DIVIDENDS", "LOOK_THROUGH", "OLD_STOP_UNCONFIRMED"],
        "017437": ["US_CLOSE_PUBLICATION", "US_RIGHTS", "CNY_FIXING", "CROSS_MARKET", "LEGACY_ONLY"],
    }
    return dict(decision="DEFER_TRIAL", cutoff=gaps["cutoff"], rating_missing=len(gaps["missing_inputs"]),
                pending=gaps["execution_pending"], reasons=reasons[code], config=config,
                old_status=prior["status"], old_models=prior["actual_models"], old_cutoff=current["cutoff"],
                old_report=current["java_applicability"], actual_model=None, real_end_verified=False,
                live_admission=False, active_input="FULL")


def build(samples, data):
    previous = history(data)
    require(set(samples) == PILOT and len({r["binding"] for r in samples.values()}) == 3, "FUNDS")
    for code in sorted(PILOT):
        joint(code, samples[code], data)
    verdicts = {code: eligibility(code, data) for code in sorted(PILOT)}
    report = dict(stage=6, mode="ISOLATED_AND_READ_ONLY", inputs=PINS, review=previous, T18=samples,
                  funds=verdicts, actual_cost=None, production_runs=0, production_accepted=0,
                  live_release_verified=False, release_approved=False, evidence_eligible=False, switch_approved=False)
    return dict(report, content_hash=digest(report))


def run(sample_dir=None, *, save=False):
    today = now().replace(hour=0, minute=0, second=0, microsecond=0).isoformat()
    storage_check(today)
    data = fixed()
    require(OUT.resolve() == OUT.absolute(), "OUTPUT_PATH")
    if sample_dir is None:
        require(not save and OUT.is_file() and OUT.stat().st_size <= 65536, "READBACK")
        samples = checked(json.loads(OUT.read_bytes()))["T18"]
    else:
        folder = Path(os.path.abspath(sample_dir))
        require(folder.parent == WORKSPACE and folder.resolve() == folder
                and re.fullmatch(r"[.]s6-[a-f0-9]{8}", folder.name), "SAMPLE_DIRECTORY")
        samples = {}
        for code in sorted(PILOT):
            file = folder / f"stage6-{code}.json"
            require(file.resolve() == file and 0 < file.stat().st_size <= 16384, "SAMPLE_PATH")
            samples[code] = json.loads(file.read_bytes())
    report = build(samples, data)
    raw = canonical(report).encode()
    require(len(raw) <= 65536, "SIZE")
    if save and not OUT.exists():
        storage_check(today)
        with OUT.open("xb") as stream:
            stream.write(raw)
    if save or sample_dir is None:
        require(OUT.stat().st_size == len(raw) and OUT.read_bytes() == raw, "READBACK")
    return dict(sha256=sha256(raw).hexdigest(), bytes=len(raw), cases=len(report["review"]) + 1,
                read_back=save or sample_dir is None, production_accepted=0,
                trial={k: v["decision"] for k, v in report["funds"].items()})


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--sample-dir", type=Path, help="本次隔离联测所在的工作区短目录。省略时复读存档。")
    parser.add_argument("--save", action="store_true", help="仅首次保存对应回执，禁止覆盖异版。")
    options = parser.parse_args()
    print(canonical(run(options.sample_dir, save=options.save)))
