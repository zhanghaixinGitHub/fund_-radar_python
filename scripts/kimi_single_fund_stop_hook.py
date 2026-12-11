"""把单基金 Codex Stop 判定转换为 Kimi Stop 退出码。"""

import argparse
import json
import subprocess
import sys
from pathlib import Path


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--fund-code", required=True)
    args = parser.parse_args()
    if len(args.fund_code) != 6 or not args.fund_code.isdecimal():
        parser.error("基金代码必须为六位数字")
    project = Path(__file__).resolve().parents[1]
    try:
        completed = subprocess.run(
            [
                sys.executable,
                "-X",
                "utf8",
                "-B",
                "-m",
                "app.commands.fund_daily_gate",
                "--action",
                "hook",
                "--fund-code",
                args.fund_code,
            ],
            cwd=project,
            stdin=sys.stdin,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=55,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        print("Kimi Stop 验收适配器未能完成，按 Kimi fail-open 规则放行。", file=sys.stderr)
        return 1
    if completed.returncode != 0:
        print("Kimi Stop 验收入口异常，按 Kimi fail-open 规则放行。", file=sys.stderr)
        return 1
    try:
        decision = json.loads(completed.stdout)
    except (json.JSONDecodeError, TypeError):
        print("Kimi Stop 验收返回格式异常，按 Kimi fail-open 规则放行。", file=sys.stderr)
        return 1
    if decision.get("decision") == "block":
        print(decision.get("reason") or "每日任务尚未验收完成。", file=sys.stderr)
        return 2
    print("{}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
