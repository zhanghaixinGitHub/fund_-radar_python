"""只读试算原轮。输出不含历史判断的紧凑输入，不触发定时任务或写回业务。"""

import argparse
import json

from app.services.fund_008888_budget_trial import historical_input


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--local", action="store_true", help="增加原件复算，隔离时点待核资料")
    parser.add_argument("--field", help="只读回 29 项中指定一项的核查结果和证据摘要")
    args = parser.parse_args(argv)
    if args.field and not args.local:
        parser.error("--field 需要 --local")
    if args.local:
        from app.services.fund_008888_local_replay import TASKS, trial

        if args.field and args.field not in TASKS:
            parser.error("该项不属于原 29 项清单")
        packet, rows, _ = trial()
        if args.field:
            packet = next(row for row in rows if row["field"] == args.field)
    else:
        packet = historical_input()
    print(json.dumps(packet, ensure_ascii=False, separators=(",", ":")))


if __name__ == "__main__":
    main()
