"""F02 迁移与约束。PostgreSQL 只编译离线语句，实际写入限 SQLite 隔离库。"""

from concurrent.futures import ThreadPoolExecutor
from io import StringIO
from pathlib import Path
from runpy import run_path
from threading import Barrier
from unittest.mock import Mock

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from app.models.fund_evidence_v1 import TABLES, edge, node, relation, usage
from app.repositories import fund_evidence_index as repo
from sqlalchemy import URL, create_engine, func, inspect, select
from sqlalchemy.exc import IntegrityError

VERSIONS = Path(__file__).resolve().parents[1] / "alembic/versions"
NAMES = ["research_evidence_" + suffix for suffix in ("node", "edge", "relation", "use")]


def _revision(name):
    path, = VERSIONS.glob(name + "_*.py")
    return run_path(str(path))


REV = _revision("20261216_48")


def _offline(revision, operation="upgrade"):
    sql = StringIO()
    context = MigrationContext.configure(dialect_name="postgresql", opts={"as_sql": True, "output_buffer": sql})
    with Operations.context(context):
        revision[operation]()
    return " ".join(sql.getvalue().split())


def _apply(conn, operation="upgrade"):
    with Operations.context(MigrationContext.configure(connection=conn)):
        REV[operation]()


@pytest.fixture
def memory():
    engine = create_engine("sqlite://")
    try:
        with engine.begin() as conn:
            conn.exec_driver_sql("PRAGMA foreign_keys=ON")
            _apply(conn)
        yield engine
    finally:
        engine.dispose()


def test_postgres_offline_revision_chain_uses_existing_append_only_function():
    revisions = [_revision(r) for r in ("20261112_44", "20261112_45", "20261116_46", "20261126_47")] + [REV]
    assert [r["down_revision"] for r in revisions[1:]] == [r["revision"] for r in revisions[:-1]]
    fn = "reject_prediction_review_v2_release_mutation()"
    first = _offline(revisions[0])
    assert f"CREATE FUNCTION {fn} RETURNS trigger" in first and "RAISE EXCEPTION" in first
    assert f"EXECUTE FUNCTION {fn}" in _offline(revisions[-2])
    sql = _offline(REV)
    assert sql.count("CREATE TABLE ") == 4 and sql.count("CREATE TRIGGER ") == 4
    assert all(word not in sql for word in ("DROP ", "ALTER ", "INSERT INTO ", "CREATE FUNCTION "))
    for name in NAMES:
        assert f"CREATE TABLE {name} (" in sql
        assert (f"BEFORE UPDATE OR DELETE ON {name} FOR EACH ROW EXECUTE FUNCTION {fn}") in sql
    assert sql.count("CREATE UNIQUE INDEX ") == 4
    assert sql.count("WHERE role='REVISION'") == 2 and "WHERE kind='PARSE'" in sql and "WHERE kind='MANIFEST'" in sql
    with pytest.raises(RuntimeError, match="不能离线"):
        _offline(REV, "downgrade")


def test_postgres_downgrade_locks_all_before_checking_first_nonempty_table(monkeypatch):
    # 只模拟执行顺序，不向 PostgreSQL 发出锁表或删除语句。
    op = REV["op"]
    conn = Mock()
    conn.dialect.name = "postgresql"
    conn.exec_driver_sql.return_value.scalar.return_value = True
    monkeypatch.setattr(op, "get_bind", lambda: conn)
    monkeypatch.setattr(op, "get_context", lambda: Mock(as_sql=False))
    with pytest.raises(RuntimeError, match="保留版本"):
        REV["downgrade"]()
    assert [call.args[0] for call in conn.exec_driver_sql.call_args_list] == [
        "LOCK TABLE " + ", ".join(NAMES) + " IN ACCESS EXCLUSIVE MODE NOWAIT",
        "SELECT EXISTS(SELECT 1 FROM research_evidence_node)",
    ]


def test_sqlite_real_upgrade_and_empty_downgrade_leave_preexisting_table(memory):
    with memory.begin() as conn:
        assert set(inspect(conn).get_table_names()) == set(NAMES)
        assert inspect(conn).get_pk_constraint(edge.name)["constrained_columns"] == ["parent", "child", "role"]
        assert {row["name"] for row in inspect(conn).get_indexes(usage.name)} == {
            "ix_research_use_batch", "ix_research_use_fact"}
        _apply(conn, "downgrade")
        conn.exec_driver_sql("CREATE TABLE old_table (id INTEGER PRIMARY KEY)")
        _apply(conn)
        _apply(conn, "downgrade")
        assert inspect(conn).get_table_names() == ["old_table"]


def _relation():
    return dict(domain="public", subject="fund:002112", related="stock:x", kind="HOLDING",
                valid_from="2026-12-01", valid_until=None, disclosed="2026-12-01T00:00:00+00:00",
                version="a" * 64, supersedes=None)


@pytest.mark.parametrize("relation_only", [False, True])
def test_sqlite_nonempty_refuses_before_dropping_any_table(memory, relation_only):
    with memory.begin() as conn:
        if relation_only:
            repo.put_relation(conn, _relation())
        else:
            repo.put_node(conn, "SOURCE", "sample", {"version": 1})
    with memory.begin() as conn:
        with pytest.raises(RuntimeError, match="已使用研究索引"):
            _apply(conn, "downgrade")
        assert set(inspect(conn).get_table_names()) == set(NAMES)
        assert conn.scalar(select(func.count()).select_from(relation if relation_only else node)) == 1


@pytest.mark.parametrize("kind", ["PARSE", "MANIFEST"])
def test_unique_scope_allows_only_identical_retries(memory, kind):
    with memory.begin() as conn:
        first = repo.put_node(conn, kind, "same", {"v": 1})
        assert repo.put_node(conn, kind, "same", {"v": 1}) == first
        with pytest.raises(ValueError, match="CONFLICTING_IMMUTABLE_VERSION"):
            repo.put_node(conn, kind, "same", {"v": 2})
        assert repo.versions(conn, kind, "same") == [first]
        assert repo.put_node(conn, "FACT", "same", {"v": 1}) != repo.put_node(conn, "FACT", "same", {"v": 2})


def test_revision_cannot_branch_merge_or_reference_missing_identity(memory):
    with memory.begin() as conn:
        a, b, c = [repo.put_node(conn, "FACT", "q", {"v": n}) for n in range(3)]
        repo.revise(conn, a, b)
        for parent, child in ((a, c), (c, b), (a, a), (a, "f" * 64)):
            with pytest.raises(IntegrityError):
                conn.execute(edge.insert().values(parent=parent, child=child, role="REVISION"))
        # 多对多的输入关系不受更正链的唯一约束影响。
        conn.execute(edge.insert(), [dict(parent=p, child=c, role="INPUT") for p in (a, b)])
        assert conn.scalar(select(func.count()).select_from(edge)) == 3


def test_failed_caller_transaction_exposes_no_partial_evidence(memory):
    with pytest.raises(RuntimeError, match="abort"), memory.begin() as conn:
        source = repo.put_node(conn, "SOURCE", "src", {"source": "public"})
        fact = repo.put_node(conn, "FACT", "close", {"v": 1}, [source])
        repo.put_relation(conn, _relation())
        repo.put_use(conn, dict(fact_id=fact, owner_hash="b" * 64, fund_code="002112", batch_id="sample",
                                cutoff="2026-12-16T00:30:00+08:00", check_hash="c" * 64), {"test": True})
        raise RuntimeError("abort")
    with memory.connect() as conn:
        assert not any(conn.scalar(select(func.count()).select_from(table)) for table in TABLES)


@pytest.mark.parametrize("conflicting", [False, True])
def test_concurrent_same_key_one_published_version(tmp_path, conflicting):
    engine = create_engine(URL.create("sqlite", database=str(tmp_path / "race.db")), connect_args={"timeout": 5})
    ready = Barrier(2, timeout=8)

    def writer(value):
        try:
            with engine.begin() as conn:
                ready.wait()
                return repo.put_node(conn, "PARSE", "parser", {"value": value})
        except ValueError as error:
            if str(error) != "F02_CONFLICTING_IMMUTABLE_VERSION":
                raise
            return None

    try:
        with engine.begin() as conn:
            _apply(conn)
        with ThreadPoolExecutor(max_workers=2) as workers:
            results = list(workers.map(writer, (1, 2 if conflicting else 1)))
        assert results.count(None) == int(conflicting)
        with engine.connect() as conn:
            version, = repo.versions(conn, "PARSE", "parser")
            assert set(results) - {None} == {version}
            assert repo.read_node(conn, version)["data"]["value"] in (1, 2)
    finally:
        engine.dispose()
