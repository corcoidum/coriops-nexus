"""독립 원의뢰 대조와 결과별 검토·보고 이력. 기존 검토 여부는 미확정으로 둔다."""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql as pg


revision = "0007_lab_safety"
down_revision = "0006_export_actor"
branch_labels = None
depends_on = None


def upgrade():
    # 원의뢰에 남긴 회차 UUID가 기본키다. 접수보다 먼저 올 수 있으므로 FK로 만들지 않는다.
    op.create_table(
        "lab_orders", sa.Column("id", pg.UUID(as_uuid=True), primary_key=True),
        sa.Column("chart_no", sa.Text(), nullable=False), sa.Column("patient_name", sa.Text(), nullable=False),
        sa.Column("received_date", sa.Date(), nullable=False), sa.Column("exam_kinds", pg.JSONB(), nullable=False),
        sa.Column("report_ref", sa.Text(), nullable=False, unique=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint("report_ref <> '' AND report_ref = btrim(report_ref)", name="ck_lab_order_ref"),
    )
    # 미리보기나 대조 도중 원의뢰가 교체되지 않도록 기존 추가 전용 보호를 재사용한다.
    op.execute("CREATE TRIGGER lab_orders_no_update BEFORE UPDATE OR DELETE ON lab_orders "
               "FOR EACH ROW EXECUTE FUNCTION coriops_append_only()")
    op.execute("CREATE TRIGGER lab_orders_no_truncate BEFORE TRUNCATE ON lab_orders "
               "FOR EACH STATEMENT EXECUTE FUNCTION coriops_append_only()")
    op.add_column("lab_cases", sa.Column("reviewed_at", sa.DateTime(timezone=True)))
    op.add_column("lab_cases", sa.Column("reviewed_by", sa.Text()))
    op.add_column("lab_cases", sa.Column("review_history", pg.JSONB(), nullable=False, server_default="[]"))


def downgrade():
    op.drop_column("lab_cases", "review_history")
    op.drop_column("lab_cases", "reviewed_by")
    op.drop_column("lab_cases", "reviewed_at")
    op.drop_table("lab_orders")
