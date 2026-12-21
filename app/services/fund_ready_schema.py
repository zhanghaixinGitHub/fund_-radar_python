"""仅接入 F02 的四张追加表。拒绝跳版、半部署及保护失效。"""

from hashlib import sha256
from pathlib import Path
from uuid import uuid4

from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy import CheckConstraint, inspect, text
from sqlalchemy.exc import DBAPIError

from app.models.fund_evidence_v1 import TABLES, node

ROOT = Path(__file__).resolve().parents[2]
BASE = "20261126_47"
REV = "20261216_48"
GUARD = "reject_prediction_review_v2_release_mutation"


def _require(ok, reason):
    if not ok:
        raise ValueError("F02_SCHEMA_" + reason)


def _inspect_table(conn, inspector, table):
    name = table.name
    columns = inspector.get_columns(name)
    _require([(c["name"], str(c["type"]), c["nullable"]) for c in columns] ==
             [(c.name, str(c.type), c.nullable) for c in table.columns], "COLUMNS")
    _require(inspector.get_pk_constraint(name)["constrained_columns"] == list(table.primary_key.columns.keys()), "PK")
    constraints = {row["name"] for row in inspector.get_check_constraints(name)}
    _require(constraints == {c.name for c in table.constraints if isinstance(c, CheckConstraint)}, "CHECK")
    fks = {(tuple(row["constrained_columns"]), row["referred_table"], tuple(row["referred_columns"]))
           for row in inspector.get_foreign_keys(name)}
    _require(fks == {((fk.parent.name,), fk.column.table.name, (fk.column.name,)) for fk in table.foreign_keys}, "FK")
    unique = {tuple(row["column_names"]) for row in inspector.get_unique_constraints(name)}
    _require(unique == {(c.name,) for c in table.columns if c.unique}, "UNIQUE")
    indexes = {row["name"]: row for row in inspector.get_indexes(name) if not row.get("duplicates_constraint")}
    for idx in table.indexes:
        row = indexes.get(idx.name, {})
        _require(row.get("column_names") == list(idx.columns.keys()) and bool(row["unique"]) == idx.unique, "INDEX")
        cond = idx.dialect_options["postgresql"]["where"]
        where = row.get("dialect_options", {}).get("postgresql_where")
        _require((not where and cond is None) or (cond is not None and where and
                 all(p in where for p in str(cond).split("="))), "PREDICATE")
    trigger = conn.scalar(text("""
        SELECT count(*) FROM pg_trigger WHERE tgrelid=to_regclass(:name) AND NOT tgisinternal
        AND tgname=:trigger AND tgenabled IN ('O','A') AND tgtype=27 AND tgqual IS NULL
        AND tgfoid=to_regprocedure(:guard)
    """), dict(name=name, trigger=name + "_immutable", guard=GUARD + "()"))
    _require(trigger == 1, "TRIGGER")
    return dict(indexes=len(table.indexes), foreign_keys=len(fks), checks=len(constraints), immutable=True,
                has_rows=conn.exec_driver_sql(f"SELECT EXISTS(SELECT 1 FROM {name})").scalar_one())


def inspect_schema(conn):
    _require(conn.dialect.name == "postgresql" and conn.exec_driver_sql(
        "SELECT current_schema()").scalar_one() == "public", "DATABASE")
    versions = conn.exec_driver_sql("SELECT version_num FROM alembic_version").scalars().all()
    _require(versions in ([BASE], [REV]), "REVISION")
    guard = conn.execute(text("""
        SELECT prorettype::regtype::text, prosrc FROM pg_proc
        WHERE oid=to_regprocedure(:guard) AND pronamespace='public'::regnamespace
    """), dict(guard=GUARD + "()")).first()
    _require(guard and guard[0] == "trigger" and "raise exception" in guard[1].lower(), "GUARD")
    inspector = inspect(conn)
    exists = [inspector.has_table(t.name) for t in TABLES]
    _require(exists == [versions == [REV]] * len(TABLES), "PARTIAL")
    return dict(revision=versions[0], guard=True, tables={
        t.name: _inspect_table(conn, inspector, t) for t in TABLES if versions == [REV]})


def _probe(conn):
    key = sha256(uuid4().bytes).hexdigest()
    probe = conn.begin_nested()
    try:
        conn.execute(node.insert().values(id=key, kind="SOURCE", lookup_key=key, payload="{}"))
        _require(conn.scalar(node.select().where(node.c.id == key)) == key, "READBACK")
        for statement in (node.update().values(payload="[]"), node.delete()):
            try:
                with conn.begin_nested():
                    conn.execute(statement.where(node.c.id == key))
            except DBAPIError as exc:
                if "release is append only" not in str(exc.orig):
                    raise
            else:
                raise ValueError("F02_SCHEMA_MUTATION")
    finally:
        probe.rollback()
    _require(conn.scalar(node.select().where(node.c.id == key)) is None, "PROBE_LEAK")
    return dict(insert_read=True, update_blocked=True, delete_blocked=True, rolled_back=True)


def _upgrade(conn):
    cfg = Config(str(ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(ROOT / "alembic"))
    _require(ScriptDirectory.from_config(cfg).get_heads() == [REV], "HEAD")
    conn.exec_driver_sql("LOCK TABLE alembic_version IN SHARE ROW EXCLUSIVE MODE NOWAIT")
    before = inspect_schema(conn)
    _require(before["revision"] == BASE, "NOT_BASE")
    cfg.attributes["connection"] = conn
    command.upgrade(cfg, REV)
    after = inspect_schema(conn)
    _require(after["revision"] == REV and not any(t["has_rows"] for t in after["tables"].values()), "UPGRADE")
    return dict(before=before, after=after, probe=_probe(conn))


def deploy(engine, *, apply=False):
    with engine.connect() as conn:
        with conn.begin() as tx:
            rehearsal = _upgrade(conn)
            tx.rollback()
        with conn.begin():
            _require(inspect_schema(conn) == rehearsal["before"], "ROLLBACK")
    if apply:
        with engine.begin() as conn:
            _require(_upgrade(conn) == rehearsal, "REHEARSAL_MISMATCH")
    with engine.begin() as conn:
        conn.exec_driver_sql("SET TRANSACTION READ ONLY")
        current = inspect_schema(conn)
    _require(current == rehearsal["after" if apply else "before"], "FINAL_READBACK")
    return dict(**rehearsal, rehearsal_rolled_back=True, applied=apply, readback=current)
