"""只续接未写入建议的隔离 Java 进程故障。原失败回执、模型答复和前三条归档保留。"""

from datetime import datetime

from app.services.direction_1d_protocol import digest
from app.services.fund_008888_sandbox_identity import CODE, require
from app.services.fund_exposure_common import now, read

MARKER = "advice-recovery.json"


def artifact(root, name):
    if name in ("delivery.json", "validation.json") and (root / MARKER).exists():
        name = name[:-5] + "-after-advice.json"
    return root / name


def _original(root, start, prepared):
    def get(name):
        path = root / name
        require(path.resolve() == path and path.stat().st_nlink == 1, "RECOVERY_LINK")
        return read(path)

    d, v = get("delivery.json"), get("validation.json")
    original = dict(d)
    proof = original.pop("binding_hash")
    require(start["formal"] is False and start["fund_code"] == CODE and prepared["state"]["sandbox_only"] is True
            and all(v[k] == start[k] for k in ("trial", "day", "job_id", "started_at", "fund_code"))
            and all(r[k] is False for r in (d, v) for k in ("formal", "published", "passed", "execution_approved"))
            and v["orders"] == 0 and v["read_back"] is True and v["prepared_hash"] == digest(prepared)
            and v["model_hash"] == digest(get("model-response.json"))
            and proof == digest([prepared["state"], original])
            and v["verification_hash"] == digest(dict(d, read_back=True)), "RECOVERY_BINDING")
    require(d["blockers"] == v["blockers"] == ["FRESH_JAVA_POLICY_FAILED"]
            and not d["receipt_hashes"] and set(d["store_hashes"]) == {"rating", "forecast", "presentation"}
            and d["steps"]["advice"]["issue"] == d["blockers"][0]
            and {k: x["status"] for k, x in d["steps"].items()} == v["stages"] == dict(
                rating="PASSED", publication="PASSED", advice="BLOCKED", page="NOT_REACHED",
                business="NOT_REACHED", verify="NOT_REACHED", finish="NOT_REACHED"), "RECOVERY_STAGE")
    return d, v


def _proof(d, v, at):
    require(datetime.fromisoformat(v["finished_at"]) <= datetime.fromisoformat(at) <= now(), "RECOVERY_CLOCK")
    return dict(formal=False, job_id=v["job_id"], started_at=at, prior_delivery=digest(d), prior_validation=digest(v))


def begin(root):
    from app.services.fund_008888_sandbox_run import _record, binding, guard

    start, prepared, _ = binding(root)
    guard(start)
    require(not any((root / item).exists() for item in (
        MARKER, "delivery-after-advice.json", "validation-after-advice.json", "stop-check.json",
        "host-close-start.json", "round-usage.json")) and not list(root.glob("blocked-*.json")), "RECOVERY_USED")
    d, v = _original(root, start, prepared)
    _record(root / MARKER, _proof(d, v, now().isoformat()))


def prior(root, start, prepared, expected):
    path = root / MARKER
    if not path.exists():
        return None
    require(path.resolve() == path and path.stat().st_nlink == 1, "RECOVERY_LINK")
    d, v = _original(root, start, prepared)
    marker = read(path)
    require(marker == _proof(d, v, marker["started_at"]), "RECOVERY_CHANGED")
    if expected:
        require(expected["recovered_from"] == digest(d)
                and all(expected["store_hashes"][k] == h for k, h in d["store_hashes"].items())
                and all(expected["steps"][k] == d["steps"][k] for k in ("rating", "publication")), "RECOVERY_ROWS")
    return d
