"""只读真实批次。演练的输入与结果只写入隔离核验目录。"""

import argparse
import json
import sys

from app.services.fund_008888_round_prepare import DAY
from app.services.fund_008888_round_trial import finish, start, verify


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("start", "finish", "verify"))
    parser.add_argument("--trial", required=True)
    parser.add_argument("--day", default=DAY, help="已结束的 008888 原批次日期 YYYY-MM-DD，省略时沿用 12 月 20 日演练")
    parser.add_argument("--keep-evidence", action="store_true", help="仅 start 可用，将本次隔离核验材料单独留存")
    args = parser.parse_args(argv)
    if args.keep_evidence and args.action != "start":
        parser.error("--keep-evidence 仅适用于 start")
    try:
        if args.action == "finish":
            raw = sys.stdin.buffer.read(16_385)
            if len(raw) > 16_384:
                raise ValueError("CHIP_REPLAY_RESPONSE_SIZE")
            output = finish(args.trial, json.loads(raw.decode("utf-8-sig")), day=args.day)
        else:
            output = (start if args.action == "start" else verify)(
                args.trial, day=args.day, **({"keep_evidence": True} if args.keep_evidence else {}))
    except (KeyError, TypeError, ValueError, AttributeError, OSError, RuntimeError) as exc:
        cause = str(exc) if str(exc).startswith("CHIP_REPLAY_") else type(exc).__name__
        print(json.dumps(dict(error=cause, published=False, accepted=False)))
        return 2
    print(json.dumps(output, ensure_ascii=False, separators=(",", ":")))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
