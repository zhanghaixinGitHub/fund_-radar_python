"""只用 D 盘测试目录中的假调度库和记忆文件。"""

import os
import sqlite3
from contextlib import closing
from datetime import datetime, timedelta

import pytest
from app.commands import fund_daily_start_check as check
from app.commands import fund_daily_start_memory as memory

pytestmark = pytest.mark.skipif(os.name != "nt", reason="仅用于 D 盘工作区")
AT = datetime.fromisoformat("2026-12-22T00:31:00+08:00")
THREAD = "scheduled-thread"


@pytest.fixture
def local(tmp_path, monkeypatch):
    home = tmp_path / "home"
    project = tmp_path / "03-python"
    path = home / "automations/008888/memory.md"
    project.mkdir()
    path.parent.mkdir(parents=True)
    (home / "sqlite").mkdir()
    monkeypatch.chdir(project)
    monkeypatch.setattr(memory, "PROJECT", project)
    monkeypatch.setattr(check, "PROJECT", project)
    monkeypatch.setattr(memory, "now", lambda: AT)
    monkeypatch.setattr(memory, "storage_check", lambda since: None)
    monkeypatch.setenv("CODEX_HOME", str(home))
    monkeypatch.setenv("CODEX_THREAD_ID", THREAD)
    with closing(sqlite3.connect(home / "sqlite/codex.db")) as db:
        db.execute("CREATE TABLE automations(id,status)")
        db.execute("INSERT INTO automations VALUES('008888','ACTIVE')")
        db.execute("CREATE TABLE automation_runs(automation_id,thread_id,created_at,source_cwd,status)")
        db.execute("INSERT INTO automation_runs VALUES('008888',?,?,?,'IN_PROGRESS')",
                   (THREAD, int(AT.timestamp() * 1000) - 200000, str(tmp_path)))
        db.commit()
        yield path, db


def call(capsys, stage="arm", reason="PAUSED_METER"):
    memory.main(["--stage", stage, "--reason", reason])
    captured = capsys.readouterr()
    assert captured.err == ""
    return captured.out.strip()


@pytest.mark.parametrize(("stage", "reason"), [
    ("start_check", "DAILY_START_SESSION_OR_TIME"), ("arm", "PAUSED_METER"),
    ("arm", "NO_POSITIVE_POSITION"), ("prediction", "PAUSED_TOKEN_LIMIT"), ("focus", "FOCUS_OUTPUT_LIMIT"),
])
def test_one_short_entry_per_dispatch(local, capsys, stage, reason):
    path, _ = local
    previous = "已有记忆".encode("utf-8-sig")
    path.write_bytes(previous)
    assert call(capsys, stage, reason) == "RECORDED"
    saved = path.read_bytes()
    assert saved.startswith(previous + b"\n")
    text = saved.decode()
    assert "2026-12-22 00:31:00 +08:00 | 008888 | daily-start STOP" in text
    assert reason in text and stage in text and "结束钩子待核" in text and THREAD not in text
    assert call(capsys, "focus", "PAUSED_TOKEN_RESERVE") == "ALREADY_RECORDED"
    assert path.read_bytes() == saved


@pytest.mark.parametrize("change", [
    "UPDATE automation_runs SET automation_id='002112'", "UPDATE automation_runs SET thread_id='other-thread'",
    "UPDATE automation_runs SET status='PENDING_REVIEW'", "UPDATE automation_runs SET source_cwd='other'",
    "UPDATE automation_runs SET created_at=created_at-86400000", "UPDATE automations SET status='PAUSED'",
    "INSERT INTO automation_runs SELECT * FROM automation_runs",
])
def test_no_unmatched_or_inactive_dispatch(local, capsys, change):
    path, db = local
    db.execute(change)
    db.commit()
    assert call(capsys) == "UNCONFIRMED"
    assert not path.exists()


@pytest.mark.parametrize("mode", ["storage", "changed", "midnight", "home", "unknown", "directory"])
def test_failure_never_creates_memory(local, capsys, monkeypatch, mode):
    path, db = local

    def check_storage(since):
        assert since == "2026-12-22T00:00:00+08:00"
        if mode == "storage":
            raise OSError("sensitive")
        if mode == "changed":
            db.execute("UPDATE automation_runs SET status='CANCELED'")
            db.commit()
        if mode == "midnight":
            monkeypatch.setattr(memory, "now", lambda: AT + timedelta(days=1))

    monkeypatch.setattr(memory, "storage_check", check_storage)
    if mode == "home":
        monkeypatch.delenv("CODEX_HOME")
    if mode == "directory":
        monkeypatch.chdir(path.parent)
    reason = "UNKNOWN_sensitive" if mode == "unknown" else "PAUSED_METER"
    assert call(capsys, reason=reason) == "UNCONFIRMED"
    assert not path.exists()


@pytest.mark.parametrize("mode", ["new", "invalid", "hardlink", "large"])
def test_create_missing_but_never_replace_unsafe_memory(local, capsys, mode):
    path, _ = local
    if mode == "new":
        assert call(capsys) == "RECORDED"
        assert path.read_text(encoding="utf-8").startswith("2026-12-22 ")
        return
    previous = {"hardlink": b"original", "invalid": b"\xff", "large": b"x" * memory.LIMIT}[mode]
    path.write_bytes(previous)
    if mode == "hardlink":
        path.with_name("other.md").hardlink_to(path)
    assert call(capsys) == "UNCONFIRMED"
    assert path.read_bytes() == previous
