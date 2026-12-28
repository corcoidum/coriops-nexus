"""혈액 회차 보류는 검토·보고 이력과 별도로 추가만 한다."""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql as pg


revision = "0008_lab_holds"
down_revision = "0007_lab_safety"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "lab_holds", sa.Column("id", pg.UUID(as_uuid=True), primary_key=True),
        sa.Column("case_id", pg.UUID(as_uuid=True), sa.ForeignKey("lab_cases.id"), nullable=False, unique=True),
        sa.Column("case_version", sa.Integer(), nullable=False),
        sa.Column("reason", sa.Text(), nullable=False), sa.Column("held_by", sa.Text(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint("reason IN ('REVIEW_UNKNOWN','CORRECTION','LATE_REPLY')", name="ck_lab_hold_reason"),
    )
    op.execute("CREATE TRIGGER lab_holds_no_update BEFORE UPDATE OR DELETE ON lab_holds "
               "FOR EACH ROW EXECUTE FUNCTION coriops_append_only()")
    op.execute("CREATE TRIGGER lab_holds_no_truncate BEFORE TRUNCATE ON lab_holds "
               "FOR EACH STATEMENT EXECUTE FUNCTION coriops_append_only()")


def downgrade():
    # 구버전은 보류를 볼 수 없다. 보류가 있는 DB에서 종결 보호를 묵시적으로 없애지 않는다.
    op.execute("LOCK TABLE lab_holds IN ACCESS EXCLUSIVE MODE")
    op.execute("DO $$ BEGIN IF EXISTS (SELECT FROM lab_holds) THEN "
               "RAISE EXCEPTION 'LAB_HOLDS_EXIST'; END IF; END $$")
    op.drop_table("lab_holds")
