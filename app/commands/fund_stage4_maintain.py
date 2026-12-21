"""第四阶段按持仓和当前窗口预取。默认仅查看，--collect 才会发起获准的请求。"""

import argparse
import json
import time
from datetime import datetime, timedelta
from datetime import time as local_time

from app.services.direction_1d_protocol import ZONE, calendar, canonical, digest
from app.services.fund_daily_market_clock import latest_us_close
from app.services.fund_evidence_index import Scope
from app.services.fund_exposure_common import PROJECT, now
from app.services.fund_f03_impact import require
from app.services.fund_ready_account import _holdings
from app.services.prediction_trial_v2 import storage_check


def window(at):
    """只规划正在开放的窗口。跨午夜仍属于原交易日，周末不凭空新建行情日。"""
    require(at.tzinfo is not None, "PREFETCH_TIMEZONE")
    at = at.astimezone(ZONE)
    day = at.date()
    start = datetime.combine(day, local_time(), ZONE)
    if at.time() >= local_time(17) or at.time() < local_time(0, 30):
        period = day - timedelta(days=1) if at.time() < local_time(0, 30) else day
        cutoff = datetime.combine(period + timedelta(days=1), local_time(0, 30), ZONE)
        sessions = calendar()[0]
        if sessions[0] <= period <= sessions[-1] and period in sessions:
            return "CN", str(period), cutoff
    cutoff = start.replace(hour=7)
    if at < cutoff:
        close = latest_us_close(cutoff)
        # 该窗口只接当夜刚结束的交易日。既有休市日事实由批次按实际市场日重验。
        if start <= close <= at:
            return "US", str(close.date()), cutoff
    return None


def _bound_owner():
    path = PROJECT / ".local-runs" / "automation-owner" / "account.json"
    require(path.resolve() == path and 0 < path.stat().st_size <= 4096, "PREFETCH_OWNER")
    identity = json.loads(path.read_bytes())["owner_user_id"]
    require(bool(identity), "PREFETCH_OWNER")
    return identity


def _treasury(scope, *, budget, clock):
    from app.db.session import get_nav_sample_storage_engine
    from app.services.fund_ready_sources import ReadySources
    from app.services.fund_stage4_treasury import maintain

    with get_nav_sample_storage_engine().connect() as conn, conn.begin() as tx:
        provider = ReadySources(conn, budget=budget, clock=clock)
        result = maintain(provider, scope, budget=budget, clock=clock)
        budget()
        require(result["status"] in {"COLLECTED", "REUSED", "PENDING"}, "PREFETCH_PHASE")
        # 预取仅落同版原件，绝不提前签发本轮正式用途回执。
        tx.rollback()
        return result


def run(*, collect=False, clock=now):
    at = clock()
    current = window(at)
    if current is None:
        return dict(status="OUTSIDE_WINDOW", requests=0)
    region, period, cutoff = current
    if not collect:
        return dict(status="PREVIEW", region=region, period=period, cutoff=cutoff.isoformat(), requests=0)
    since = at.astimezone(ZONE).replace(hour=0, minute=0, second=0, microsecond=0).isoformat()
    storage_check(since)
    end = time.monotonic() + 45

    def budget():
        if time.monotonic() >= end or window(clock()) != current:
            raise TimeoutError("PREFETCH_WINDOW_CLOSED")

    budget()
    try:
        if region == "CN":
            from app.commands.fund_ready_sources import prefetch_held

            return prefetch_held(at=at, period=period, budget=budget, clock=clock)
        owner = _bound_owner()
        held = _holdings(owner, "017437")
        if not held:
            return dict(status="NO_POSITIVE_POSITION", requests=0)
        scope = Scope(digest(owner), "017437", "prefetch-" + period, cutoff.isoformat())

        def verify():
            budget()
            require(owner == _bound_owner() and held == _holdings(owner, "017437"), "PREFETCH_POSITION_CHANGED")

        verify()
        result = _treasury(scope, budget=budget, clock=clock)
        verify()
        return result
    finally:
        storage_check(since)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--collect", action="store_true", help="只收取当前窗口、当前正份额和已有许可范围的资料。")
    args = parser.parse_args()
    try:
        result = run(collect=args.collect)
    except TimeoutError:
        result = {"status": "PENDING", "reason": "WINDOW_OR_BUDGET"}
    print(canonical(result))
    return 2 if result["status"] == "PENDING" else 0


if __name__ == "__main__":
    raise SystemExit(main())
