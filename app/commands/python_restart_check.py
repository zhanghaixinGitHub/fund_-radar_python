"""常驻 Python 切换前只读检查。由统一入口在启动锁内调用，不创建任务管理器。"""

import sys
from datetime import UTC, datetime, timedelta

from sqlalchemy import text

from app.db.session import get_engine
from app.services.fund_exposure_common import PROJECT, read
from app.services.simulation_recovery import check_storage


def check_files(root):
    jobs = root / "sync-center/jobs.json"
    if jobs.exists() and any(j["status"] in {"QUEUED", "RUNNING"} for j in read(jobs)["jobs"]):
        raise RuntimeError("SYNC_JOB")
    daily = root / "daily-recovery"
    for ticket in (daily / "armed.json", *(daily / "funds").glob("*/armed.json")):
        if ticket.exists() and read(ticket)["enabled"] is not False:
            raise RuntimeError("ACTIVE_BATCH")


def check_database(conn, started):
    # 旧进程遗留的历史采集行不能当成本进程的同步，原记录保持不变。
    active = conn.execute(text("""
        SELECT EXISTS (SELECT 1 FROM simulation_market_refresh WHERE status='RUNNING')
            OR EXISTS (SELECT 1 FROM nav_sync_state WHERE status IN ('QUEUED','RUNNING'))
            OR EXISTS (SELECT 1 FROM source_sync_run WHERE status IN ('QUEUED','RUNNING')
                       AND (started_at IS NULL OR started_at >= :started))
    """), {"started": started}).scalar_one()
    if active:
        raise RuntimeError("ACTIVE_SYNC")


def preflight(created):
    from app.main import market_runtime_version

    release = market_runtime_version()
    started = datetime(1, 1, 1, tzinfo=UTC) + timedelta(microseconds=created // 10)
    if created <= 0 or started > check_storage():
        raise RuntimeError("PROCESS_TIME")
    with get_engine().connect() as conn:
        conn.execute(text("SET TRANSACTION READ ONLY"))
        conn.execute(text("SET LOCAL statement_timeout='5s'"))
        check_database(conn, started)
    check_files(PROJECT / ".local-runs")
    return release


if __name__ == "__main__":
    try:
        print(preflight(int(sys.argv[1])))
    except Exception:
        # 数据库或配置异常可能包含敏感信息，统一入口仅接收失败码。
        sys.exit(1)
