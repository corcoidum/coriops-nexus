"""백업 시험 전용 tmpfs DB에서 기존 0005 이관과 실제 로그인 권한을 검증한다."""

import os
import sys

from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, text
from sqlalchemy.exc import DBAPIError

from app.kernel.access_log import AccessLogger
from app.kernel.database import transaction
from app.schema_check import HEAD, guard_fault, version_fault
from scripts import backup_seed, prepare_db
from scripts.backup_check import PROTECTED_TABLES


def denied(engine, statement: str) -> None:
    with engine.connect() as db:
        try:
            db.exec_driver_sql(statement)
        except DBAPIError as error:
            if error.orig.sqlstate == "42501":
                return
            raise
    raise RuntimeError("ROLE_UNEXPECTEDLY_ALLOWED: " + statement)


def schema_state(db):
    return db.exec_driver_sql("""
        SELECT version_num, tablename, tableowner, (SELECT count(*) FROM access_logs),
               (SELECT count(*) FROM pg_roles WHERE rolname IN ('nexus_app','nexus_backup','nexus_migrator'))
        FROM alembic_version CROSS JOIN pg_tables WHERE schemaname='public' ORDER BY tablename
    """).all()


def main() -> None:
    if (os.environ.get("CORIOPS_BACKUP_REHEARSAL"), os.environ.get("PGHOST"),
            os.environ.get("PGDATABASE")) != ("1", "source", "coriops_backup_demo"):
        raise SystemExit("SYNTHETIC_DB_REQUIRED")
    admin = create_engine("postgresql+psycopg://")
    with admin.connect() as db:
        if db.scalar(text("SELECT to_regclass('public.alembic_version')")) is not None:
            raise SystemExit("EMPTY_DB_REQUIRED")
    command.upgrade(Config("alembic.ini"), "0005_lab_cases")
    backup_seed.seed_legacy()
    with admin.begin() as db:
        db.exec_driver_sql("""INSERT INTO ledger_exports (id, exported_at, file_name, row_count, created_at, updated_at)
            VALUES (gen_random_uuid(), now(), 'synthetic.xlsx', 1, now(), now())""")
    before = AccessLogger(admin).verify()
    if before["count"] != 1:
        raise RuntimeError("UNEXPECTED_SEED_LOG_COUNT")
    # 전용 tmpfs에서만 각 버전의 직접 이관을 시험하고 0009에서 실제로 커밋한다.
    for revision in ("0005_lab_cases", "0006_export_actor", "0007_lab_safety"):
        command.upgrade(Config("alembic.ini"), revision)
        with admin.connect() as db:
            prepare_db.prepare(db)
            if db.scalar(text("SELECT version_num FROM alembic_version")) != HEAD:
                raise RuntimeError("LEGACY_UPGRADE_FAILED")
            db.rollback()
    command.upgrade(Config("alembic.ini"), "0008_lab_holds")
    for ddl in ("ALTER TABLE lab_holds RENAME TO form_events", "CREATE TABLE form_events (id uuid)"):
        with admin.connect() as db:
            db.exec_driver_sql(ddl)
            before_reject = schema_state(db)
            try:
                prepare_db.prepare(db)
            except ValueError as error:
                if str(error) != "UNSUPPORTED_LEDGER_SCHEMA" or schema_state(db) != before_reject:
                    raise
            else:
                raise RuntimeError("WRONG_SCHEMA_ACCEPTED")
            db.rollback()
    with admin.connect() as db:
        prepare_db.prepare(db)
        db.rollback()
    command.upgrade(Config("alembic.ini"), "0009_form_events")
    command.upgrade(Config("alembic.ini"), "0010_corrections")
    with admin.connect() as db:
        if db.execute(text("SELECT version_num FROM alembic_version")).scalars().all() != ["0010_corrections"]:
            raise RuntimeError("SINGLE_0010_REQUIRED")
    check_refusals(admin)
    prepare_db.main()
    prepare_db.main()
    with admin.begin() as db:
        if db.scalar(text("SELECT count(*) FROM ledger_exports WHERE actor_id IS NULL")) != 1:
            raise RuntimeError("LEGACY_EXPORT_CHANGED")
        db.exec_driver_sql("SET LOCAL ROLE nexus_migrator")
        # 보충 및 위급 검토 시험의 합성 원의뢰를 앱 접수 전에 별도로 준비한다.
        db.exec_driver_sql("""
            INSERT INTO lab_orders (id, chart_no, patient_name, received_date, exam_kinds, report_ref, created_at, updated_at)
            VALUES ('00000000-0000-0000-0000-000000003002', 'T-3002', '합성보충', '2026-11-05',
                    '["일반검진6종"]', 'TEST-RECOVERY-02', now(), now()),
                   ('00000000-0000-0000-0000-000000003101', 'T-3101', '합성혈액1', '2026-11-05',
                    '["일반검진6종"]', 'TEST-LAB-01', now(), now()),
                   ('00000000-0000-0000-0000-000000003102', 'T-3102', '합성혈액2', '2026-11-05',
                    '["일반검진6종"]', 'TEST-LAB-02', now(), now()),
                   ('00000000-0000-0000-0000-000000003103', 'T-3103', '합성혈액3', '2026-11-05',
                    '["일반검진6종"]', 'TEST-LAB-03', now(), now()),
                   ('00000000-0000-0000-0000-000000003104', 'T-3104', '합성혈액4', '2026-11-05',
                    '["일반검진6종"]', 'TEST-LAB-04', now(), now()),
                   ('00000000-0000-0000-0000-000000003105', 'T-3105', '합성혈액5', '2026-11-05',
                    '["일반검진6종"]', 'TEST-LAB-05', now(), now()),
                   ('00000000-0000-0000-0000-000000003106', 'T-3106', '합성혈액6', '2026-11-05',
                    '["일반검진6종"]', 'TEST-LAB-06', now(), now()),
                   ('00000000-0000-0000-0000-000000003107', 'T-3107', '합성혈액7', '2026-11-05',
                    '["일반검진6종"]', 'TEST-LAB-07', now(), now()),
                   ('00000000-0000-0000-0000-000000003108', 'T-3108', '합성혈액8', '2026-11-05',
                    '["일반검진6종"]', 'TEST-LAB-08', now(), now()),
                   ('00000000-0000-0000-0000-000000003109', 'T-3109', '합성혈액9', '2026-11-05',
                    '["일반검진6종"]', 'TEST-LAB-09', now(), now())
        """)
        # 업무 표는 UUID를 쓴다. 소유 시퀀스도 실제 덤프·복원하도록 시험 표에만 둔다.
        db.exec_driver_sql("CREATE TABLE future_table (id int GENERATED ALWAYS AS IDENTITY)")
        db.exec_driver_sql("CREATE FUNCTION future_function() RETURNS int LANGUAGE sql AS 'SELECT 1'")
    app = check_roles(before)
    check_rollback(admin, app)
    print("ROLE_CHECKS_OK")


def check_refusals(admin):
    """원인마다 다른 코드로 멈추고 버전·소유자·역할·감사가 그대로인지 본다. 변형은 모두 되돌린다."""
    for ddl, code in (
        ("ALTER TABLE form_events DISABLE TRIGGER form_events_no_update", "FORM_EVENTS_TRIGGER_DISABLED"),
        ("DROP TRIGGER form_events_no_truncate ON form_events", "FORM_EVENTS_TRIGGER_MISSING"),
        ("ALTER TABLE form_events DROP CONSTRAINT uq_form_phase", "FORM_EVENTS_UNIQUE_MISSING"),
        ("INSERT INTO alembic_version VALUES ('0009_form_events')", "MULTIPLE_MIGRATION_VERSIONS"),
    ):
        with admin.connect() as db:
            db.exec_driver_sql(ddl)
            before = schema_state(db)
            try:
                prepare_db.prepare(db)
            except prepare_db.SchemaStop as stop:
                if str(stop) != code or schema_state(db) != before:
                    raise
            else:
                raise RuntimeError("DAMAGED_SCHEMA_ACCEPTED")
            db.rollback()


def check_roles(before):
    app = create_engine("postgresql+psycopg://", connect_args={
        "user": "nexus_app", "password": os.environ["CORIOPS_APP_PASSWORD"]})
    backup = create_engine("postgresql+psycopg://", connect_args={
        "user": "nexus_backup", "password": os.environ["CORIOPS_BACKUP_PASSWORD"]})
    for engine in (app, backup):
        with engine.connect() as db:
            if engine is backup:
                for table in prepare_db.TABLES.split(", "):
                    if db.scalar(text("""SELECT NOT has_table_privilege(:table, 'SELECT')
                        OR has_table_privilege(:table, 'INSERT,UPDATE,DELETE,TRUNCATE,TRIGGER,REFERENCES')"""),
                                 {"table": table}):
                        raise RuntimeError("WRONG_BACKUP_ACL")
            for table in prepare_db.APPEND.split(", "):
                # 트리거 오류와 구별해 실제 ACL 자체도 확인한다.
                privileges = db.execute(text("""
                    SELECT has_table_privilege(:table, 'SELECT'), has_table_privilege(:table, 'INSERT'),
                           has_table_privilege(:table, 'UPDATE,DELETE,TRUNCATE,TRIGGER,REFERENCES')
                """), {"table": table}).one()
                if tuple(privileges) != (True, engine is app, False):
                    raise RuntimeError("WRONG_AUDIT_ACL")
        if AccessLogger(engine).verify() != before or not before["ok"] or not before["count"]:
            raise RuntimeError("AUDIT_NOT_PRESERVED")
        for statement in ("SET ROLE nexus_migrator", "SET ROLE backup_demo", "CREATE SCHEMA forbidden",
                          "CREATE TABLE forbidden (id int)", "CREATE TEMP TABLE forbidden (id int)",
                          "SELECT * FROM future_table", "SELECT future_function()",
                          "ALTER TABLE access_logs DISABLE TRIGGER ALL", "UPDATE alembic_version SET version_num=''"):
            denied(engine, statement)
        for table in prepare_db.APPEND.split(", "):
            for statement in (f"UPDATE {table} SET id=id WHERE false", f"DELETE FROM {table} WHERE false",
                              f"TRUNCATE {table}"):
                denied(engine, statement)
        for statement in ("UPDATE lab_orders SET id=id", "DELETE FROM lab_orders", "INSERT INTO lab_orders DEFAULT VALUES"):
            denied(engine, statement)
    denied(backup, "UPDATE lab_cases SET id=id")
    denied(backup, "INSERT INTO access_logs DEFAULT VALUES")
    denied(app, "SET ROLE nexus_backup")
    return app


def check_rollback(admin, app):
    with admin.begin() as db:
        db.exec_driver_sql("REVOKE INSERT ON access_logs FROM nexus_app")
    updated = False
    try:
        with transaction(app) as db:
            updated = db.exec_driver_sql("UPDATE lab_cases SET version=version+1 RETURNING version").scalar_one() == 3
            AccessLogger(app).record(actor_id=None, actor_label="합성", client_ip="local",
                                     action="UPDATE", target_type="rollback")
    except DBAPIError as error:
        if not updated or error.orig.sqlstate != "42501":
            raise
    else:
        raise RuntimeError("MISSING_AUDIT_FAILURE")
    with admin.begin() as db:
        db.exec_driver_sql("GRANT INSERT ON access_logs TO nexus_app")
        # 기본 권한 거부를 확인한 후에만 이 합성 표도 덤프 대상에 포함한다.
        db.exec_driver_sql("GRANT SELECT ON future_table TO nexus_backup")
        db.exec_driver_sql("GRANT SELECT ON SEQUENCE future_table_id_seq TO nexus_backup")
        if db.scalar(text("SELECT version FROM lab_cases")) != 2:
            raise RuntimeError("BUSINESS_ROLLBACK_FAILED")
    AccessLogger(app).record(actor_id=None, actor_label="합성", client_ip="local",
                             action="VIEW", target_type="role_check")


def restore_admin():
    if (os.environ.get("CORIOPS_BACKUP_REHEARSAL"), os.environ.get("PGHOST"),
            os.environ.get("PGDATABASE")) != ("1", "restore", "coriops_restore_test"):
        raise SystemExit("SYNTHETIC_RESTORE_DB_REQUIRED")
    return create_engine("postgresql+psycopg://", hide_parameters=True)


def probe_triggers() -> None:
    """복원본 전용. 소유 역할로 실제 행을 겨냥하고 성공·실패 모두 명시적으로 롤백한다."""
    admin = restore_admin()
    for table in PROTECTED_TABLES:
        with admin.connect() as db:
            try:
                db.exec_driver_sql("SET LOCAL ROLE nexus_migrator")
                authorized = db.scalar(text("""
                    SELECT current_database()='coriops_restore_test' AND current_user='nexus_migrator'
                       AND pg_get_userbyid(relowner)=current_user AND has_table_privilege(oid, 'UPDATE')
                    FROM pg_class WHERE relnamespace='public'::regnamespace AND relname=:table
                """), {"table": table})
                if not authorized:
                    raise RuntimeError("TRIGGER_OWNER_REQUIRED")
                try:
                    db.exec_driver_sql(f"UPDATE public.{table} SET id=id "
                                       f"WHERE id=(SELECT id FROM public.{table} ORDER BY id LIMIT 1)")
                except DBAPIError as error:
                    # 일반 ACL 거부도 같은 SQLSTATE다. 함수가 발생시킨 표별 문구까지 확인한다.
                    if (error.orig.sqlstate != "42501"
                            or error.orig.diag.message_primary != f"APPEND_ONLY_TABLE: {table}"):
                        raise
                else:
                    raise RuntimeError("APPEND_ONLY_TRIGGER_NOT_FIRED")
            finally:
                db.rollback()
    probe_hold_guard(admin)
    print("OWNER_TRIGGER_ROLLBACK_OK")


def probe_hold_guard(admin) -> None:
    """복원본의 보류 회차에 비소유 앱 계정으로 종결을 쓴다. 모든 시도는 거부되거나 롤백된다."""
    app = create_engine("postgresql+psycopg://", hide_parameters=True, connect_args={
        "user": "nexus_app", "password": os.environ["CORIOPS_APP_PASSWORD"]})
    close = "UPDATE lab_cases SET checked_at=now(), checked_by='probe' WHERE id=%s"
    with admin.connect() as db:
        held = db.exec_driver_sql("SELECT case_id FROM lab_holds").scalars().all()
        free, = db.exec_driver_sql("""SELECT l.id FROM lab_cases l JOIN patients p ON p.id=l.patient_id
            WHERE p.chart_no='T-3102' AND l.checked_at IS NULL""").scalars()
    if len(held) != 5:
        raise RuntimeError("HELD_CASES_REQUIRED")
    for key in held:
        with app.connect() as db:
            try:
                db.exec_driver_sql(close, (key,))
            except DBAPIError as error:
                if error.orig.sqlstate != "23514" or error.orig.diag.message_primary != "LAB_CASE_HELD":
                    raise
            else:
                raise RuntimeError("HELD_CASE_CLOSED")
    with app.connect() as db:
        # 보류가 없는 회차의 정상 종결은 막지 않는다.
        if db.exec_driver_sql(close, (free,)).rowcount != 1:
            raise RuntimeError("OPEN_CASE_NOT_CLOSED")
        db.rollback()
    app.dispose()


def restore_roles() -> None:
    # pg_dump --no-privileges에는 로그인과 ACL이 없다. 합성 복원본에만 재설정한다.
    admin = restore_admin()
    with admin.begin() as db:
        db.exec_driver_sql("SET LOCAL search_path = public")
        tables = set(db.exec_driver_sql("SELECT tablename FROM pg_tables WHERE schemaname='public'").scalars())
        if (db.exec_driver_sql("SELECT current_database()").scalar_one() != "coriops_restore_test"
                or db.exec_driver_sql("SELECT count(*) FROM pg_database WHERE datname NOT IN "
                                      "(current_database(),'postgres','template0','template1')").scalar_one()
                or tables != set(prepare_db.TABLES.split(", ")) | {"future_table"}
                or version_fault(db) or guard_fault(db)
                or db.exec_driver_sql("SELECT version_num FROM alembic_version").scalar_one() != HEAD):
            raise SystemExit("UNEXPECTED_RESTORE_SCHEMA")
        # 스키마 이관을 실행하지 않고 소유자와 권한만 적용한다.
        prepare_db._configure_owners(db, "coriops_restore_test", tables)
        db.exec_driver_sql("RESET ROLE")
        db.exec_driver_sql("ALTER FUNCTION public.future_function() OWNER TO nexus_migrator")
        db.exec_driver_sql("SET LOCAL ROLE nexus_migrator")
        prepare_db._grant_permissions(db)
    check_roles(AccessLogger(admin).verify())
    # 원본과 같이 기본 거부 확인 후 합성 표를 다음 덤프에서도 읽을 수 있게 한다.
    with admin.begin() as db:
        db.exec_driver_sql("GRANT SELECT ON future_table TO nexus_backup")
    print("RESTORE_ROLES_OK")


if __name__ == "__main__":
    if sys.argv[1:] == ["restore"]:
        restore_roles()
    elif sys.argv[1:] == ["probe-triggers"]:
        probe_triggers()
    else:
        main()
