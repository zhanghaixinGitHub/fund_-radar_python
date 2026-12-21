"""按固定快照对照第三阶段的历史发布、现场重开及真实执行。纯校验，不重新派发或设置通过。"""

import json
from datetime import datetime
from hashlib import sha256

from app.services.direction_1d_protocol import canonical, digest
from app.services.fund_exposure_common import PROJECT, now
from app.services.fund_f04_archive import require
from app.services.prediction_trial_v2 import storage_check

BASE = PROJECT / ".local-runs/daily-recovery/reports/2026-12-17"
PINS = {
    "history": "2fc8ecabe5873f51391d574d5b8615b368a13aaae5c460ace4cc924def42684f",
    "execution": "506166c098dae0254f5398fd0d97972eb8612f5eede3d8c11daae2ae775a0736",
    "release": "be9ad3ef2443371fe492086333b4555418d2d775f0f5852ac03cd7531df4b006",
    "vue": "7a7ea556a31a04353bdaaef2c36bac16426c87d0d3be9c97e4afec15af1f3b25",
}
CODES = {"002112", "008888", "017437"}


def load_inputs(root):
    results = {}
    for name, expected in PINS.items():
        path = root / f"f04-{name}.json"
        require(path.resolve() == path and 0 < path.stat().st_size <= 32768, "INPUT_PATH")
        raw = path.read_bytes()
        require(sha256(raw).hexdigest() == expected, "INPUT_VERSION")
        value = results[name] = json.loads(raw)
        require(value["evidence_eligible"] is False and value["production_accepted"] == 0, "SCOPE")
    return results


def compare(*, history, execution, release, vue):
    old = execution["days"]["2026-12-16"]["items"]
    new = execution["days"]["2026-12-17"]["items"]
    reports = {v["fund_code"]: v for v in release["items"]}
    require(release["historical"] is True and len(release["items"]) == 3
            and old.keys() == new.keys() == reports.keys() == history["funds"].keys() == vue["items"].keys()
            == CODES, "SCOPE")
    rows = {}
    for code in sorted(CODES):
        first, today = old[code], new[code]
        report, replay, screen = reports[code], history["funds"][code], vue["items"][code]
        require(first["binding_hash"] == report["batch_hash"] and first["planned_at"] == report["cutoff"]
                == replay["recorded_cutoff"] == "2026-12-16T00:30:00+08:00"
                and report["release_hash"] == (digest(first["release_id"]) if first["release_id"] else None),
                "BATCH")
        require(replay["review_equal"] == replay["reviewed_periods"] == 4 and not replay["omitted_review_fields"]
                and replay["directions_excluded_from_brief"] is True and replay["evidence_checked"]
                + sum(replay["evidence_failures"].values()) == replay["reading_references"], "COVERAGE")
        require(today["status"] == "PAUSED" and today["dispatch_count"] == 0 and not today["started_at"]
                and today["schedule_matches_target"] and today["config_matches_target"], "PAUSED")
        generated = datetime.fromisoformat(screen["backend_generated"])
        shown = datetime.fromisoformat(screen["shown_generated"])
        opened, reopened = map(datetime.fromisoformat, screen["captured"])
        require(generated.replace(microsecond=0) == shown and generated <= opened < reopened
                and screen["path"] == "/portfolio/" + code + "?tab=advice"
                and screen["report_hash"] == report["report_hash"] and report["java_report_matches"]
                and report["rating_matches"] and report["java_rating_matches"]
                and report["java_applicability"] == "CHANGED" and not report["current_forecast"]
                and screen["heading"] == "已有建议需重新评估" and screen["exact_text_equal"]
                and screen["rendered_characters"][0] == screen["rendered_characters"][1] > 0
                and not screen["official_accepted"] and not report["passed"], "REOPEN")
        if code == "017437":
            require(screen["periods_reopened_equal"] and screen["periods"] == ["一日", "五日", "二十日", "半年"]
                    and screen["estimated"] == ["二十日"] and screen["limits_incomplete"]
                    and report["period_states"]["T20_V1"] == "ESTIMATED_SAVED", "CROSS_MARKET")
        else:
            require(not screen["independent_limits"] and not screen["company_rows"], "DOMESTIC_VIEW")
        rows[code] = dict(legacy=first["status"], checked_references=replay["evidence_checked"],
                          pending_references=sum(replay["evidence_failures"].values()),
                          original_cutoff=first["planned_at"], new_schedule=today["planned_at"],
                          actual_models=first["actual_models"], scheduled_status=today["status"],
                          historical_review_count=replay["review_equal"], usage=first["usage"]["total_tokens"],
                          reopened="CHANGED", backend_issues=report["issues"], approved=False)
    totals = {key: sum(v[key] for v in history["funds"].values()) for key in
              ("brief_bytes", "base_bytes", "full_bytes", "comparison_bytes", "reading_references",
               "evidence_checked", "review_equal")}
    require(all(history[key] == v for key, v in totals.items()), "TOTAL")
    return dict(version="F04_REVIEW_V1", input_sha256=PINS, production_accepted=0, evidence_eligible=False,
                history=totals, historical_tokens=sum(r["usage"] for r in rows.values()),
                items=rows, approval_required=True, use_compact_by_default=False,
                verdict="历史整包与审阅对照完成。三端仅核到旧报告已变化。新规则下的同批正式发布和用量待实跑。")


def main():
    storage_check(now().replace(hour=0, minute=0, second=0, microsecond=0).isoformat())
    result = compare(**load_inputs(BASE))
    raw = canonical(result).encode()
    path = BASE / "f04-review.json"
    require(path.resolve() == path and 0 < len(raw) < 16384, "REPORT_PATH")
    if not path.exists():
        with path.open("xb") as stream:
            stream.write(raw)
    require(path.stat().st_size == len(raw) and path.read_bytes() == raw, "REPORT_CHANGED")
    print(canonical(dict(size=len(raw), sha256=sha256(raw).hexdigest(), production_accepted=0)))


if __name__ == "__main__":
    main()
