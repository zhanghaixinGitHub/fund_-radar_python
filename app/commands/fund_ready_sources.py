"""供统一维护入口调用。仅为本人正份额预取收盘原件，不创建批次、不启动调度。"""

import argparse
import json
from datetime import timedelta
from time import monotonic

from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

from app.db.session import get_engine
from app.integrations import tushare_access
from app.services.direction_1d_protocol import ZONE, calendar, digest
from app.services.fund_evidence_quotes import CSI_KEY, provider_symbol
from app.services.fund_exposure_common import now
from app.services.fund_f03_sources import Unavailable, _reason
from app.services.fund_ready_account import _holdings
from app.services.fund_ready_index_precision import owner_id
from app.services.fund_ready_index_window import ERRORS, Deferred, window
from app.services.fund_ready_sources import ReadySources
from app.services.fund_ready_sources_receipts import receipt
from app.services.prediction_trial_v2 import storage_check

SYMBOLS = {"002112": ("000300.SH", "000905.SH", "000171.SH"),
           "008888": ("000300.SH", "000905.SH", "980017.SZ")}


def selected(holdings, code=None, symbol=None):
    """公共指数只取一次。使用时仍须分基金逐条查变。"""
    result = {}
    for fund, symbols in SYMBOLS.items():
        if fund not in holdings or (code and code != fund):
            continue
        for item in symbols:
            if not symbol or item == symbol:
                result.setdefault(item, fund)
    return result


def _observe(sources, funds, symbol, period, cutoff, owner_hash):
    row = dict(status="PENDING", symbol=symbol, period=period, provider_symbol=provider_symbol(symbol),
               consumers=funds, checks={}, observed=False)
    for code in funds:
        try:
            item = sources.observe(code, symbol, period)
            row.update(**item, observed=True)
            row["checks"][code] = "OBSERVED"
        except ERRORS as exc:
            row["checks"][code] = _reason(exc)
            if isinstance(exc, Deferred):
                row.update(attempts=exc.attempts, retry_at=exc.retry_at)
    if row["observed"] and symbol == CSI_KEY:
        review = sources.precision(receipt(row["locator"]), cutoff, owner_hash=owner_hash, purpose="PREDICTION")
        row.update(precision_status=review["status"], precision=review)
        if review["status"] != "MATCH":
            row["reason"] = review["status"]
            return row
    failures = [v for v in row["checks"].values() if v != "OBSERVED"]
    if failures:
        row["reason"] = failures[0]
    else:
        row["status"] = "OBSERVED"
    return row


def prefetch_held(*, at=None, period=None, budget=None, clock=now, code=None, symbol=None):
    """每次重读本人持仓和登记，已收件重放验证。不在单次调用中循环等待重试。"""
    deadline = monotonic() + 45
    result = dict(status="PENDING", period=period, cutoff=None, items=[], retry_at=None)

    def guard():
        if budget:
            budget()
        if monotonic() >= deadline:
            raise TimeoutError

    try:
        try:
            period, cutoff = window(at or clock(), period)
            result.update(period=period, cutoff=cutoff.isoformat())
            window(clock(), period)
        except Unavailable as exc:
            if str(exc) == "LATE":
                return {**result, "status": "OUTSIDE_WINDOW", "reason": "LATE"}
            raise
        guard()
        start = clock().astimezone(ZONE).replace(hour=0, minute=0, second=0, microsecond=0)
        storage_check(start.isoformat())
        owner = owner_id()
        funds = [c for c in SYMBOLS if (not code or code == c) and c in _holdings(owner, c)]
        if not funds:
            return {**result, "status": "NO_POSITIVE_POSITION"}
        with get_engine().begin() as conn:
            conn.execute(text("SET TRANSACTION READ ONLY"))
            sources = ReadySources(conn, budget=guard, clock=clock)
            for index in selected(funds, code, symbol):
                guard()
                users = [c for c in funds if index in SYMBOLS[c]]
                row = _observe(sources, users, index, period, cutoff, digest(owner))
                result["items"].append(row)
                if row.get("retry_at"):
                    result["retry_at"] = min(result["retry_at"] or row["retry_at"], row["retry_at"])
        if result["items"] and all(row["status"] == "OBSERVED" for row in result["items"]):
            result["status"] = "OBSERVED"
    except ERRORS as exc:
        result["reason"] = _reason(exc)
    except SQLAlchemyError:
        result["reason"] = "REGISTRY_OR_ACCOUNT_UNAVAILABLE"
    return result


def prefetch_exchange(code, *, period=None, budget=None):
    """单独启用的场内日线。保留原 --held 的指数范围和本入口的 45 秒总预算。"""
    if code != "008888":
        return dict(status="PENDING", reason="WRONG_SHARE")
    return _prefetch_exchange(code, period=period, budget=budget)


def _prefetch_exchange(code, *, period, budget):
    if code == "002112":
        from app.services.fund_002112_quotes import acquire
    elif code == "008888":
        from app.services.fund_008888_quotes import acquire
    else:
        return dict(status="PENDING", reason="WRONG_SHARE")

    deadline = monotonic() + 45

    def guard():
        if budget:
            budget()
        if monotonic() >= deadline:
            raise TimeoutError

    try:
        at = now()
        period, _ = window(at, period)
        guard()
        if code not in _holdings(owner_id(), code):
            return dict(status="NO_POSITIVE_POSITION", network_requests=0)
        guard()
        try:
            result = acquire(period, budget=guard)
            return dict(status="OBSERVED" if result["ready_for_recheck"] else "PENDING", **result)
        finally:
            storage_check(at.isoformat())
    except TimeoutError:
        return dict(status="PENDING", reason="WINDOW_OR_BUDGET")
    except ERRORS as exc:
        reason = _reason(exc)
        return dict(status="OUTSIDE_WINDOW" if reason == "LATE" else "PENDING", reason=reason)
    except SQLAlchemyError:
        return dict(status="PENDING", reason="REGISTRY_OR_ACCOUNT_UNAVAILABLE")


def prefetch_trial_close(code, *, period=None):
    """同一窗口、账户和 45 秒总预算内预收一只基金。收齐和允许用于研究分别核对。"""
    if code == "002112":
        from app.services.fund_002112_quotes import SYMBOLS as exchange_symbols
    elif code == "008888":
        from app.services.fund_008888_quotes import SYMBOLS as exchange_symbols
        from app.services.fund_008888_quotes import symbols_at
    else:
        return dict(status="PENDING", reason="WRONG_SHARE")
    deadline = monotonic() + 45
    result = dict(status="PENDING", fund_code=code, expected=len(SYMBOLS[code]) + len(exchange_symbols))

    def guard():
        if monotonic() >= deadline:
            raise TimeoutError

    try:
        at = now().astimezone(ZONE)
        try:
            day, cutoff = window(at, period)
        except Unavailable as exc:
            # 原窗口把过早和过期统一拒绝。仅为尚未开窗的本交易日给出可复核时刻。
            opening = at.replace(hour=17, minute=0, second=0, microsecond=0)
            if (str(exc) == "LATE" and period in (None, at.date().isoformat()) and at < opening
                    and at.date() in calendar()[0]):
                return dict(result, status="OUTSIDE_WINDOW", reason="WAIT_FOR_CLOSE", period=at.date().isoformat(),
                            opens_at=opening.isoformat(), cutoff=(opening + timedelta(hours=7, minutes=30)).isoformat())
            raise
        result.update(period=day, cutoff=cutoff.isoformat())
        owner = owner_id()
        if code not in _holdings(owner, code):
            return dict(result, status="NO_POSITIVE_POSITION")
        if code == "008888":
            exchange_symbols = symbols_at(cutoff - timedelta(hours=7, minutes=30))

        def check_scope():
            guard()
            if window(now(), day) != (day, cutoff) or owner_id() != owner or code not in _holdings(owner, code):
                raise Unavailable("SCOPE_CHANGED")
            guard()

        # 只传单只基金。复用已保存原件和原来的限流、重试记录，不调用全持仓入口。
        guard()
        indices = result["indices"] = prefetch_held(code=code, period=day, budget=guard, clock=now)
        check_scope()
        items = indices["items"]
        # 可能在进入场内行情之前就因限流等原因返回，巡检仍须遵守来源的等待时间。
        if indices.get("retry_at"):
            result["retry_at"] = indices["retry_at"]
        # 000171 供应商已实收时，中证精度许可待核不影响另一已授权的股票接口。
        # 原行的 PENDING 状态和限制原因原样返回，绝不据此放行 000171。
        pending_precision = [r for r in items if code == "002112" and r["symbol"] == CSI_KEY
                             and r["status"] == "PENDING" and r["observed"] is True
                             and r.get("precision_status") == r.get("reason") == "NO_PERMISSION"
                             and r["checks"] == {code: "OBSERVED"} and r.get("locator")]
        if pending_precision:
            result["review"] = [CSI_KEY]
        waiting = [row for row in items if row["status"] != "OBSERVED" and row not in pending_precision]
        # 本地仍可核对指数旧件。停用接口没有首收时，保留该缺口并单独核股票许可。
        allowed_pending = {"EMPTY", "NOT_PUBLISHED"}
        if not tushare_access.is_free("index_daily"):
            allowed_pending.update({"PAID_API_DISABLED", "NO_PERMISSION", "DENIED"})
        if (indices["status"] != ("PENDING" if waiting or pending_precision else "OBSERVED") or indices.get("reason")
                or indices["period"] != day or indices["cutoff"] != cutoff.isoformat()
                or len(items) != len(SYMBOLS[code]) or {row["symbol"] for row in items} != set(SYMBOLS[code])
                or not all(row["period"] == day and row["consumers"] == [code] for row in items)
                or not all(row["status"] == "PENDING" and row.get("reason") in allowed_pending
                           and not row["observed"] and row["checks"] == {code: row["reason"]} for row in waiting)):
            return dict(result, reason=indices.get("reason", "INDEX_RECEIPTS"))
        fetch = _prefetch_exchange if code == "002112" else prefetch_exchange
        exchange = result["exchange"] = fetch(code, period=day, budget=guard)
        check_scope()
        if (exchange.get("fund_code") != code or exchange.get("period") != day
                or exchange.get("cutoff") != cutoff.isoformat()
                or set(exchange.get("rows", {})) != set(exchange_symbols)):
            return dict(result, reason=exchange.get("reason", "CLOSE_RECEIPTS"))
        missing = [row["symbol"] for row in waiting]
        missing.extend(k for k, row in exchange["rows"].items() if row["status"] != "OBSERVED")
        result.update(missing=missing, observed=result["expected"] - len(missing))
        retry_times = [row["retry_at"] for row in [*waiting, *exchange["rows"].values()] if row.get("retry_at")]
        if retry_times:
            result["retry_at"] = min(retry_times)
        if exchange["status"] != "OBSERVED" or len(missing) > len(waiting):
            return dict(result, reason="CLOSE_RECEIPTS")
        if waiting:
            return dict(result, reason="INDEX_RECEIPTS")
        return dict(result, reason="PRECISION_REVIEW") if pending_precision else dict(result, status="OBSERVED")
    except TimeoutError:
        return dict(result, reason="WINDOW_OR_BUDGET")
    except ERRORS as exc:
        reason = _reason(exc)
        return dict(result, status="OUTSIDE_WINDOW" if reason == "LATE" else "PENDING", reason=reason)
    except SQLAlchemyError:
        return dict(result, reason="REGISTRY_OR_ACCOUNT_UNAVAILABLE")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--fund-code", choices=sorted(SYMBOLS))
    parser.add_argument("--symbol", choices=("000300.SH", "000905.SH", "980017.SZ", "000171.SH"))
    parser.add_argument("--held", action="store_true", help="为两只境内试点的正份额取当日去重后的指数")
    parser.add_argument("--exchange", action="store_true", help="仅为 008888 预收目标 ETF 和已核披露前十股的场内收盘")
    parser.add_argument("--trial-close", action="store_true", help="仅为 008888 一次预收 3 个指数和 11 项场内收盘")
    parser.add_argument("--date", help="交易日 YYYY-MM-DD，默认按北京时间 17:00 至次日 00:30 前的窗口选取")
    args = parser.parse_args(argv)
    if args.trial_close:
        if args.held or args.exchange or args.symbol or args.fund_code != "008888":
            parser.error("--trial-close 只与 --fund-code 008888 和可选的 --date 一起使用")
        result = prefetch_trial_close(args.fund_code, period=args.date)
        print(json.dumps(result, sort_keys=True))
        return 0 if result["status"] in {"OBSERVED", "NO_POSITIVE_POSITION"} else 2
    if args.exchange:
        if args.held or args.symbol or args.fund_code != "008888":
            parser.error("--exchange 只与 --fund-code 008888 和可选的 --date 一起使用")
        result = prefetch_exchange(args.fund_code, period=args.date)
        print(json.dumps(result, sort_keys=True))
        return 0 if result["status"] in {"OBSERVED", "NO_POSITIVE_POSITION"} else 2
    if args.held and (args.fund_code or args.symbol) or not args.held and not (args.fund_code and args.symbol):
        parser.error("请使用 --held 或同时指定 --fund-code、--symbol")
    if args.fund_code and args.symbol not in SYMBOLS[args.fund_code]:
        parser.error("该基金没有指定的指数口径")
    result = prefetch_held(period=args.date, code=args.fund_code, symbol=args.symbol)
    print(json.dumps(result, sort_keys=True))
    return 0 if result["status"] in {"OBSERVED", "NO_POSITIVE_POSITION"} else 2


if __name__ == "__main__":
    raise SystemExit(main())
