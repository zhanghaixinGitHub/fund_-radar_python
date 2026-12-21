"""F02 追加式小索引。20261216_48 固定使用本版本，后续结构变更另作迁移。"""

from sqlalchemy import CheckConstraint, Column, ForeignKey, Index, String, Table, Text, text

from app.db.base import Base

meta = Base.metadata
NODE_KEY = "research_evidence_node.id"
node = Table(
    "research_evidence_node", meta,
    Column("id", String(64), primary_key=True),
    Column("kind", String(16), nullable=False),
    Column("lookup_key", String(64), nullable=False),
    Column("payload", Text, nullable=False),
    CheckConstraint("kind IN ('SOURCE','PARSE','FACT','ROUTE','RESULT','MANIFEST')", name="ck_research_node_kind"),
    CheckConstraint("length(id)=64 AND length(lookup_key)=64", name="ck_research_node_key"),
)
Index("ix_research_node_lookup", node.c.kind, node.c.lookup_key)
for name in ("PARSE", "MANIFEST"):
    condition = text(f"kind='{name}'")
    Index("uq_research_" + name.lower(), node.c.lookup_key, unique=True,
          postgresql_where=condition, sqlite_where=condition)

edge = Table(
    "research_evidence_edge", meta,
    Column("parent", ForeignKey(NODE_KEY), primary_key=True),
    Column("child", ForeignKey(NODE_KEY), primary_key=True),
    Column("role", String(16), primary_key=True),
    CheckConstraint("parent<>child AND role IN ('INPUT','REVISION')", name="ck_research_edge"),
)
Index("ix_research_edge_child", edge.c.child, edge.c.role)
revision = text("role='REVISION'")
Index("uq_research_successor", edge.c.parent, unique=True, postgresql_where=revision, sqlite_where=revision)
Index("uq_research_predecessor", edge.c.child, unique=True, postgresql_where=revision, sqlite_where=revision)

relation = Table(
    "research_evidence_relation", meta,
    Column("id", String(64), primary_key=True),
    Column("domain", String(64), nullable=False),
    Column("subject", String(128), nullable=False),
    Column("related", String(128), nullable=False),
    Column("kind", String(24), nullable=False),
    Column("valid_from", String(10), nullable=False),
    Column("valid_until", String(10)),
    Column("disclosed", String(32), nullable=False),
    Column("version", String(64), nullable=False),
    Column("supersedes", String(64), ForeignKey("research_evidence_relation.id"), unique=True),
    CheckConstraint("subject<>related AND (valid_until IS NULL OR valid_from<valid_until)",
                    name="ck_research_relation"),
)
Index("ix_research_relation_reverse", relation.c.domain, relation.c.related, relation.c.valid_from)
Index("ix_research_relation_forward", relation.c.domain, relation.c.subject, relation.c.disclosed)

usage = Table(
    "research_evidence_use", meta,
    Column("id", String(64), primary_key=True),
    Column("fact_id", ForeignKey(NODE_KEY), nullable=False),
    Column("owner_hash", String(64), nullable=False),
    Column("fund_code", String(6), nullable=False),
    Column("batch_id", String(128), nullable=False),
    Column("cutoff", String(32), nullable=False),
    Column("check_hash", String(64), nullable=False),
    Column("payload", Text, nullable=False),
    CheckConstraint("length(owner_hash)=64 AND length(fund_code)=6", name="ck_research_use_scope"),
)
Index("ix_research_use_batch", usage.c.owner_hash, usage.c.fund_code, usage.c.batch_id, usage.c.cutoff)
Index("ix_research_use_fact", usage.c.fact_id, usage.c.fund_code)
TABLES = (node, edge, relation, usage)
