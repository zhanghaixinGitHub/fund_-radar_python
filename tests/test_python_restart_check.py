"""独立 Python 切换只读关卡，不访问真实任务队列或数据库。"""

from datetime import UTC, datetime

import pytest
from app.commands import python_restart_check as restart
from app.services.fund_exposure_common import save
from sqlalchemy import create_engine, text
from sqlalchemy.pool import NullPool


@pytest.mark.parametrize("status", ["QUEUED", "RUNNING", "SUCCEEDED", "FAILED"])
def test_queue_prevents_interruption(tmp_path, status):
    path = tmp_path / "sync-center/jobs.json"
    save(path, dict(jobs=[dict(status=status)]))
    before = path.read_bytes()
    if status in {"QUEUED", "RUNNING"}:
        with pytest.raises(RuntimeError, match="SYNC_JOB"):
            restart.check_files(tmp_path)
    else:
        restart.check_files(tmp_path)
    assert path.read_bytes() == before


@pytest.mark.parametrize("segment", ["", "funds/008888/", "funds/002112/"])
def test_cannot_interrupt_armed_batch(tmp_path, segment):
    ticket = tmp_path / "daily-recovery" / segment / "armed.json"
    save(ticket, dict(enabled=True))
    with pytest.raises(RuntimeError, match="ACTIVE_BATCH"):
        restart.check_files(tmp_path)
    ticket.write_bytes(b"{}")
    with pytest.raises(ValueError):
        restart.check_files(tmp_path)


@pytest.mark.parametrize("table", ["simulation_market_refresh", "nav_sync_state", "source_sync_run"])
def test_only_prior_process_orphans_are_ignored(table):
    start = datetime(2026, 12, 18, tzinfo=UTC).isoformat()
    with create_engine("sqlite://", poolclass=NullPool).connect() as conn:
        for name in ["simulation_market_refresh", "nav_sync_state", "source_sync_run"]:
            conn.execute(text(f"CREATE TABLE {name} (status text,started_at timestamp)"))
        conn.execute(text("INSERT INTO source_sync_run VALUES ('RUNNING','2026-10-09')"))
        restart.check_database(conn, start)
        conn.execute(text(f"INSERT INTO {table} VALUES ('RUNNING',:at)"), dict(at=start))
        with pytest.raises(RuntimeError, match="ACTIVE_SYNC"):
            restart.check_database(conn, start)


def test_running_market_version_includes_both_sources_and_dispatch():
    from app.core.service_version import MODULES, python_version
    from app.main import market_runtime_version

    assert {"services.simulation_market", "services.official_fund_nav", "services.tushare_fund_sync",
            "integrations.tushare_access", "integrations.tushare", "integrations.tushare_market_reference",
            "services.prediction_review_v2_publication", "api.routes.prediction_review_v2"} <= MODULES.keys()
    assert market_runtime_version() == python_version()
