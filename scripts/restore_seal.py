"""합성 복원 리허설 전용. 보존용 사본 E를 닫고 확인한다(seal·status). 작업본 W는 restore_gate가 맡는다.

기본 읽기 전용 설정은 세션에서 풀 수 있으므로 그것만 믿지 않는다. 접속 규칙이 읽기 계정 외의 접속을 모두 거부하고,
앱 역할을 만들지 않으며, 읽기 계정에는 쓰기 권한이 없다. 여는 명령은 없다. 닫지 못한 사본은 버리고 다시 복원한다.
"""

import json
import os
import re
import sys
import time

from sqlalchemy import create_engine, text
from sqlalchemy.engine import Connection, Engine
from sqlalchemy.exc import OperationalError
from sqlalchemy.pool import NullPool

from app.schema_check import guard_fault, version_fault
from scripts.prepare_db import VERSION_TABLES, sealed


DATABASE = "coriops_restore_test"
READER = "nexus_backup"
SYNTHETIC = "chart_no !~ '^T-' OR {name} !~ '^(테스트|합성)'"


class RestoreStop(ValueError):
    """멈춘 원인. 고정 코드만 담으므로 그대로 출력할 수 있다."""


def require_target(db: Connection, role: str) -> None:
    """DB 이름은 바꿀 수 있다. 리허설이 클러스터를 만들 때 새긴 이름과 이번 실행의 표식이 같아야 한다."""
    project = os.getenv("SYNTHETIC_RESTORE_PROJECT", "")
    cluster = db.scalar(text("SELECT current_setting('cluster_name')"))
    if (not re.fullmatch("nx-restore-[a-f0-9]{12}", project)
            or not re.fullmatch(f"{project}-{role}(-[a-z]+)?", cluster)):
        raise RestoreStop("SYNTHETIC_RESTORE_REQUIRED")
    if db.scalar(text("""SELECT current_database() <> :name OR current_setting('server_version_num')::int / 10000 <> 16
            OR EXISTS (SELECT FROM pg_database WHERE datname NOT IN (:name, 'postgres', 'template0', 'template1'))"""),
                 {"name": DATABASE}):
        raise RestoreStop("DEDICATED_RESTORE_REQUIRED")


def check_copy(db: Connection, *, closed=False) -> str:
    """아직 열지 않은 복원본인지 쓰기 전에 본다. 이관하거나 고치지 않고 버전만 돌려준다. 작업본은 닫힌 채로 와야 한다."""
    if sealed(db) is not closed:
        raise RestoreStop("WORK_COPY_NOT_CLOSED" if closed else "RESTORE_COPY_SEALED")
    if db.scalar(text("SELECT EXISTS (SELECT FROM pg_roles WHERE rolname LIKE 'nexus%' "
                      "OR rolcanlogin AND rolname <> session_user)")):
        raise RestoreStop("RESTORE_ROLES_PRESENT")
    tables = set(db.scalars(text("SELECT tablename FROM pg_tables WHERE schemaname='public'")))
    if "alembic_version" not in tables:
        raise RestoreStop("UNSUPPORTED_LEDGER_SCHEMA")
    if fault := version_fault(db):
        raise RestoreStop(fault)
    version = db.scalar(text("SELECT version_num FROM public.alembic_version"))
    if tables != set(VERSION_TABLES.get(version, "").split(", ")):
        raise RestoreStop("UNSUPPORTED_LEDGER_SCHEMA")
    if fault := guard_fault(db):
        raise RestoreStop(fault)
    for table, name in (("patients", "name"), ("lab_orders", "patient_name")):
        if table in tables and db.scalar(text(f"SELECT EXISTS (SELECT FROM public.{table} WHERE "
                                              + SYNTHETIC.format(name=name) + ")")):
            raise RestoreStop("SYNTHETIC_DATA_REQUIRED")
    return version


def access_rules(owner: str) -> list[str]:
    """TCP는 이 DB의 읽기 계정만, 관리자는 컨테이너 안의 로컬 소켓만 받는다. 나머지는 계정·암호와 무관하게 거부한다."""
    return [f"local all {owner} scram-sha-256", f"host {DATABASE} {READER} samenet scram-sha-256",
            "local all all reject", "host all all all reject"]


def _refused(engine: Engine) -> bool:
    try:
        with engine.connect():
            return False
    except OperationalError as error:
        return "pg_hba.conf rejects" in str(error)


def seal(admin: Engine, password: str) -> str:
    with admin.connect() as db:
        db.exec_driver_sql("SET TRANSACTION READ ONLY")
        require_target(db, "e")
        version = check_copy(db)
        owner = db.scalar(text("SELECT session_user"))
        path = db.scalar(text("SELECT current_setting('hba_file')"))
        db.rollback()
        if not re.fullmatch("[a-z_]+", owner) or not re.fullmatch("[A-Za-z0-9_./-]+", path):
            raise RestoreStop("SEAL_FAILED")
        # 접속부터 닫는다. 뒤에서 실패해도 열린 사본이 남지 않는다. 이 연결은 규칙을 바꾼 뒤에도 유지된다.
        rules = ", ".join(f"('{line}')" for line in access_rules(owner))
        db.exec_driver_sql(f"COPY (VALUES {rules}) TO '{path}'")
        if db.scalar(text("SELECT count(*) FROM pg_hba_file_rules WHERE error IS NOT NULL")):
            raise RestoreStop("SEAL_FAILED")
        db.exec_driver_sql("SELECT pg_reload_conf()")
        db.commit()
        for _ in range(50):
            if _refused(admin):
                break
            time.sleep(0.1)
        else:
            raise RestoreStop("SEAL_FAILED")
        db.exec_driver_sql("SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
                           "WHERE backend_type='client backend' AND pid <> pg_backend_pid()")
        db.commit()
        # libpq에서 SCRAM 검증값을 만든다. SQL 문에 평문 암호를 싣지 않는다.
        verifier = db.connection.driver_connection.pgconn.encrypt_password(
            password.encode(), READER.encode(), b"scram-sha-256").decode()
        for statement in (
                f"CREATE ROLE {READER} LOGIN PASSWORD '{verifier}'",
                f"REVOKE ALL ON DATABASE {DATABASE} FROM PUBLIC", f"GRANT CONNECT ON DATABASE {DATABASE} TO {READER}",
                "REVOKE CONNECT ON DATABASE postgres, template1 FROM PUBLIC",
                "REVOKE ALL ON SCHEMA public FROM PUBLIC", f"GRANT USAGE ON SCHEMA public TO {READER}",
                "REVOKE ALL ON ALL TABLES IN SCHEMA public FROM PUBLIC",
                "REVOKE ALL ON ALL FUNCTIONS IN SCHEMA public FROM PUBLIC",
                f"GRANT SELECT ON ALL TABLES IN SCHEMA public TO {READER}",
                # 접속 규칙도 관리자 없이 읽기 계정으로 확인한다. 암호는 이 목록에 없다.
                f"GRANT SELECT ON pg_hba_file_rules TO {READER}",
                f"GRANT EXECUTE ON FUNCTION pg_hba_file_rules() TO {READER}",
                f"ALTER DATABASE {DATABASE} SET default_transaction_read_only = on"):
            db.exec_driver_sql(statement)
        db.commit()
    return version


def seal_faults(db: Connection) -> list[str]:
    """읽기 계정의 새 연결로 겹마다 따로 확인한다. 한 겹이 남았다고 다른 겹의 누락을 덮지 않는다."""
    owner = db.scalar(text("SELECT pg_get_userbyid(datdba) FROM pg_database WHERE datname=current_database()"))
    rules = db.execute(text("""
        SELECT concat_ws(' ', type, array_to_string(database, ','), array_to_string(user_name, ','), address, auth_method)
        FROM pg_hba_file_rules ORDER BY rule_number""")).scalars().all()
    checks = {
        "CONNECTION_RULES_OPEN": rules != access_rules(owner),
        "READ_ONLY_DEFAULT_MISSING": not sealed(db) or db.scalar(text("SHOW default_transaction_read_only")) != "on",
        # 역할별 설정은 DB 설정보다 우선한다.
        "ROLE_SETTING_OVERRIDE": db.scalar(text("SELECT EXISTS (SELECT FROM pg_db_role_setting WHERE setrole <> 0)")),
        "APP_ROLE_PRESENT": db.scalar(text("""SELECT EXISTS (SELECT FROM pg_roles
            WHERE rolname LIKE 'nexus%' AND rolname <> :reader)"""), {"reader": READER}),
        "UNEXPECTED_LOGIN_ROLE": db.scalar(text("""SELECT EXISTS (SELECT FROM pg_roles
            WHERE rolcanlogin AND rolname NOT IN (:reader, :owner))"""), {"reader": READER, "owner": owner}),
        "READER_CAN_WRITE": db.scalar(text("""
            SELECT session_user <> :reader OR current_user <> :reader
                OR (SELECT rolsuper OR rolcreatedb OR rolcreaterole OR rolreplication OR rolbypassrls
                    FROM pg_roles WHERE rolname = :reader)
                OR EXISTS (SELECT FROM pg_auth_members WHERE :reader IN (member::regrole::text, roleid::regrole::text))
                OR has_database_privilege(current_database(), 'CREATE,TEMP')
                OR EXISTS (SELECT FROM pg_namespace WHERE has_schema_privilege(oid, 'CREATE'))
                OR EXISTS (SELECT FROM pg_class WHERE relnamespace = 'public'::regnamespace AND relkind = 'r'
                    AND (pg_get_userbyid(relowner) = :reader
                         OR has_table_privilege(oid, 'INSERT,UPDATE,DELETE,TRUNCATE,REFERENCES,TRIGGER')
                         OR has_any_column_privilege(oid, 'INSERT,UPDATE,REFERENCES')))
                OR EXISTS (SELECT FROM pg_proc WHERE pronamespace = 'public'::regnamespace
                    AND has_function_privilege(oid, 'EXECUTE'))"""), {"reader": READER}),
    }
    return [code for code, failed in checks.items() if failed]


def require_sealed(db: Connection) -> str:
    require_target(db, "e")
    if faults := seal_faults(db):
        raise RestoreStop("RESTORE_COPY_NOT_SEALED: " + ",".join(faults))
    return db.scalar(text("SELECT version_num FROM public.alembic_version"))


def main(command: str) -> None:
    engine = create_engine("postgresql+psycopg://", hide_parameters=True, poolclass=NullPool)
    try:
        if command == "seal":
            password = os.environ["CORIOPS_BACKUP_PASSWORD"]
            version = seal(engine, password)
            reader = create_engine("postgresql+psycopg://", hide_parameters=True, poolclass=NullPool,
                                   connect_args={"user": READER, "password": password})
            with reader.connect() as db:
                require_sealed(db)
        elif command == "status":
            with engine.connect() as db:
                version = require_sealed(db)
        else:
            raise RestoreStop("UNKNOWN_COMMAND")
    except RestoreStop as stop:
        raise SystemExit(f"RESTORE_STOPPED ({stop})") from None
    except Exception as error:
        # 예외 원문에는 SQL·접속 정보가 있을 수 있다.
        raise SystemExit(f"RESTORE_STOPPED ({type(error).__name__})") from None
    print(json.dumps({"status": "SEALED", "version": version}))


if __name__ == "__main__":
    main(*sys.argv[1:2] or [""])
