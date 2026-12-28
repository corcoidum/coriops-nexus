"""접수·인계 요청과 처리 결과. 기존 회차에 요청 근거를 소급 생성하지 않는다."""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql as pg


revision = "0009_form_events"
down_revision = "0008_lab_holds"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "form_events",
        sa.Column("id", pg.UUID(as_uuid=True), primary_key=True),
        sa.Column("request_id", pg.UUID(as_uuid=True), nullable=False),
        sa.Column("actor_id", pg.UUID(as_uuid=True), sa.ForeignKey("staff.id"), nullable=False),
        sa.Column("operation", sa.Text(), nullable=False),
        sa.Column("phase", sa.Text(), nullable=False),
        sa.Column("fingerprint", sa.Text(), nullable=False),
        sa.Column("targets", pg.JSONB(), nullable=False),
        sa.Column("result_id", pg.UUID(as_uuid=True)),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("request_id", "phase", name="uq_form_phase"),
    )
    op.execute("CREATE TRIGGER form_events_no_update BEFORE UPDATE OR DELETE ON form_events "
               "FOR EACH ROW EXECUTE FUNCTION coriops_append_only()")
    op.execute("CREATE TRIGGER form_events_no_truncate BEFORE TRUNCATE ON form_events "
               "FOR EACH STATEMENT EXECUTE FUNCTION coriops_append_only()")


def downgrade():
    # 발급만 된 폼도 이전 앱에서는 재전송·대상 확인 근거를 잃는다.
    op.execute("LOCK TABLE form_events IN ACCESS EXCLUSIVE MODE")
    op.execute("DO $$ BEGIN IF EXISTS (SELECT FROM form_events) THEN "
               "RAISE EXCEPTION 'FORM_EVENTS_EXIST'; END IF; END $$")
    op.drop_table("form_events")
