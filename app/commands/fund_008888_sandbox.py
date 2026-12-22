"""第七阶段 008888 全新隔离演练。无正式批次参数，不改定时任务。"""

import argparse
import json
from secrets import token_hex

from app.services.fund_008888_sandbox_identity import folder
from app.services.fund_008888_sandbox_run import finish, safe_error, start
from app.services.fund_exposure_common import now


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("run", "resume", "verify"))
    parser.add_argument("--trial", help="以小写字母开头的 3 到 12 位新演练名，可含数字和连字符")
    parser.add_argument("--day", help="仅用于续办和只读核验，格式为年-月-日")
    args = parser.parse_args(argv)
    if args.action == "run" and args.day:
        parser.error("新演练必须使用当前北京时间，不能指定其他日期")
    if args.action != "run" and not (args.day and args.trial):
        parser.error("续办或核验必须同时提供演练名和日期")
    day, name = args.day or now().date().isoformat(), args.trial or "run-" + token_hex(4)
    try:
        root = folder(day, name)
        if args.action == "run":
            print(json.dumps(dict(day=day, trial=name, formal=False), ensure_ascii=False), flush=True)
            root = start(name)
        report = finish(root, create=args.action != "verify")
        if report.get("read_back") and (report["passed"] or report.get("stages", {}).get("verify") == "BLOCKED"):
            # 业务未通过时仍需验证结束检查确实拒绝，不能把“拒绝符合预期”计为业务通过。
            from app.services.fund_008888_sandbox_stop import verify_stop

            try:
                report["stop_simulation"] = verify_stop(root)
            except (OSError, ValueError, TypeError, KeyError, RuntimeError) as error:
                report["stop_simulation"] = dict(simulation=True, formal=False, read_back=False,
                                                 error=safe_error(error))
            stop = report["stop_simulation"]
            if report["passed"] and not (stop.get("accepted") is True and stop.get("read_back") is True
                                         and stop.get("finish") == "FINISH" and stop.get("stop") == "ACCEPTED"):
                report["passed"] = False
                report["blockers"] = [*report["blockers"], stop.get("error", "FRESH_STOP_UNCONFIRMED")]
        if (root / "round-usage.json").exists() or (root / "host-close-start.json").exists():
            from app.services.fund_008888_sandbox_identity import require
            from app.services.fund_008888_sandbox_usage import _read, round_usage

            measured = round_usage(root)
            require(_read(root, "round-usage") == measured, "USAGE_CHANGED")
            report["round_usage"] = measured
        elif (root / "host-open-start.json").exists():
            report["round_usage"] = dict(complete=False, reason="等待独立收尾用量，usage 仅为审阅用量。")
        print(json.dumps(report, ensure_ascii=False))
        return 0 if report["passed"] else 2
    except Exception as error:
        print(json.dumps(dict(day=day, trial=name, formal=False, passed=False, error=safe_error(error)),
                         ensure_ascii=False))
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
