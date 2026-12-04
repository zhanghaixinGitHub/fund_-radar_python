"""为新预测发布记录提供追加式共用证据。"""

from alembic import op

revision = "20261126_47"
down_revision = "20261116_46"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("""CREATE TABLE prediction_release_evidence (
        content_hash text PRIMARY KEY CHECK (content_hash ~ '^[a-f0-9]{64}$'),
        compressed_payload bytea NOT NULL CHECK (octet_length(compressed_payload)>0)
    )""")
    op.execute("""CREATE TRIGGER prediction_release_evidence_append_only
        BEFORE UPDATE OR DELETE ON prediction_release_evidence
        FOR EACH ROW EXECUTE FUNCTION reject_prediction_review_v2_release_mutation()""")


def downgrade():
    if op.get_bind().exec_driver_sql("SELECT EXISTS(SELECT 1 FROM prediction_release_evidence)").scalar():
        raise RuntimeError("已发布预测的共用证据必须保留")
    op.drop_table("prediction_release_evidence")
