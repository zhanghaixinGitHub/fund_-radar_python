"""显式运行的 R04 双连接演练。只使用一次性内存 PostgreSQL。"""

from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from threading import Barrier
from time import sleep
from uuid import uuid4

import pytest
from app.models.direction_1d import direction_1d_input_revision, direction_1d_snapshot
from app.repositories import direction_1d as repo
from app.services import direction_1d_inference as inference
from app.services import direction_1d_revisions as revisions
from app.services import fund_information_labels as analysis
from app.services.direction_1d_protocol import canonical, digest
from tests.r04_postgres import isolated_postgres


def concurrent(fn):
    gate = Barrier(2, timeout=10)

    def worker():
        gate.wait()
        return fn()

    with ThreadPoolExecutor(max_workers=2) as pool:
        return list(pool.map(lambda _: worker(), range(2)))


def test_parallel_label_and_revision_first_writes(monkeypatch):
    with isolated_postgres() as db:
        direction_1d_snapshot.create(db.engine)
        direction_1d_input_revision.create(db.engine)
        with db.engine.begin() as c:
            c.exec_driver_sql("""CREATE TABLE fund_dividend (
                fund_code text, source_id text, ex_date date, nav_ex_date date, content_hash text)""")
        for module in (inference, revisions, analysis, repo):
            monkeypatch.setattr(module, "get_engine", lambda: db.engine)
        now = datetime.now(UTC)
        expires = now + timedelta(days=1)
        base, target = (now.date() - timedelta(days=i) for i in (2, 1))
        a = {"nav_date": base.isoformat(), "unit_nav": "1", "content_hash": "base"}
        b = {"nav_date": target.isoformat(), "unit_nav": "1.2", "content_hash": "target"}
        body = {
            "fund_code": "017437",
            "target_nav_date": str(target),
            "base_nav_date": str(base),
            "input": {"source_id": "frozen", "values": [a]},
            "input_snapshot_id": str(uuid4()),
            "target_definition": "UNIT_NAV_DIRECTION",
            "expires_at": expires.isoformat(),
        }

        def job(_):
            return {
                "kind": "FORECAST",
                "state": "SUCCEEDED",
                "result": {"payload_json": canonical(body), "content_hash": digest(body)},
            }

        def navs(c, code, source, start, end):
            return [{"nav_date": day} for day in (base, target) if start <= day <= end]

        def observe(c, code, source, rows, at):
            return [a if row["nav_date"] == base else b for row in rows]

        save = repo.save_snapshot

        def overlap(*args):
            sleep(0.1)  # 放大首次查空至真正写入之间的窗口。
            return save(*args)

        monkeypatch.setattr(repo, "get_job", job)
        monkeypatch.setattr(repo, "source", lambda c: {"source_id": "frozen"})
        monkeypatch.setattr(repo, "navs", navs)
        monkeypatch.setattr(repo, "observe", observe)
        monkeypatch.setattr(repo, "save_snapshot", overlap)
        for regular in (True, False):
            body["task_key"] = f"task-{regular}"
            with pytest.raises(RuntimeError, match="abort"):
                with repo.label_transaction(db.engine, body, repeatable=regular) as c:
                    save(c, "LABEL", body["task_key"], {"incomplete": True}, now, expires)
                    raise RuntimeError("abort")
            get_label = (lambda: inference.labels(uuid4())) if regular else (lambda: analysis.labels(body))
            first, second = concurrent(get_label)
            assert first["snapshot_id"] == second["snapshot_id"]
            assert first["payload_json"] == second["payload_json"]
            b.update(content_hash="corrected", unit_nav="0.9")
            assert get_label()["snapshot_id"] != first["snapshot_id"]
            b.update(content_hash="target", unit_nav="1.2")

        def register():
            data = {"fund_code": "017437", "target_nav_date": str(target), "protocol": "test"}
            with revisions.scope_lock("017437", str(target), "test"), db.engine.begin() as c:
                row = revisions.select_revision(c, data, expires)
                sleep(0.1)
                return row["revision_sequence"]

        assert concurrent(register) == [1, 1]
        with db.engine.connect() as c:
            assert c.exec_driver_sql("SELECT count(*) FROM direction_1d_snapshot").scalar_one() == 4
            assert c.exec_driver_sql("SELECT count(*) FROM direction_1d_input_revision").scalar_one() == 1
            assert c.exec_driver_sql("SELECT count(*) FROM pg_locks WHERE locktype='advisory'").scalar_one() == 0
