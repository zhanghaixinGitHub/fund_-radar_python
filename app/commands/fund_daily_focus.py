"""单基金回执短查询。所有细项沿用原始清单，禁止用摘要签收或打分。"""

import argparse
import json
from pathlib import Path

from app.services.fund_daily_focus import encode, focus
from app.services.fund_daily_quality import CODES


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run-dir", required=True, type=Path)
    parser.add_argument("--fund-code", required=True, choices=sorted(CODES))
    parser.add_argument("--section", choices=("overview", "gaps", "local"), default="overview")
    parser.add_argument("--offset", type=int, default=0)
    parser.add_argument("--field")
    parser.add_argument("--required-date")
    parser.add_argument("--if-version")
    args = parser.parse_args(argv)
    try:
        payload = encode(focus(**vars(args)))
    except (KeyError, TypeError, ValueError, OSError, RuntimeError) as exc:
        code = str(exc) if str(exc).startswith("FOCUS_") else "FOCUS_CHECK_ORIGINAL_BATCH"
        print(json.dumps({"error": code, "read_only": True}))
        return 2
    print(payload)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
