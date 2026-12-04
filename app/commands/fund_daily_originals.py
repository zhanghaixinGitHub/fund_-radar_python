"""每日补件公开原文的共用下载和只读验收入口。"""

import argparse
import json
from datetime import datetime
from pathlib import Path

from app.services.fund_daily_originals import LIMIT, audit_supplement_originals, record_supplement_original
from app.services.fund_exposure_common import PROJECT, RAW_KINDS, now, read


def fetch(directory, url, kind, version):
    import httpx

    from app.commands.fund_daily_prediction import run_lock
    from app.integrations.dbfund_reports import bounded_get
    from app.services.fund_daily_budget import assert_daily_budget
    from app.services.fund_exposure_common import ROOT
    from app.services.original_downloads import fetch_original
    from app.services.prediction_trial_v2 import storage_check

    def require_open_batch():
        state = read(directory / "run.json")
        at = now()
        deadline = state["window"].get("deadline_at")
        if (state["checklist_day"] != at.date().isoformat() or state["status"] == "CLOSED"
                or (deadline and at >= datetime.fromisoformat(deadline))):
            raise ValueError("DAILY_ORIGINAL_WINDOW_CLOSED")
        assert_daily_budget(directory, at)

    require_open_batch()
    storage_check(now().replace(hour=0, minute=0, second=0, microsecond=0).isoformat())
    with httpx.Client(timeout=httpx.Timeout(30, connect=5), headers={"User-Agent": "Mozilla/5.0"}) as client:
        def download():
            require_open_batch()
            raw = bounded_get(client, url, LIMIT)
            require_open_batch()
            return raw

        _, receipt = fetch_original(url, kind, LIMIT, download, version=version)
    with run_lock(wait=True):
        require_open_batch()
        record_supplement_original(directory, receipt)
    return {**receipt, "path": str(ROOT / receipt["file"])}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run-dir", type=Path, required=True)
    parser.add_argument("--action", choices=("fetch", "audit"), required=True)
    parser.add_argument("--url")
    parser.add_argument("--kind", choices=sorted(RAW_KINDS))
    parser.add_argument("--version-json", type=json.loads)
    args = parser.parse_args()
    directory = args.run_dir.resolve()
    if directory.parent != (PROJECT / ".local-runs").resolve() or not (directory / "run.json").is_file():
        parser.error("请选择本项目已初始化的原每日目录")
    if args.action == "audit":
        result = audit_supplement_originals(directory)
    else:
        if not args.url or not args.kind:
            parser.error("fetch 需要 --url 和 --kind；已核实的版本可用 --version-json 传入")
        result = fetch(directory, args.url, args.kind, args.version_json)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    raise SystemExit(2 if result.get("status") == "INCOMPLETE" else 0)


if __name__ == "__main__":
    main()
