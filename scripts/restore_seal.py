"""합성 복원 리허설 전용. 보존용 사본 E를 닫고(seal·status), 검증 작업본 W의 새 접수를 막는다(gate).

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


def check_copy(db: Connection) -> str:
    """아직 열지 않은 복원본인지 쓰기 전에 본다. 이관하거나 고치지 않고 버전만 돌려준다."""
    if sealed(db):
        raise RestoreStop("RESTORE_COPY_SEALED")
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


# 앱 버전과 무관하게 막는다. 문구에 값이 없고 DETAIL도 만들지 않는다.
GATE = """
CREATE SCHEMA restore_gate;
REVOKE ALL ON SCHEMA restore_gate FROM PUBLIC;
CREATE TABLE restore_gate.lost (id uuid PRIMARY KEY, chart_no text NOT NULL, received_date date NOT NULL,
    report_ref text NOT NULL, exam_kinds jsonb NOT NULL);
CREATE TABLE restore_gate.unresolved (id uuid PRIMARY KEY);
CREATE FUNCTION restore_gate.check_case() RETURNS trigger LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog AS $$
BEGIN
    IF TG_OP = 'INSERT' THEN
        IF NOT EXISTS (SELECT FROM restore_gate.lost r JOIN public.patients p ON p.chart_no = r.chart_no
                WHERE r.id = NEW.id AND p.id = NEW.patient_id AND r.received_date = NEW.received_date
                  AND r.report_ref = NEW.report_ref AND r.exam_kinds @> NEW.exam_kinds AND NEW.exam_kinds @> r.exam_kinds) THEN
            RAISE EXCEPTION 'RESTORE_INTAKE_BLOCKED' USING ERRCODE = 'check_violation';
        END IF;
    ELSIF (NEW.id, NEW.patient_id, NEW.received_date, NEW.exam_kinds)
            IS DISTINCT FROM (OLD.id, OLD.patient_id, OLD.received_date, OLD.exam_kinds) THEN
        RAISE EXCEPTION 'RESTORE_TARGET_FIXED' USING ERRCODE = 'check_violation';
    ELSIF (NEW.checked_at, NEW.checked_by) IS DISTINCT FROM (OLD.checked_at, OLD.checked_by)
            AND EXISTS (SELECT FROM restore_gate.unresolved WHERE id = NEW.id) THEN
        RAISE EXCEPTION 'RESTORE_CLOSE_BLOCKED' USING ERRCODE = 'check_violation';
    END IF;
    RETURN NEW;
END $$;
CREATE FUNCTION restore_gate.no_intake() RETURNS trigger LANGUAGE plpgsql SET search_path = pg_catalog AS $$
BEGIN
    RAISE EXCEPTION 'RESTORE_INTAKE_BLOCKED' USING ERRCODE = 'check_violation';
END $$;
CREATE TRIGGER restore_gate BEFORE INSERT OR UPDATE ON public.lab_cases
    FOR EACH ROW EXECUTE FUNCTION restore_gate.check_case();
CREATE TRIGGER restore_gate BEFORE INSERT ON public.exams FOR EACH ROW EXECUTE FUNCTION restore_gate.no_intake();
"""


def gate(admin: Engine, evidence: dict) -> str:
    """앱을 열기 전의 W에만 둔다. 근거를 확인한 유실 회차 외의 새 접수와 미해결 회차의 종결을 거부한다."""
    with admin.begin() as db:
        require_target(db, "w")
        version = check_copy(db)
        db.exec_driver_sql(GATE)
        for row in evidence["lost"]:
            db.execute(text("INSERT INTO restore_gate.lost VALUES (:id, :chart_no, :received_date, :report_ref, "
                            "CAST(:exam_kinds AS jsonb))"), {**row, "exam_kinds": json.dumps(row["exam_kinds"])})
        for key in evidence["unresolved"]:
            db.execute(text("INSERT INTO restore_gate.unresolved VALUES (:id)"), {"id": key})
        if db.scalar(text("SELECT count(*) FROM public.lab_cases JOIN restore_gate.lost USING (id)")):
            raise RestoreStop("RECEIPT_NOT_LOST")
    return version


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
        elif command == "gate":
            version = gate(engine, json.load(sys.stdin))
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
    print(json.dumps({"status": "GATED" if command == "gate" else "SEALED", "version": version}))


if __name__ == "__main__":
    main(*sys.argv[1:2] or [""])
