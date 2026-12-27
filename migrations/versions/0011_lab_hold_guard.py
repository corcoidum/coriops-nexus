"""보류 회차의 새 종결을 DB가 거부한다. 기존 행은 읽거나 고치지 않는다."""

from alembic import op


revision = "0011_lab_hold_guard"
down_revision = "0010_corrections"
branch_labels = None
depends_on = None


def upgrade():
    # 앱 버전·버전 비교 누락과 무관하게 적용한다. 완료 후 회신(LATE_REPLY)처럼 이미 끝난 확인은 보존하고 바꾸지 못하게 한다.
    # CHECK 위반과 달리 행 값이 든 DETAIL을 만들지 않는다. 문구에도 값을 넣지 않는다.
    op.execute("""
        CREATE FUNCTION coriops_held_no_close() RETURNS trigger LANGUAGE plpgsql SET search_path = pg_catalog AS $$
        BEGIN
            IF EXISTS (SELECT FROM public.lab_holds WHERE case_id = OLD.id) THEN
                RAISE EXCEPTION 'LAB_CASE_HELD' USING ERRCODE = 'check_violation';
            END IF;
            RETURN NEW;
        END;
        $$
    """)
    op.execute("""
        CREATE TRIGGER lab_cases_held_no_close BEFORE UPDATE ON lab_cases FOR EACH ROW
        WHEN (NEW.checked_at IS DISTINCT FROM OLD.checked_at OR NEW.checked_by IS DISTINCT FROM OLD.checked_by)
        EXECUTE FUNCTION coriops_held_no_close()
    """)
    # 외래키 확인의 KEY SHARE 잠금은 종결 UPDATE를 막지 못한다. 보류가 원행을 직접 갱신해 순서를 하나로 정한다.
    # 값은 그대로다. 잠금만 잡으면 REPEATABLE READ 종결이 보류를 못 본 채 확정될 수 있어 새 행 버전을 남긴다.
    op.execute("""
        CREATE FUNCTION coriops_hold_locks_case() RETURNS trigger LANGUAGE plpgsql SET search_path = pg_catalog AS $$
        BEGIN
            UPDATE public.lab_cases SET version = version WHERE id = NEW.case_id;
            RETURN NEW;
        END;
        $$
    """)
    op.execute("CREATE TRIGGER lab_holds_lock_case BEFORE INSERT ON lab_holds "
               "FOR EACH ROW EXECUTE FUNCTION coriops_hold_locks_case()")


def downgrade():
    # 보류가 있는 DB에서 종결 차단을 묵시적으로 없애지 않는다. 복귀는 변경 전 백업의 별도 복원으로 한다.
    op.execute("LOCK TABLE lab_holds IN ACCESS EXCLUSIVE MODE")
    op.execute("DO $$ BEGIN IF EXISTS (SELECT FROM lab_holds) THEN "
               "RAISE EXCEPTION 'LAB_HOLDS_EXIST'; END IF; END $$")
    op.execute("DROP TRIGGER lab_holds_lock_case ON lab_holds")
    op.execute("DROP TRIGGER lab_cases_held_no_close ON lab_cases")
    op.execute("DROP FUNCTION coriops_hold_locks_case()")
    op.execute("DROP FUNCTION coriops_held_no_close()")
