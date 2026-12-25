"""由现有登录巡检调用。标准输出只含单行状态，不打印账户、查询参数或异常正文。"""

import argparse
import json
from datetime import timedelta

from app.services.fund_close_recovery import CODE, cycle
from app.services.fund_exposure_common import now
from app.services.simulation_recovery import Busy, StorageStop


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--fund-code", required=True, choices=[CODE])
    parser.add_argument("--run", required=True, action="store_true")
    parser.parse_args(argv)
    code = 0
    try:
        from app.services import fund_008888_preflight
        from app.services.fund_008888_rolling_recovery import after_close

        started = now()
        result = cycle()
        after_close(result, started)
        fund_008888_preflight.after_close(result, started)
    except Busy:
        result = dict(status="BUSY", notify=False, message="008888 收盘巡检正在运行。")
    except (StorageStop, OSError):
        code = 3
        result = dict(status="STORAGE_STOP", notify=False, message="存储核查异常，已停止收盘巡检写入。")
    except Exception:
        code = 2
        result = dict(status="REVIEW", notify=True, message="008888 收盘巡检异常，请核对日历、账户和资料回执。")
    result.setdefault("next_check_at", (now() + timedelta(minutes=5)).isoformat())
    print(json.dumps(result, ensure_ascii=False, separators=(",", ":")))
    return code


if __name__ == "__main__":
    raise SystemExit(main())
