"""F02 仅按固定摘要和倒排键读取。调用方持有事务，禁止在这里提交或取最新版本。"""

import json

from sqlalchemy import and_, exists, or_, select, text
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert

from app.models.fund_evidence_v1 import edge, node, relation, usage
from app.services.direction_1d_protocol import canonical, digest

LIMIT = 4096


def require(value, code):
    if not value:
        raise ValueError("F02_" + code)


def _bounded(result):
    rows = list(result)
    require(len(rows) <= LIMIT, "QUERY_LIMIT")
    return rows


def _put(conn, table, values):
    require(conn.in_transaction(), "TRANSACTION_REQUIRED")
    insert = {"postgresql": pg_insert, "sqlite": sqlite_insert}[conn.dialect.name]
    conn.execute(insert(table).values(**values).on_conflict_do_nothing())
    query = select(table).where(*(c == values[c.name] for c in table.primary_key.columns))
    row = conn.execute(query).mappings().first()
    require(row and dict(row) == values, "CONFLICTING_IMMUTABLE_VERSION")


def lock(conn, *, exclusive=False):
    """登记引用可以并行，登记更正时短暂互斥。SQLite 隔离夹具由写事务串行。"""
    if conn.dialect.name == "postgresql":
        fn = "pg_advisory_xact_lock" if exclusive else "pg_advisory_xact_lock_shared"
        conn.execute(text(f"SELECT {fn}(:v)"), {"v": int(digest("research-evidence-v1")[:15], 16)})


def put_node(conn, kind, lookup, payload, parents=()):
    keys = sorted(set(parents))
    record = {"kind": kind, "lookup_key": digest(lookup), "parents": keys, "data": payload}
    version = digest(record)
    raw = canonical(record)
    require(len(raw.encode()) <= 65536, "METADATA_SIZE_LIMIT")
    _put(conn, node, {"id": version, "kind": kind, "lookup_key": record["lookup_key"], "payload": raw})
    for parent in keys:
        _put(conn, edge, {"parent": parent, "child": version, "role": "INPUT"})
    return version


def read_node(conn, version, kind=None):
    row = conn.execute(select(node).where(node.c.id == version)).mappings().first()
    require(row is not None, "UNKNOWN_VERSION")
    record = json.loads(row["payload"])
    require((kind is None or row["kind"] == kind) and digest(record) == version and record["kind"] == row["kind"]
            and record["lookup_key"] == row["lookup_key"], "VERSION_DIGEST")
    parents = conn.execute(select(edge.c.parent).where(edge.c.child == version, edge.c.role == "INPUT")
                           .limit(LIMIT + 1)).scalars()
    require(sorted(_bounded(parents)) == record["parents"], "DEPENDENCY_CHANGED")
    return record


def versions(conn, kind, lookup):
    return sorted(_bounded(conn.execute(select(node.c.id).where(node.c.kind == kind,
                           node.c.lookup_key == digest(lookup)).limit(LIMIT + 1)).scalars()))


def put_relation(conn, fields):
    version = digest(fields)
    _put(conn, relation, {"id": version, **fields})
    return version


def _relation(row):
    value = dict(row)
    identity = value.pop("id")
    require(digest(value) == identity, "RELATION_DIGEST")
    return dict(row)


def read_relation(conn, key):
    row = conn.execute(select(relation).where(relation.c.id == key)).mappings().first()
    require(row is not None, "UNKNOWN_RELATION")
    return _relation(row)


def reverse(conn, domains, related, effective, cutoff):
    # valid_until 为右开日期。更正于截点之后披露时，原版在历史查询中继续可见。
    changed = relation.alias("changed")
    replaced = exists(select(1).where(changed.c.supersedes == relation.c.id,
                                      changed.c.disclosed <= cutoff, changed.c.valid_from <= effective))
    stmt = select(relation).where(
        relation.c.domain.in_(domains), relation.c.related.in_(related),
        relation.c.valid_from <= effective, relation.c.disclosed <= cutoff,
        or_(relation.c.valid_until.is_(None), relation.c.valid_until > effective), ~replaced,
    ).order_by(relation.c.id).limit(LIMIT + 1)
    return [_relation(r) for r in _bounded(conn.execute(stmt).mappings())]


def put_use(conn, fields, payload):
    version = digest({"keys": fields, "data": payload})
    raw = canonical(payload)
    require(len(raw.encode()) <= 24576, "USE_SIZE_LIMIT")
    _put(conn, usage, {**fields, "id": version, "payload": raw})
    return version


def read_use(conn, key, scope):
    row = conn.execute(select(usage).where(usage.c.id == key,
                       *(usage.c[k] == scope[k] for k in ("owner_hash", "fund_code", "batch_id", "cutoff"))))
    match = row.mappings().first()
    require(match is not None, "RECEIPT_SCOPE")
    fields = dict(match)
    value = json.loads(fields.pop("payload"))
    fields.pop("id")
    require(digest({"keys": fields, "data": value}) == key, "RECEIPT_DIGEST")
    return fields, value


def current(conn, identity):
    return not conn.execute(select(exists().where(edge.c.role == "REVISION", edge.c.parent == identity))).scalar_one()


def successors(conn, root):
    """只沿实际依赖边查下游，修订边不算旧版本的使用者。"""
    deps = select(edge.c.child.label("id")).where(edge.c.parent == root, edge.c.role == "INPUT").cte(
        "downstream", recursive=True)
    deps = deps.union(select(edge.c.child).join(deps, and_(edge.c.parent == deps.c.id, edge.c.role == "INPUT")))
    return sorted(_bounded(conn.execute(select(deps.c.id).limit(LIMIT + 1)).scalars()))


def revise(conn, old, new):
    lock(conn, exclusive=True)
    before, after = read_node(conn, old), read_node(conn, new)
    require(old != new and before["kind"] == after["kind"] and before["lookup_key"] == after["lookup_key"],
            "REVISION_SCOPE")
    require(current(conn, new), "REVISION_CYCLE")
    _put(conn, edge, {"parent": old, "child": new, "role": "REVISION"})


def changed_inputs(conn, identity):
    links = select(edge.c.parent.label("id")).where(edge.c.child == identity, edge.c.role == "INPUT").cte(
        "upstream", recursive=True)
    links = links.union(select(edge.c.parent).join(links, and_(edge.c.child == links.c.id, edge.c.role == "INPUT")))
    return sorted(_bounded(conn.execute(select(edge.c.parent).where(
        edge.c.role == "REVISION", or_(edge.c.parent.in_(select(links.c.id)), edge.c.parent == identity)
    ).limit(LIMIT + 1)).scalars()))
