"""008888 原派发的两个程序步骤。只向原会话交付一次审阅，任何阻断都直接收尾。"""

import argparse
import json
import re
import sys
import traceback
from pathlib import Path

from app.services import fund_008888_joint as joint
from app.services import fund_daily_budget as budget
from app.services import fund_daily_guard as guard
from app.services.fund_daily_scope import single_run_name
from app.services.fund_exposure_common import PROJECT, now


def _check(info):
    if (info.get("meter") != "OBSERVED" or info.get("stop_new_work") is not False
            or info.get("business_allowed") is False):
        raise guard.WorkStopped(info)
    return info


def run(directory, action, backend, line=None):
    ticket = budget._check_binding(directory, now(), "008888")
    joint.require(ticket.get("identity") and ticket.get("work_guard") and not ticket.get("independent_rerun")
                  and ticket.get("token_reserve") == guard.WAIT_POLICY, "TICKET")
    if action == "prepare":
        def check():
            return _check(guard.before_work(directory, now(), "check"))

        return joint.prepare(directory, ticket, backend, check)
    joint.require(action == "submit" and line, "INPUT")
    return joint.submit(directory, ticket, backend, line, guard.delivery_scope,
                        lambda: _check(guard.delivery_check(directory, now())))


def execute(action):
    from app.commands import fund_daily_start_check as start
    from app.services import fund_008888_daily_business as backend

    _, at = start._scheduled_session("008888")
    joint.require(at.date() >= start.JOINT_FROM, "HISTORICAL")
    directory = PROJECT / ".local-runs" / single_run_name(at, "008888")
    joint.require(directory.resolve() == directory, "PATH")
    return run(directory, action, backend, answer_line() if action == "submit" else None)


def answer_line():
    return sys.stdin.buffer.read(4 * joint.MAX_ANSWER + 8).decode("utf-8-sig").rstrip("\r\n")


def main(executor=execute):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--fund-code", required=True, choices=["008888"])
    parser.add_argument("--action", required=True, choices=["prepare", "submit"])
    args = parser.parse_args()
    try:
        result = executor(args.action)
        if result.get("status") == "REVIEW_ONCE":
            result["review"] = joint.transport_parts(result["review"])
    except guard.WorkStopped as stopped:
        result = dict(status="STOP", reason=stopped.info.get("status"), total_tokens=stopped.info.get("total_tokens"))
    except Exception as exc:
        safe = str(exc) if type(exc) is ValueError and re.fullmatch(r"[A-Z][A-Z0-9_]{2,95}", str(exc)) else None
        last = traceback.extract_tb(exc.__traceback__)[-1]
        result = dict(status="STOP", reason=safe or type(exc).__name__, step=args.action,
                      location=f"{Path(last.filename).name}:{last.lineno}")
    print(json.dumps(result, ensure_ascii=False, separators=(",", ":")))
    return 0 if result.get("status") in {"REVIEW_ONCE", "AWAIT_STOP"} else 2


if __name__ == "__main__":
    raise SystemExit(main())
