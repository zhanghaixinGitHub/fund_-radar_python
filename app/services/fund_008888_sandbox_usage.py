"""独立演练用量。仅合计本批真实调用，回放的历史计量、缓存明细与推理明细不另加。"""

from datetime import datetime

from app.services.direction_1d_protocol import digest
from app.services.fund_008888_rehearsal_model import EFFORT, MODEL, _meter
from app.services.fund_008888_sandbox_identity import CODE, folder, require
from app.services.fund_008888_sandbox_recovery import artifact
from app.services.fund_exposure_common import read

STEPS = (("startup", "host-open"), ("review", "model"), ("closing", "host-close"))


def _read(root, name):
    path = artifact(root, name + ".json")
    require(path.resolve() == path, "USAGE_LINK")
    return read(path)


def _add(rows):
    keys = ("input_tokens", "cached_input_tokens", "output_tokens")
    total = _meter({key: sum(row[key] for row in rows) for key in keys})
    return dict(total, uncached_input=total["input_tokens"] - total["cached_input_tokens"])


def round_usage(root):
    """缺计量、请求未返回、串批或重放同一份结果时拒绝给出整轮总数。"""
    start = _read(root, "start")
    require(root == folder(start["day"], start["trial"]) and start["fund_code"] == CODE
            and start["formal"] is False, "USAGE_SCOPE")
    validation = _read(root, "validation")
    require(validation["job_id"] == start["job_id"] and validation["trial"] == root.name
            and validation["formal"] is False, "USAGE_VALIDATION")
    steps, versions = {}, {}
    last = datetime.fromisoformat(start["started_at"])
    outer = any((root / (k + "-start.json")).exists() or (root / (k + ".json")).exists()
                for k in ("host-open", "host-close"))
    for key, name in STEPS:
        if name != "model" and not outer:
            continue
        filename = "model-response" if name == "model" else name
        require(not (root / (name + "-failure.json")).exists()
                and (root / (name + "-start.json")).is_file()
                and (root / (filename + ".json")).is_file(), "USAGE_INCOMPLETE")
        marker, result = _read(root, name + "-start"), _read(root, filename)
        require(result["provider"] == "codex_exec" and result["requested_model"] == MODEL
                and result["reasoning_effort"] == EFFORT and result["request_digest"] == marker["request"]
                and result["usage"] == _meter(result["usage"]) and digest(result) not in versions.values(),
                "USAGE_RESPONSE")
        if name == "model":
            require(marker["trial"] == root.name and validation["model_hash"] == digest(result)
                    and validation["usage"] == result["usage"], "USAGE_REVIEW")
            marked = marker["started_at"]
        else:
            require(marker["formal"] is False and marker["job_id"] == start["job_id"]
                    and marker["model_hash"] == result["model_hash"], "USAGE_HOST")
            marked = marker["at"]
        ended = datetime.fromisoformat(result["ended_at"])
        require(last <= datetime.fromisoformat(marked) <= datetime.fromisoformat(result["started_at"]) <= ended,
                "USAGE_SEQUENCE")
        last = ended
        if name == "model":
            last = datetime.fromisoformat(validation["finished_at"])
            require(last >= ended, "USAGE_SEQUENCE")
        steps[key], versions[key] = result["usage"], digest(result)
    return dict(trial=root.name, job_id=start["job_id"], formal=False, desktop_meter=False,
                scope="ISOLATED_WITH_HOST" if outer else "ISOLATED_REVIEW_ONLY",
                started_at=start["started_at"], ended_at=last.isoformat(),
                elapsed_seconds=round((last - datetime.fromisoformat(start["started_at"])).total_seconds(), 3),
                calls=len(steps), steps=steps, totals=_add(steps.values()), receipt_hashes=versions)
