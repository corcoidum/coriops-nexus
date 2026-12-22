"""엑셀 출력의 직원 식별자와 추가 전용 보호. 과거 출력자는 추정하지 않는다."""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql as pg


revision = "0006_export_actor"
down_revision = "0005_lab_cases"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("ledger_exports", sa.Column("actor_id", pg.UUID(as_uuid=True), nullable=True))
    op.create_foreign_key("fk_export_actor", "ledger_exports", "staff", ["actor_id"], ["id"])
    # 기존 행의 NULL은 유지하되 이후 INSERT에는 출력자를 강제한다.
    op.execute("ALTER TABLE ledger_exports ADD CONSTRAINT ck_export_actor CHECK (actor_id IS NOT NULL) NOT VALID")
    op.execute("CREATE TRIGGER ledger_exports_no_update BEFORE UPDATE OR DELETE ON ledger_exports "
               "FOR EACH ROW EXECUTE FUNCTION coriops_append_only()")
    op.execute("CREATE TRIGGER ledger_exports_no_truncate BEFORE TRUNCATE ON ledger_exports "
               "FOR EACH STATEMENT EXECUTE FUNCTION coriops_append_only()")


def downgrade():
    op.execute("DROP TRIGGER ledger_exports_no_truncate ON ledger_exports")
    op.execute("DROP TRIGGER ledger_exports_no_update ON ledger_exports")
    op.drop_constraint("ck_export_actor", "ledger_exports", type_="check")
    op.drop_constraint("fk_export_actor", "ledger_exports", type_="foreignkey")
    op.drop_column("ledger_exports", "actor_id")
