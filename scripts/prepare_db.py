"""전용 클러스터에서만 실행하는 일회성 관리 작업. 앱에는 관리자 암호를 주지 않는다."""

import os
from pathlib import Path

from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, text
from sqlalchemy.engine import Connection

from app.schema_check import HEAD, guard_fault, version_fault


ROOT = Path(__file__).resolve().parents[1]
LEGACY_APPEND = "access_logs, access_log_reviews, permission_history, ledger_exports"
INSERT = "patients, ledger_import_batches, ledger_handoffs, rule_runs"
EDIT = "staff, auth_sessions, exams, rules, tasks, lab_cases"
CHILDREN = "specimens, exam_results, doctor_reviews, followups"
LEGACY_TABLES = f"alembic_version, staff_roles, {LEGACY_APPEND}, {INSERT}, {EDIT}, {CHILDREN}"
LAB_TABLES = f"{LEGACY_TABLES}, lab_orders"
HOLD_TABLES = f"{LAB_TABLES}, lab_holds"
APPEND = f"{LEGACY_APPEND}, lab_holds, form_events, correction_events"
FORM_TABLES = f"{HOLD_TABLES}, form_events"
TABLES = f"{FORM_TABLES}, correction_events"
GUARDS = ("coriops_append_only", "coriops_held_no_close", "coriops_hold_locks_case")
VERSION_TABLES = {"0005_lab_cases": LEGACY_TABLES, "0006_export_actor": LEGACY_TABLES, "0007_lab_safety": LAB_TABLES,
                  "0008_lab_holds": HOLD_TABLES, "0009_form_events": FORM_TABLES, "0010_corrections": TABLES, HEAD: TABLES}


class SchemaStop(ValueError):
    """쓰기 전에 멈춘 원인. 고정 코드만 담으므로 그대로 출력할 수 있다."""


def roles(db: Connection) -> None:
    passwords = {"nexus_app": os.environ["CORIOPS_APP_PASSWORD"],
                 "nexus_backup": os.environ["CORIOPS_BACKUP_PASSWORD"]}
    if len({*passwords.values(), os.environ["PGPASSWORD"]}) != 3 or not all(passwords.values()):
        raise ValueError("DB_PASSWORDS_MUST_DIFFER")
    existing = dict(db.execute(text("""
        SELECT rolname, rolcanlogin FROM pg_roles
        WHERE rolname IN ('nexus_app','nexus_backup','nexus_migrator')
        AND NOT (rolsuper OR rolcreatedb OR rolcreaterole OR rolreplication OR rolbypassrls)
        AND NOT EXISTS (SELECT FROM pg_auth_members WHERE member=pg_roles.oid OR roleid=pg_roles.oid)
    """)).all())
    if existing:
        if (existing != {"nexus_migrator": False, "nexus_app": True, "nexus_backup": True}
                or db.scalar(text("SELECT pg_get_userbyid(nspowner) FROM pg_namespace WHERE nspname='public'"))
                != "nexus_migrator"):
            raise ValueError("UNEXPECTED_EXISTING_ROLES")
        # 재실행 때 기존 계정의 암호를 바꾸지 않는다. 실제 로그인으로 설정 일치를 확인한다.
        for name, password in passwords.items():
            engine = create_engine("postgresql+psycopg://", connect_args={"user": name, "password": password})
            try:
                with engine.connect() as probe:
                    if probe.scalar(text("SELECT session_user")) != name:
                        raise ValueError("INVALID_LOGIN")
            finally:
                engine.dispose()
        return
    db.exec_driver_sql("CREATE ROLE nexus_migrator NOLOGIN")
    for name, password in passwords.items():
        # libpq에서 SCRAM 검증값을 만든다. SQL 문에 평문 암호를 싣지 않는다.
        verifier = db.connection.driver_connection.pgconn.encrypt_password(
            password.encode(), name.encode(), b"scram-sha-256").decode()
        db.exec_driver_sql(f"CREATE ROLE {name} LOGIN PASSWORD '{verifier}'")


def sealed(db: Connection) -> bool:
    """복원본 봉인(restore_seal)의 DB 단위 설정이 남아 있는지 본다. 세션에서 풀었어도 봉인된 DB로 본다."""
    return db.scalar(text("""
        SELECT EXISTS (SELECT FROM pg_db_role_setting s JOIN pg_database d ON d.oid = s.setdatabase
            WHERE d.datname = current_database() AND s.setrole = 0
              AND 'default_transaction_read_only=on' = ANY(s.setconfig))
    """))


def prepare(db: Connection) -> None:
    if sealed(db):
        raise SchemaStop("RESTORE_COPY_SEALED")
    database = db.scalar(text("SELECT current_database()"))
    others = db.scalar(text("""SELECT count(*) FROM pg_database
        WHERE datname NOT IN (current_database(), 'postgres', 'template0', 'template1')"""))
    if others or database not in {"coriops", "rehearsal", "coriops_backup_demo"}:
        raise SchemaStop("DEDICATED_DATABASE_REQUIRED")
    db.exec_driver_sql("SELECT pg_advisory_xact_lock(7340012)")
    db.exec_driver_sql("SET LOCAL search_path = public")
    actual = set(db.execute(text("SELECT tablename FROM pg_tables WHERE schemaname='public'")).scalars())
    if actual:
        if "alembic_version" not in actual:
            raise SchemaStop("UNSUPPORTED_LEDGER_SCHEMA")
        if fault := version_fault(db):
            raise SchemaStop(fault)
        version = db.execute(text("SELECT version_num FROM alembic_version")).scalar_one()
        expected = VERSION_TABLES.get(version)
        if not expected or actual != set(expected.split(", ")):
            raise SchemaStop("UNSUPPORTED_LEDGER_SCHEMA")
        # 소유자 변경과 이관보다 먼저 본다. 빠진 보호를 자동으로 다시 만들지 않는다.
        if fault := guard_fault(db):
            raise SchemaStop(fault)
    _configure_owners(db, database, actual)
    config = Config(str(ROOT / "alembic.ini"))
    config.set_main_option("script_location", str(ROOT / "migrations"))
    config.attributes["connection"] = db
    command.upgrade(config, "head")
    _grant_permissions(db)


def _configure_owners(db: Connection, database: str, actual: set[str]) -> None:
    """호출자가 전용 DB와 허용된 표 목록을 확인한 뒤 같은 권한표를 적용한다."""
    roles(db)
    db.exec_driver_sql(f"REVOKE ALL ON DATABASE {database} FROM PUBLIC, nexus_app, nexus_backup")
    db.exec_driver_sql(f"GRANT CONNECT ON DATABASE {database} TO nexus_app, nexus_backup")
    # 전용 클러스터의 기본 DB로 우회해 임시 객체를 만들지 못하게 한다.
    for other in ("postgres", "template1"):
        db.exec_driver_sql(f"REVOKE CONNECT ON DATABASE {other} FROM PUBLIC")
    db.exec_driver_sql("ALTER SCHEMA public OWNER TO nexus_migrator")
    db.exec_driver_sql("REVOKE ALL ON SCHEMA public FROM PUBLIC, nexus_app, nexus_backup")
    db.exec_driver_sql("GRANT USAGE ON SCHEMA public TO nexus_app, nexus_backup")
    # 허용 버전의 기존 객체만 명시적으로 이관한다. 클러스터 전체 REASSIGN OWNED는 하지 않는다.
    for table in sorted(actual):
        db.exec_driver_sql(f"ALTER TABLE public.{table} OWNER TO nexus_migrator")
    present = set(db.execute(text("SELECT proname FROM pg_proc WHERE pronamespace='public'::regnamespace")).scalars())
    for name in GUARDS:
        if name in present:
            db.exec_driver_sql(f"ALTER FUNCTION public.{name}() OWNER TO nexus_migrator")
    db.exec_driver_sql("SET LOCAL ROLE nexus_migrator")
    for kind in ("TABLES", "SEQUENCES", "FUNCTIONS"):
        db.exec_driver_sql(f"ALTER DEFAULT PRIVILEGES REVOKE ALL ON {kind} FROM PUBLIC, nexus_app, nexus_backup")


def app_grants(version: str) -> dict[str, set[str]]:
    """그 버전에 있는 표에만 적용하는 앱 권한표. 이관 도구가 닫기 전의 실제 권한과도 대조한다."""
    def names(*lists: str) -> set[str]:
        return set(", ".join(lists).split(", ")) & set(VERSION_TABLES[version].split(", "))

    return {"SELECT": names(TABLES), "INSERT": names(APPEND, INSERT, "staff_roles", EDIT, CHILDREN),
            "UPDATE": names(EDIT, CHILDREN), "DELETE": names("staff_roles", CHILDREN)}


def _grant_permissions(db: Connection, version: str = HEAD) -> None:
    for kind in ("TABLES", "SEQUENCES", "FUNCTIONS"):
        db.exec_driver_sql(f"REVOKE ALL ON ALL {kind} IN SCHEMA public FROM PUBLIC, nexus_app, nexus_backup")
    db.exec_driver_sql(f"GRANT SELECT ON {VERSION_TABLES[version]} TO nexus_backup")
    db.exec_driver_sql("GRANT SELECT ON ALL SEQUENCES IN SCHEMA public TO nexus_backup")
    for privilege, tables in app_grants(version).items():
        db.exec_driver_sql(f"GRANT {privilege} ON {', '.join(sorted(tables))} TO nexus_app")


def main() -> None:
    engine = create_engine("postgresql+psycopg://", hide_parameters=True)
    try:
        with engine.begin() as db:
            prepare(db)
    except SchemaStop as stop:
        raise SystemExit(f"DB_PREPARATION_FAILED ({stop})") from None
    except Exception as error:
        # 예외 원문에는 SQL·접속 정보가 있을 수 있다.
        raise SystemExit(f"DB_PREPARATION_FAILED ({type(error).__name__})") from None
    finally:
        engine.dispose()
    print("DB_PREPARED")


if __name__ == "__main__":
    main()
