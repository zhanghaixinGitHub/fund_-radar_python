"""增加同版事实和使用索引。无旧表改写，不回填历史。"""

from alembic import op
from app.models.fund_evidence_v1 import TABLES

revision = "20261216_48"
down_revision = "20261126_47"
branch_labels = None
depends_on = None


def upgrade():
    conn = op.get_bind()
    for table in TABLES:
        table.create(conn, checkfirst=False)
        if conn.dialect.name == "postgresql":
            op.execute(f"CREATE TRIGGER {table.name}_immutable BEFORE UPDATE OR DELETE ON {table.name} "
                       "FOR EACH ROW EXECUTE FUNCTION reject_prediction_review_v2_release_mutation()")


def downgrade():
    conn = op.get_bind()
    if op.get_context().as_sql:
        raise RuntimeError("须在线确认未产生证据引用，不能离线删除索引")
    if conn.dialect.name == "postgresql":
        # 在同一事务锁住全部新表，避免查空之后、删表之前有新证据提交。忙时直接拒绝回退。
        names = ", ".join(table.name for table in TABLES)
        conn.exec_driver_sql(f"LOCK TABLE {names} IN ACCESS EXCLUSIVE MODE NOWAIT")
    for table in TABLES:
        if conn.exec_driver_sql(f"SELECT EXISTS(SELECT 1 FROM {table.name})").scalar():
            raise RuntimeError("已使用研究索引，保留版本和引用。请只关闭新写入")
    for table in reversed(TABLES):
        table.drop(conn, checkfirst=False)
