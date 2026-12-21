"""开机复核本人模拟账本。只读 Java 已排定的期次，绝不推算、创建或确认订单。"""

import json
import re
from collections import Counter
from datetime import datetime, time, timedelta
from uuid import UUID

from sqlalchemy import text

from app.commands.holding_advice_inventory import PROJECT, core_engine
from app.services.direction_1d_protocol import ZONE, digest

HISTORY_DAYS = 30

_ACCOUNT = """
    SELECT EXISTS (SELECT 1 FROM sim_account a JOIN user_account u USING (user_id)
                   WHERE a.user_id=:owner AND u.status='ACTIVE')
"""
_JOB = """
    SELECT status, attempted_at, completed_at FROM sim_job_state WHERE job_name='settlement'
"""
_POSITIONS = """
    SELECT fund_code, snapshot->>'fundCode' AS snapshot_code FROM sim_position
    WHERE user_id=:owner AND (snapshot->>'shares')::numeric > 0
"""
_PENDING = """
    SELECT fund_code, trade_date, eligible_date, side, count(*) AS n FROM sim_order
    WHERE user_id=:owner AND status='PENDING'
    GROUP BY fund_code, trade_date, eligible_date, side ORDER BY trade_date, fund_code, side, eligible_date
"""
# 与 SimulationRepository.planSelect 和 SimulationService.executePlan 使用相同的结束条件。
_PLANS = """
    SELECT p.fund_code, p.scheduled_date, p.execution_date,
           EXISTS (SELECT 1 FROM sim_plan_execution e WHERE e.plan_id=p.plan_id
                   AND e.scheduled_date=p.scheduled_date) AS already_recorded
    FROM sim_plan p WHERE p.user_id=:owner AND p.status='ACTIVE'
      AND (p.end_date IS NULL OR p.execution_date<=p.end_date)
      AND (p.max_periods IS NULL OR p.reported_ordered_periods +
           (SELECT count(*) FROM sim_plan_execution e WHERE e.plan_id=p.plan_id AND e.status='ORDERED')
           < p.max_periods)
    ORDER BY p.execution_date, p.scheduled_date, p.fund_code, p.plan_id
"""
# 兼顾停机超过 30 天后，Java 在今天才记入的早期期次。入账日与实际执行日分别保留。
_HISTORY = """
    SELECT p.fund_code, e.status, e.scheduled_date, e.execution_date,
           (e.created_at AT TIME ZONE 'Asia/Shanghai')::date AS recorded_on,
           CASE WHEN e.message='尚无可核验的同源单位净值。' THEN 'NO_VERIFIABLE_NAV'
                WHEN e.message='同一计划多个期次顺延到同一天，合并为一次投入。' THEN 'MERGED_SAME_DAY'
                ELSE 'OTHER' END AS reason, count(*) AS n
    FROM sim_plan p JOIN sim_plan_execution e ON e.plan_id=p.plan_id
    WHERE p.user_id=:owner AND e.status IN ('MISSED','SKIPPED','ORDERED')
      AND (e.execution_date>=:first_day OR e.created_at>=:first_instant)
      AND e.execution_date<=:today AND e.created_at<:tomorrow
    GROUP BY p.fund_code, e.status, e.scheduled_date, e.execution_date, recorded_on, reason
    ORDER BY e.execution_date, p.fund_code, e.scheduled_date, recorded_on, e.status, reason
"""


def _owner():
    path = PROJECT / ".local-runs/automation-owner/account.json"
    if path.resolve() != path or not 0 < path.stat().st_size <= 4096:
        raise ValueError("BINDING_FILE")
    value = json.loads(path.read_bytes())["owner_user_id"]
    if str(UUID(value)) != value:
        raise ValueError("BINDING_ID")
    return value


def _code(row):
    value = row["fund_code"]
    if not re.fullmatch("[0-9]{6}", value):
        raise ValueError("FUND_CODE")
    return value


def _state(row, at):
    day = row["execution_date"]
    if row["already_recorded"] or day < row["scheduled_date"]:
        return "REVIEW"
    if day > at.date():
        return "FUTURE"
    if day < at.date() or at.time() >= time(15):
        return "EXPIRED"
    return "WAITING_10" if at.time() < time(10) else "DUE"


def _job(conn):
    row = conn.execute(text(_JOB)).mappings().one_or_none()
    job = dict(job="settlement", status="UNKNOWN", attempted_at=None, completed_at=None)
    if row:
        if row["status"] in {"RUNNING", "SUCCEEDED", "PARTIAL", "FAILED"}:
            job["status"] = row["status"]
        for key in ("attempted_at", "completed_at"):
            if row[key] is not None:
                job[key] = row[key].astimezone(ZONE).isoformat()
    return job


def _snapshot(conn, owner, at):
    today = at.date()
    first = today - timedelta(days=HISTORY_DAYS - 1)
    params = dict(owner=owner, today=today, first_day=first, first_instant=datetime.combine(first, time(), ZONE),
                  tomorrow=datetime.combine(today + timedelta(days=1), time(), ZONE))
    if not conn.execute(text(_ACCOUNT), params).scalar_one():
        raise ValueError("INACTIVE")

    def rows(query):
        return conn.execute(text(query), params).mappings()

    positive = set()
    for row in rows(_POSITIONS):
        code = _code(row)
        if code != row["snapshot_code"]:
            raise ValueError("POSITION")
        positive.add(code)
    pending = []
    for row in rows(_PENDING):
        if row["side"] not in {"BUY", "SELL"}:
            raise ValueError("SIDE")
        pending.append(dict(fund_code=_code(row), trade_date=row["trade_date"].isoformat(),
                            eligible_date=row["eligible_date"].isoformat(), side=row["side"], count=row["n"]))
    pending_codes = {item["fund_code"] for item in pending}
    plans, alerts, missed, skipped = [], [], [], []
    for row in rows(_PLANS):
        state = _state(row, at)
        item = dict(fund_code=_code(row), scheduled_date=row["scheduled_date"].isoformat(),
                    execution_date=row["execution_date"].isoformat(), state=state)
        plans.append(item)
        if state in {"REVIEW", "EXPIRED"}:
            alerts.append(dict(kind=state, fund_code=item["fund_code"], date=item["execution_date"],
                               scheduled_date=item["scheduled_date"], count=1))
    active = {item["fund_code"] for item in plans}
    states = Counter(item["state"] for item in plans)
    counts = dict(positive=len(positive), active=len(plans), pending=sum(item["count"] for item in pending),
                  waiting=states["WAITING_10"], due=states["DUE"], expired=states["EXPIRED"],
                  review=states["REVIEW"], future=states["FUTURE"], missed=0, missed_today=0,
                  missed_recorded_today=0, ordered_today=0, skipped=0, skipped_today=0, skipped_recorded_today=0)
    for row in rows(_HISTORY):
        status, n = row["status"], row["n"]
        if row["execution_date"] == today:
            counts[status.lower() + "_today"] += n
        if status == "ORDERED":
            continue
        if row["recorded_on"] == today:
            counts[status.lower() + "_recorded_today"] += n
        item = dict(fund_code=_code(row), scheduled_date=row["scheduled_date"].isoformat(),
                    execution_date=row["execution_date"].isoformat(), recorded_on=row["recorded_on"].isoformat(),
                    count=n)
        alert = dict(kind=status, fund_code=item["fund_code"], date=item["execution_date"],
                     scheduled_date=item["scheduled_date"], recorded_on=item["recorded_on"], count=n)
        if status == "MISSED":
            missed.append(item)
            counts["missed"] += n
        else:
            item["reason"] = alert["reason"] = row["reason"]
            skipped.append(item)
            counts["skipped"] += n
        alerts.append(alert)
    return dict(as_of=at.isoformat(), today=today.isoformat(), owner_hash=digest(owner),
                history_start=first.isoformat(), history_days=HISTORY_DAYS,
                codes=sorted(positive | active | pending_codes), positive_codes=sorted(positive),
                active_codes=sorted(active), pending_codes=sorted(pending_codes), plans=plans,
                pending_orders=pending, missed=missed, skipped=skipped, counts=counts, alerts=alerts,
                settlement_job=_job(conn))


def read_ledger(at: datetime) -> dict:
    """读取同一数据库快照。at 是本次检查时刻，不能据此重建过去某一时刻的账户。"""
    if at.tzinfo is None or at.utcoffset() is None:
        raise ValueError("LEDGER_TIMEZONE_REQUIRED")
    try:
        owner = _owner()
        engine = core_engine()
        try:
            with engine.connect() as conn:
                conn.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
                result = _snapshot(conn, owner, at.astimezone(ZONE))
        finally:
            engine.dispose()
        if owner != _owner():
            raise ValueError("BINDING_CHANGED")
        return result
    except Exception:
        # 数据库异常和绑定文件内容不得写入无人值守的本地通知。
        raise ValueError("LEDGER_READ_FAILED") from None
