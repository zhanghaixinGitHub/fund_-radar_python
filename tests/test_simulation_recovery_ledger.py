"""用内存账本执行同一组查询。只替换 PostgreSQL 的日期和类型转换语法。"""

import json
import sqlite3
from datetime import UTC, date, datetime
from unittest.mock import MagicMock

import pytest
from app.services import simulation_recovery_ledger as ledger

OWNER = "70656cf3-f11e-46c9-a744-21f5a5cb8685"
NOW = datetime(2026, 12, 18, 10, tzinfo=ledger.ZONE)


@pytest.fixture
def account(monkeypatch, tmp_path):
    db = sqlite3.connect(":memory:")
    db.row_factory = sqlite3.Row
    db.executescript(f"""
        CREATE TABLE sim_account (user_id);
        CREATE TABLE user_account (user_id, status);
        CREATE TABLE sim_position (user_id, fund_code, snapshot);
        CREATE TABLE sim_order (user_id, fund_code, trade_date, eligible_date, side, status);
        CREATE TABLE sim_plan (plan_id, user_id, fund_code, status, scheduled_date, execution_date,
                               end_date, max_periods, reported_ordered_periods);
        CREATE TABLE sim_plan_execution (plan_id, status, scheduled_date, execution_date, created_at, message);
        CREATE TABLE sim_job_state (job_name, status, attempted_at, completed_at, message);
        INSERT INTO sim_account VALUES ('{OWNER}');
        INSERT INTO user_account VALUES ('{OWNER}', 'ACTIVE');
    """)
    engine = MagicMock()
    conn = engine.connect.return_value.__enter__.return_value

    def execute(statement, params=None):
        sql = str(statement).strip()
        if sql == "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY":
            return
        assert sql.startswith("SELECT")
        sql = sql.replace("(snapshot->>'shares')::numeric", "cast(snapshot->>'shares' AS REAL)")
        sql = sql.replace("(e.created_at AT TIME ZONE 'Asia/Shanghai')::date", "date(e.created_at, '+8 hours')")
        bindings = {}
        for key, value in (params or {}).items():
            if isinstance(value, datetime):
                value = value.astimezone(UTC)
            bindings[key] = value.isoformat() if isinstance(value, date) else value
        rows = [dict(r) for r in db.execute(sql, bindings)]
        for row in rows:
            for key, value in row.items():
                if key.endswith("_date") or key == "recorded_on":
                    row[key] = date.fromisoformat(value)
                if key in {"completed_at", "attempted_at"} and value:
                    row[key] = datetime.fromisoformat(value)
        result = MagicMock()
        result.scalar_one.return_value = next(iter(rows[0].values())) if rows else None
        result.mappings.return_value.__iter__.return_value = iter(rows)
        result.mappings.return_value.one_or_none.return_value = rows[0] if rows else None
        return result

    conn.execute.side_effect = execute
    binding = tmp_path / ".local-runs/automation-owner/account.json"
    binding.parent.mkdir(parents=True)
    binding.write_text(json.dumps({"owner_user_id": OWNER}), encoding="utf-8")
    monkeypatch.setattr(ledger, "PROJECT", tmp_path)
    monkeypatch.setattr(ledger, "core_engine", lambda: engine)
    try:
        yield db, engine
    finally:
        db.close()


def test_scope_and_business_limits(account):
    db, engine = account
    for owner, code, units in [(OWNER, "008888", "123.456"), (OWNER, "000002", "0"), ("other", "000003", "9")]:
        snapshot = json.dumps(dict(fundCode=code, shares=units))
        db.execute("INSERT INTO sim_position VALUES (?,?,?)", (owner, code, snapshot))
    db.executescript(f"""
        INSERT INTO sim_order VALUES
            ('{OWNER}','008888','2026-12-17','2026-12-18','SELL','PENDING'),
            ('{OWNER}','017437','2026-12-18','2026-12-21','BUY','PENDING'),
            ('{OWNER}','017437','2026-12-18','2026-12-21','BUY','PENDING'),
            ('{OWNER}','000004','2026-12-17','2026-12-18','SELL','CONFIRMED'),
            ('other','000003','2026-12-17','2026-12-18','BUY','PENDING');
        INSERT INTO sim_plan VALUES
            (1,'{OWNER}','002112','ACTIVE','2026-12-19','2026-12-21','2026-12-21',3,1),
            (2,'{OWNER}','000005','PAUSED','2026-12-18','2026-12-18',NULL,NULL,0),
            (3,'other','000006','ACTIVE','2026-12-18','2026-12-18',NULL,NULL,0),
            (4,'{OWNER}','000007','ACTIVE','2026-12-18','2026-12-18','2026-12-17',NULL,0),
            (5,'{OWNER}','000008','ACTIVE','2026-12-18','2026-12-18',NULL,2,1);
        INSERT INTO sim_plan_execution VALUES
            (5,'ORDERED','2026-12-17','2026-12-17','2026-12-17T02:00:00+00:00','private');
    """)
    result = ledger.read_ledger(NOW)
    assert result["codes"] == ["002112", "008888", "017437"]
    assert result["positive_codes"] == ["008888"]
    assert result["pending_codes"] == ["008888", "017437"]
    assert result["active_codes"] == ["002112"]
    assert result["counts"]["pending"] == 3
    assert result["pending_orders"][1]["count"] == 2
    assert result["plans"][0]["state"] == "FUTURE"
    assert result["alerts"] == []
    assert result["owner_hash"] == ledger.digest(OWNER)
    assert result["settlement_job"]["status"] == "UNKNOWN"
    assert not any(v in json.dumps(result) for v in [OWNER, "123.456", "private"])
    conn = engine.connect.return_value.__enter__.return_value
    assert "REPEATABLE READ, READ ONLY" in str(conn.execute.call_args_list[0].args[0])
    engine.dispose.assert_called_once()


@pytest.mark.parametrize(("utc_hour", "minute", "state"), [
    (1, 59, "WAITING_10"), (2, 0, "DUE"), (6, 59, "DUE"), (7, 0, "EXPIRED"),
])
def test_cutoffs_and_stale_plan(account, utc_hour, minute, state):
    db, _ = account
    db.executescript(f"""
        INSERT INTO sim_plan VALUES
            (1,'{OWNER}','002112','ACTIVE','2026-12-17','2026-12-17',NULL,NULL,0),
            (2,'{OWNER}','008888','ACTIVE','2026-12-18','2026-12-18',NULL,NULL,0);
    """)
    result = ledger.read_ledger(datetime(2026, 12, 18, utc_hour, minute, tzinfo=UTC))
    assert [p["state"] for p in result["plans"]] == ["EXPIRED", state]
    assert result["counts"]["missed"] == 0
    assert result["alerts"][0]["date"] == "2026-12-17"
    assert result["counts"]["expired"] == (2 if state == "EXPIRED" else 1)


def test_history_follows_execution_and_beijing_recording_dates(account):
    db, _ = account
    db.executescript(f"""
        INSERT INTO sim_plan VALUES
            (1,'{OWNER}','002112','ACTIVE','2026-12-18','2026-12-18',NULL,NULL,0),
            (2,'{OWNER}','008888','ENDED','2026-11-10','2026-11-10',NULL,NULL,0),
            (3,'other','000003','ACTIVE','2026-12-18','2026-12-18',NULL,NULL,0);
        INSERT INTO sim_plan_execution VALUES
            (1,'SKIPPED','2026-12-17','2026-12-17','2026-12-17T02:00:00+00:00','尚无可核验的同源单位净值。'),
            (1,'SKIPPED','2026-12-18','2026-12-18','2026-12-18T02:00:00+00:00','private'),
            (2,'MISSED','2026-11-04','2026-11-04','2026-11-18T15:59:59+00:00','private'),
            (2,'MISSED','2026-11-05','2026-11-05','2026-11-18T16:00:00+00:00','private'),
            (2,'MISSED','2026-11-07','2026-11-09','2026-12-17T16:00:00+00:00','private'),
            (3,'MISSED','2026-12-18','2026-12-18','2026-12-18T02:00:00+00:00','private');
        INSERT INTO sim_job_state VALUES
            ('settlement','SUCCEEDED','2026-12-18T01:59:00+00:00','2026-12-18T02:00:00+00:00','private');
    """)
    result = ledger.read_ledger(NOW)
    assert result["counts"]["review"] == 1
    assert result["counts"]["due"] == 0
    assert result["counts"]["missed"] == 2
    assert result["counts"]["missed_recorded_today"] == 1
    assert result["counts"]["missed_today"] == 0
    assert result["history_start"] == "2026-11-19"
    assert result["missed"][1] == dict(fund_code="008888", scheduled_date="2026-11-07",
                                       execution_date="2026-11-09", recorded_on="2026-12-18", count=1)
    assert result["counts"]["skipped"] == 2
    assert result["counts"]["skipped_today"] == 1
    assert [s["reason"] for s in result["skipped"]] == ["NO_VERIFIABLE_NAV", "OTHER"]
    assert result["settlement_job"]["completed_at"] == NOW.isoformat()
    assert "private" not in json.dumps(result)


def test_inactive_changed_or_failed_binding_fails_closed(account, monkeypatch):
    db, engine = account
    db.execute("UPDATE user_account SET status='DISABLED'")
    with pytest.raises(ValueError, match="^LEDGER_READ_FAILED$"):
        ledger.read_ledger(NOW)
    db.execute("UPDATE user_account SET status='ACTIVE'")
    monkeypatch.setattr(ledger, "_owner", MagicMock(side_effect=[OWNER, "replaced"]))
    with pytest.raises(ValueError, match="^LEDGER_READ_FAILED$"):
        ledger.read_ledger(NOW)
    assert engine.dispose.call_count == 2
    with pytest.raises(ValueError, match="TIMEZONE_REQUIRED"):
        ledger.read_ledger(NOW.replace(tzinfo=None))
