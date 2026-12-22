"""008888 第七阶段。precheck 只查前提，run 先预检，complete-saved 接收原答，verify 只复核。"""

import argparse
import json
import re
from subprocess import TimeoutExpired

from sqlalchemy.exc import SQLAlchemyError

from app.services.fund_008888_rehearsal import brief, complete_saved, precheck, run, verify


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("precheck", "run", "complete-saved", "verify"))
    parser.add_argument("--day", required=True, help="已有真实结束记录的 008888 批次日期，YYYY-MM-DD")
    parser.add_argument("--trial", help="新演练省略则生成唯一编号，复验时必填")
    parser.add_argument("--review-blocked", action="store_true",
                        help="仅在诊断资料缺口时使用。预检缺证也调用一次模型，仍按原规则阻断。")
    args = parser.parse_args(argv)
    if args.review_blocked and args.action != "run":
        parser.error("仅 run 可指定 --review-blocked")
    if args.action in {"verify", "complete-saved"} and not args.trial:
        parser.error("复验请指定 --trial")
    if args.action == "precheck" and args.trial:
        parser.error("预检不创建演练，不能指定 --trial")
    try:
        if args.action == "precheck":
            result = precheck(args.day)
            print(json.dumps(result, ensure_ascii=False, separators=(",", ":")))
            return 0 if result["prerequisites_met"] else 3
        handler = {"run": run, "verify": verify, "complete-saved": complete_saved}[args.action]
        report = handler(args.day, args.trial, **({"review_blocked": True} if args.review_blocked else {}))
        print(json.dumps(brief(report), ensure_ascii=False, separators=(",", ":")))
        return 0 if report["passed"] else 3
    except (OSError, ValueError, TypeError, KeyError, IndexError, RuntimeError, AttributeError, ArithmeticError,
            SQLAlchemyError, TimeoutExpired) as exc:
        # 任何异常都不输出原文、模型响应、数据库地址或外部请求参数。
        reason = str(exc) if isinstance(exc, ValueError) else ""
        if not re.fullmatch(r"[A-Z][A-Z_0-9]{2,90}", reason):
            reason = type(exc).__name__
        print(json.dumps(dict(error=reason, passed=False, formal=False, published=False, orders=0)))
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
