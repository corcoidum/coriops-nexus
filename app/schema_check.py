"""기동과 이관이 쓰기 전에 함께 쓰는 DB 구조 검사. 읽기만 하고, 원인마다 고정 코드 하나를 돌려준다."""

from sqlalchemy import text
from sqlalchemy.engine import Connection


HEAD = "0011_lab_hold_guard"

# (필요해지는 이관 번호, 표, 트리거, 원인 코드의 앞부분, PostgreSQL 16이 돌려주는 정의)
TRIGGERS = (
    (9, "form_events", "form_events_no_update", "FORM_EVENTS_TRIGGER",
     "CREATE TRIGGER form_events_no_update BEFORE DELETE OR UPDATE ON public.form_events "
     "FOR EACH ROW EXECUTE FUNCTION coriops_append_only()"),
    (9, "form_events", "form_events_no_truncate", "FORM_EVENTS_TRIGGER",
     "CREATE TRIGGER form_events_no_truncate BEFORE TRUNCATE ON public.form_events "
     "FOR EACH STATEMENT EXECUTE FUNCTION coriops_append_only()"),
    (11, "lab_cases", "lab_cases_held_no_close", "LAB_HOLD_TRIGGER",
     "CREATE TRIGGER lab_cases_held_no_close BEFORE UPDATE ON public.lab_cases FOR EACH ROW "
     "WHEN (((new.checked_at IS DISTINCT FROM old.checked_at) OR (new.checked_by IS DISTINCT FROM old.checked_by))) "
     "EXECUTE FUNCTION coriops_held_no_close()"),
    (11, "lab_holds", "lab_holds_lock_case", "LAB_HOLD_TRIGGER",
     "CREATE TRIGGER lab_holds_lock_case BEFORE INSERT ON public.lab_holds "
     "FOR EACH ROW EXECUTE FUNCTION coriops_hold_locks_case()"),
)


def version_fault(db: Connection) -> str | None:
    """이관 버전 행은 정확히 하나여야 한다. 어느 쪽이 맞는지 고르거나 고치지 않는다."""
    count = db.scalar(text("SELECT count(*) FROM public.alembic_version"))
    if count == 1:
        return None
    return "MULTIPLE_MIGRATION_VERSIONS" if count else "MIGRATION_VERSION_MISSING"


def guard_fault(db: Connection) -> str | None:
    """현재 이관 버전에 있어야 하는 보호만 본다. version_fault와 표 목록 확인 뒤에 부른다."""
    number = int(db.scalar(text("SELECT version_num FROM public.alembic_version"))[:4])
    for since, table, name, code, definition in TRIGGERS:
        if number < since:
            continue
        found = db.execute(text("""
            SELECT tgenabled::text, pg_get_triggerdef(oid) FROM pg_trigger
            WHERE tgrelid = to_regclass('public.' || :table) AND tgname = :name AND NOT tgisinternal
        """), {"table": table, "name": name}).one_or_none()
        if found is None:
            return code + "_MISSING"
        # O는 일반 연결, A는 항상 실행이다. D(꺼짐)와 R(복제 전용)은 업무 쓰기를 막지 못한다.
        if found[0] not in ("O", "A"):
            return code + "_DISABLED"
        if found[1].replace("FUNCTION public.", "FUNCTION ") != definition:
            return code + "_CHANGED"
    if number >= 9 and not db.scalar(text("""
            SELECT EXISTS (SELECT FROM pg_constraint c JOIN pg_index i ON i.indexrelid = c.conindid
                WHERE c.conrelid = to_regclass('public.form_events') AND c.contype = 'u'
                  AND pg_get_constraintdef(c.oid) = 'UNIQUE (request_id, phase)' AND i.indisvalid AND i.indisready)
    """)):
        return "FORM_EVENTS_UNIQUE_MISSING"
    return None
