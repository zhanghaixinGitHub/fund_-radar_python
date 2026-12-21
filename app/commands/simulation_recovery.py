"""无参数仅查看上次结果。登录守护进程传 --apply，不能指定他人账户、历史日期或补单。"""

import argparse
import json

from app.services import simulation_recovery as recovery


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--storage-check", action="store_true")
    group.add_argument("--apply", action="store_true")
    args = parser.parse_args(argv)
    try:
        if args.storage_check:
            result = {"storage_checked_at": recovery.check_storage().isoformat()}
        elif args.apply:
            result = recovery.run_cycle()
        else:
            result = recovery._read(recovery.ROOT / "latest.json").get("summary", {"status": "NO_REPORT"})
        print(json.dumps(result, ensure_ascii=True))
        return 0
    except recovery.Busy:
        print("RECOVERY_BUSY")
        return 4
    except (recovery.StorageStop, OSError):
        print("STORAGE_STOP")
        return 3
    except Exception as error:
        print("RECOVERY_FAILED", type(error).__name__)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
