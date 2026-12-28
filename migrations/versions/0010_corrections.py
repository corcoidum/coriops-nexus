"""정정·취소 요청과 교대 사실. 기존 접수에서 요청이나 승인 사실을 추정하지 않는다."""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql as pg


revision = "0010_corrections"
down_revision = "0009_form_events"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "correction_events",
        sa.Column("id", pg.UUID(as_uuid=True), primary_key=True),
        sa.Column("lab_id", pg.UUID(as_uuid=True), sa.ForeignKey("lab_cases.id")),
        sa.Column("exam_id", pg.UUID(as_uuid=True), sa.ForeignKey("exams.id")),
        sa.Column("source_version", sa.Integer(), nullable=False),
        sa.Column("step", sa.Integer(), nullable=False),
        sa.Column("action", sa.Text(), nullable=False),
        sa.Column("reason", sa.Text(), nullable=False),
        sa.Column("evidence", sa.Text(), nullable=False),
        sa.Column("basis", pg.JSONB(), nullable=False),
        sa.Column("actor_id", pg.UUID(as_uuid=True), sa.ForeignKey("staff.id"), nullable=False),
        sa.Column("actor_label", sa.Text(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint("num_nonnulls(lab_id, exam_id) = 1 AND source_version >= 0 AND step > 0"),
        sa.CheckConstraint("action IN ('CORRECT','CANCEL','TAKEOVER','RECHECK')"),
        sa.UniqueConstraint("lab_id", "step"), sa.UniqueConstraint("exam_id", "step"),
    )
    op.execute("CREATE TRIGGER correction_events_no_update BEFORE UPDATE OR DELETE ON correction_events "
               "FOR EACH ROW EXECUTE FUNCTION coriops_append_only()")
    op.execute("CREATE TRIGGER correction_events_no_truncate BEFORE TRUNCATE ON correction_events "
               "FOR EACH STATEMENT EXECUTE FUNCTION coriops_append_only()")


def downgrade():
    op.execute("LOCK TABLE correction_events IN ACCESS EXCLUSIVE MODE")
    op.execute("DO $$ BEGIN IF EXISTS (SELECT FROM correction_events) THEN "
               "RAISE EXCEPTION 'CORRECTION_EVENTS_EXIST'; END IF; END $$")
    op.drop_table("correction_events")
