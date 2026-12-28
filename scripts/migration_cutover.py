"""합성 이관 리허설 전용. 앱 접속 0건을 확인해 닫고(close), 닫힌 채 이관하고(migrate), 지정한 버전만 새 암호로 연다(open).

접속 0건은 앱이 꺼졌다는 뜻이 아니다. 떠 있지만 아직 접속하지 않은 앱도 있으므로 조회만 믿지 않고, 앱 계정의 로그인과
표 권한을 닫은 뒤에만 이관한다. COMMIT 전송 전 거부는 이전 상태를 유지한다. 결과 불명이면 재실행하지 않는다.
"""

import argparse
import base64
import hashlib
import hmac
import json
import os
import re
import sys
import time

from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, text
from sqlalchemy.engine import Connection, Engine
from sqlalchemy.exc import DBAPIError, OperationalError
from sqlalchemy.pool import NullPool

from app.kernel.access_log import AccessLogger
from app.kernel.database import transaction
from app.schema_check import HEAD, guard_fault, version_fault
from scripts.prepare_db import (
    ROOT, VERSION_TABLES, _configure_owners, _grant_permissions, app_grants, sealed,
)


DATABASE = "rehearsal"
EMPTY = "EMPTY"  # 표와 앱 계정이 아직 없는 새 DB
SAME = "0010_corrections"  # DB 버전은 같고 앱만 다른 세대가 있다(#31~#35)
STEPS = {("0008_lab_holds", "0009_form_events"), ("0009_form_events", SAME), (SAME, SAME), (SAME, HEAD), (EMPTY, HEAD),
         (HEAD, HEAD)}  # 마지막은 새 앱 기동에 실패했을 때 다시 닫는 경로다.
PREPARE_LOCK = 7340012  # prepare_db와 같은 번호. 앱의 규칙 실행(kernel/tasks.py)도 이 번호를 쓴다.
LOCK_WAIT, STEP_LIMIT, MAX_WAIT = "3s", "60s", 60
SQLSTATES = {"55P03": "LOCK_WAIT_EXCEEDED", "57014": "TIME_LIMIT_EXCEEDED"}


class CutoverStop(ValueError):
    """멈춘 원인. 고정 코드만 담으므로 그대로 출력할 수 있다."""


def require_target(db: Connection) -> str:
    """DB 이름만으로는 운영과 구분할 수 없다. 리허설이 클러스터에 새긴 이름과 이번 실행의 표식이 같아야 한다."""
    project = os.getenv("SYNTHETIC_CUTOVER_PROJECT", "")
    cluster = db.scalar(text("SELECT current_setting('cluster_name')"))
    if not re.fullmatch("nx-cutover-[a-f0-9]{12}", project) or not re.fullmatch(f"{project}-[a-z]+", cluster):
        raise CutoverStop("SYNTHETIC_CUTOVER_REQUIRED")
    if db.scalar(text("""SELECT current_database() <> :name OR current_setting('server_version_num')::int / 10000 <> 16
            OR EXISTS (SELECT FROM pg_database WHERE datname NOT IN (:name, 'postgres', 'template0', 'template1'))"""),
                 {"name": DATABASE}):
        raise CutoverStop("DEDICATED_DATABASE_REQUIRED")
    return cluster


def connection_fault(db: Connection) -> str | None:
    """이 DB에 붙은 다른 연결. 앱 계정이 아니어도 구버전 앱이나 준비 작업일 수 있어 모두 센다."""
    if not db.scalar(text("SELECT rolsuper FROM pg_roles WHERE rolname = current_user")):
        return "CONNECTIONS_UNREADABLE"  # 권한이 부족하면 남의 연결 종류가 비어 보인다.
    # 한 거래 안에서는 첫 조회 결과가 재사용된다. 비우지 않으면 확인 뒤의 재접속을 보지 못한다.
    db.exec_driver_sql("SELECT pg_stat_clear_snapshot()")
    users = db.scalars(text("""
        SELECT coalesce(usename::text, '') FROM pg_stat_activity
        WHERE datid = (SELECT oid FROM pg_database WHERE datname = current_database())
          AND pid <> pg_backend_pid() AND leader_pid IS DISTINCT FROM pg_backend_pid()
          AND backend_type IS DISTINCT FROM 'autovacuum worker'""")).all()
    if "nexus_app" in users:
        return "APP_CONNECTED"
    if users:
        return "OTHER_CLIENT_CONNECTED"
    # 준비된 트랜잭션은 연결이 끊긴 뒤에도 잠금과 저장을 쥐고 있다가 나중에 확정된다.
    if db.scalar(text("SELECT EXISTS (SELECT FROM pg_prepared_xacts WHERE database = current_database())")):
        return "PREPARED_TRANSACTION_PRESENT"
    return None


def require_quiet(db: Connection, wait: float = 0) -> None:
    deadline = time.monotonic() + wait
    while fault := connection_fault(db):
        if fault == "CONNECTIONS_UNREADABLE" or time.monotonic() >= deadline:
            raise CutoverStop(fault)
        time.sleep(0.2)


def begin(db: Connection, wait: float = 0) -> str:
    db.exec_driver_sql(f"SET LOCAL lock_timeout = '{LOCK_WAIT}'")
    db.exec_driver_sql(f"SET LOCAL statement_timeout = '{STEP_LIMIT}'")
    db.exec_driver_sql("SET LOCAL timezone = 'UTC'")
    db.exec_driver_sql("SET LOCAL search_path = public")
    cluster = require_target(db)
    if (fault := connection_fault(db)) == "CONNECTIONS_UNREADABLE":
        raise CutoverStop(fault)
    # 실패한 문장을 DB 로그에 남기지 않는다. 여는 단계의 문장에는 암호 검증값이 있다.
    db.exec_driver_sql("SET LOCAL log_min_error_statement = panic")
    deadline = time.monotonic() + wait
    while not db.scalar(text("SELECT pg_try_advisory_xact_lock(:key)"), {"key": PREPARE_LOCK}):
        fault = connection_fault(db)
        # 앱 연결이 보이면 잠금 소유자가 누구든 APP_CONNECTED일 수 있다. 앞선 작업의 결과를 뜻하지 않는다.
        if fault != "APP_CONNECTED":
            raise CutoverStop("PREPARATION_IN_PROGRESS")
        if time.monotonic() >= deadline:
            raise CutoverStop(fault)
        time.sleep(0.2)
    return cluster


def table_names(db: Connection) -> set[str]:
    return set(db.scalars(text("SELECT tablename FROM pg_tables WHERE schemaname = 'public'")))


def inspect(db: Connection) -> str:
    """버전·표 목록·보호 트리거·역할을 읽기만 한다. 다르면 고치지 않고 멈춘다."""
    known = {"nexus_migrator", "nexus_app", "nexus_backup"}
    roles = set(db.scalars(text("""SELECT rolname FROM pg_roles WHERE rolname LIKE 'nexus%'
        OR rolcanlogin AND rolname <> session_user""")))
    tables = table_names(db)
    if not tables:
        if roles:
            raise CutoverStop("UNEXPECTED_ROLES")
        return EMPTY
    if roles != known or db.scalar(text("""SELECT EXISTS (SELECT FROM pg_roles r WHERE rolname LIKE 'nexus%' AND (
            rolsuper OR rolcreatedb OR rolcreaterole OR rolreplication OR rolbypassrls
            OR rolcanlogin AND rolname = 'nexus_migrator'
            OR EXISTS (SELECT FROM pg_auth_members WHERE member = r.oid OR roleid = r.oid)))""")):
        raise CutoverStop("UNEXPECTED_ROLES")
    if "alembic_version" not in tables:
        raise CutoverStop("UNSUPPORTED_LEDGER_SCHEMA")
    if fault := version_fault(db):
        raise CutoverStop(fault)
    version = db.scalar(text("SELECT version_num FROM public.alembic_version"))
    if tables != set(VERSION_TABLES.get(version, "").split(", ")):
        raise CutoverStop("UNSUPPORTED_LEDGER_SCHEMA")
    if fault := guard_fault(db):
        raise CutoverStop(fault)
    return version


def app_privileges(db: Connection) -> dict[str, set[str]]:
    found: dict[str, set[str]] = {}
    for privilege, table in db.execute(text("""
            SELECT a.privilege_type, c.relname FROM pg_class c CROSS JOIN LATERAL aclexplode(c.relacl) a
            WHERE c.relnamespace = 'public'::regnamespace AND a.grantee = to_regrole('nexus_app')""")):
        found.setdefault(privilege, set()).add(table)
    return found


def closed_layers(db: Connection) -> list[bool]:
    can_login = db.scalar(text("SELECT EXISTS (SELECT FROM pg_roles WHERE rolname = 'nexus_app' AND rolcanlogin)"))
    return [not can_login, not app_privileges(db), sealed(db)]


def shut(db: Connection) -> None:
    """로그인 금지는 새 연결을, 표 권한 회수는 마지막 확인과 커밋 사이에 들어온 연결까지 막는다.

    기본 읽기 전용은 관리 계정으로 뜨는 구버전의 실수를 줄일 뿐이며 세션에서 풀 수 있다.
    """
    if db.scalar(text("SELECT to_regrole('nexus_app') IS NOT NULL")):
        db.exec_driver_sql("ALTER ROLE nexus_app NOLOGIN")
        db.exec_driver_sql("REVOKE ALL ON ALL TABLES IN SCHEMA public FROM nexus_app")
    db.exec_driver_sql(f"ALTER DATABASE {DATABASE} SET default_transaction_read_only = on")


def lock_tables(db: Connection) -> None:
    if tables := sorted(table_names(db)):
        db.exec_driver_sql(f"LOCK TABLE {', '.join('public.' + name for name in tables)} IN ACCESS EXCLUSIVE MODE")


def evidence(db: Connection, engine: Engine) -> dict:
    """값은 내보내지 않는다. 표마다 건수와 전체 행의 요약값, 감사 체인의 끝만 남긴다."""
    rows = {}
    for table in sorted(table_names(db) - {"alembic_version"}):
        rows[table] = list(db.exec_driver_sql(f"""
            SELECT count(*), md5(coalesce(string_agg(h, '' ORDER BY h), ''))
            FROM (SELECT md5(to_jsonb(t)::text) AS h FROM public.{table} t) x""").one())
    if "access_logs" not in rows:
        return dict(rows=rows, audit=None)
    chain = AccessLogger(engine).verify()  # 같은 거래의 연결로 읽는다.
    if not chain["ok"]:
        raise CutoverStop("AUDIT_CHAIN_BROKEN")
    return dict(rows=rows, audit=[chain["count"], chain["last"].hash if chain["last"] else None])


def read_receipt(raw: str) -> dict:
    """앞 단계의 출력. 근거이지 승인서가 아니며, DB의 현재 상태와 다시 대조한다."""
    try:
        value = json.loads(raw)
        audit, rows = value["audit"], value["rows"]
        if (set(value) != {"status", "cluster", "from", "to", "version", "rows", "audit", "reissued", "decision"}
                or value["status"] not in ("CLOSED", "MIGRATED") or (value["from"], value["to"]) not in STEPS
                or value["version"] != value["from" if value["status"] == "CLOSED" else "to"]
                or type(value["reissued"]) is not bool or not isinstance(value["cluster"], str) or not isinstance(rows, dict)
                or not all(isinstance(v, list) and len(v) == 2 and type(v[0]) is int for v in rows.values())
                or not (audit is None or isinstance(audit, list) and len(audit) == 2 and type(audit[0]) is int)):
            raise ValueError
    except (ValueError, KeyError, TypeError):
        raise CutoverStop("INVALID_RECEIPT") from None
    return value


def receipt(status: str, cluster: str, start: str, target: str, version: str, found: dict, reissued: bool) -> dict:
    return {"status": status, "cluster": cluster, "from": start, "to": target, "version": version, **found,
            "reissued": reissued, "decision": "HOLD_EXCEL"}


def close(engine: Engine, start: str, target: str, wait: float, reissue: bool = False) -> dict:
    """reissue는 앞선 작업 종료와 닫힘을 따로 확인한 뒤 잃어버린 근거만 다시 낸다.

    다시 낸 근거는 닫은 시점이 아니라 지금의 상태다. 그 사이의 변경은 독립 원장과 따로 대조해야 한다.
    """
    if (start, target) not in STEPS:
        raise CutoverStop("UNSUPPORTED_TRANSITION")
    with transaction(engine) as db:
        cluster = begin(db, wait)
        require_quiet(db, wait)
        version = inspect(db)
        if version != start:
            raise CutoverStop("VERSION_MISMATCH")
        layers = closed_layers(db)
        if reissue:
            if not all(layers):
                raise CutoverStop("APP_NOT_CLOSED")
            return receipt("CLOSED", cluster, start, target, version, evidence(db, engine), True)
        if layers[2] or version != EMPTY and any(layers):
            raise CutoverStop("ALREADY_CLOSED")
        # 권한표와 다르면 다시 열 때 누군가 일부러 좁힌 권한을 넓히게 된다.
        if version != EMPTY and app_privileges(db) != app_grants(version):
            raise CutoverStop("APP_PRIVILEGES_CHANGED")
        lock_tables(db)
        found = evidence(db, engine)
        shut(db)
        require_quiet(db)
    return receipt("CLOSED", cluster, start, target, version, found, False)


def migrate(engine: Engine, before: dict, wait: float) -> dict:
    if before["status"] != "CLOSED" or before["from"] == before["to"]:
        raise CutoverStop("NOTHING_TO_MIGRATE")
    start, target = before["from"], before["to"]
    with transaction(engine) as db:
        cluster = begin(db, wait)
        require_quiet(db, wait)
        if cluster != before["cluster"]:
            raise CutoverStop("RECEIPT_MISMATCH")
        if not all(closed_layers(db)):
            raise CutoverStop("APP_NOT_CLOSED")
        version = inspect(db)
        if version not in (start, target):
            raise CutoverStop("VERSION_MISMATCH")
        lock_tables(db)
        if version == start:
            if evidence(db, engine) != {k: before[k] for k in ("rows", "audit")}:
                raise CutoverStop("CHANGED_WHILE_CLOSED")
            upgrade(db, start, target)
            if inspect(db) != target:
                raise CutoverStop("MIGRATION_RESULT_MISMATCH")
            shut(db)
        # 확정된 뒤 출력을 잃고 다시 실행한 경우도 여기로 온다. 다시 이관하지 않고 대조만 한다.
        found = evidence(db, engine)
        added = found["rows"].keys() - before["rows"].keys()
        # 이관이 만든 새 표는 비어 있어야 하고 기존 행과 감사 끝은 그대로여야 한다. 옛 행에서 요청이나 승인을 추정하지 않는다.
        if (any(found["rows"][name][0] for name in added) or not all(closed_layers(db))
                or {k: v for k, v in found["rows"].items() if k not in added} != before["rows"]
                or start != EMPTY and found["audit"] != before["audit"]):
            raise CutoverStop("MIGRATION_RESULT_MISMATCH")
        require_quiet(db)
    return receipt("MIGRATED", cluster, start, target, target, found, before["reissued"])


def upgrade(db: Connection, start: str, target: str) -> None:
    """기존 이관 파일을 그대로 쓴다. 다른 표나 역할을 고치지 않는다."""
    if start == EMPTY:
        _configure_owners(db, DATABASE, set())
    db.exec_driver_sql("SET LOCAL ROLE nexus_migrator")
    config = Config(str(ROOT / "alembic.ini"))
    config.set_main_option("script_location", str(ROOT / "migrations"))
    config.attributes["connection"] = db
    command.upgrade(config, target)
    _grant_permissions(db, target)
    db.exec_driver_sql("RESET ROLE")


def same_password(verifier: str | None, password: str) -> bool:
    """저장된 SCRAM 검증값이 같은 암호에서 나왔는지 본다. 로그인을 열어 시험하지 않는다."""
    found = re.fullmatch(r"SCRAM-SHA-256\$(\d+):([^$]+)\$([^:]+):.+", verifier or "")
    if not found:
        return False
    salted = hashlib.pbkdf2_hmac("sha256", password.encode(), base64.b64decode(found[2]), int(found[1]))
    stored = hashlib.sha256(hmac.digest(salted, b"Client Key", "sha256")).digest()
    return hmac.compare_digest(stored, base64.b64decode(found[3]))


def open_app(engine: Engine, before: dict, version: str, password: str, wait: float) -> dict:
    """앱 계정을 새 암호로만 연다. 옛 암호를 가진 앱은 떠 있든 다시 뜨든 DB 버전이 같아도 접속하지 못한다."""
    # 이관이 취소됐으면 닫을 때의 근거로 이전 버전을, 마쳤으면 이관 뒤의 근거로 새 버전을 연다.
    if version != before["version"] or version == EMPTY:
        raise CutoverStop("VERSION_MISMATCH")
    if not re.fullmatch(r"[\x21-\x7e]{24,}", password):
        raise CutoverStop("NEW_APP_PASSWORD_REQUIRED")
    with transaction(engine) as db:
        cluster = begin(db, wait)
        require_quiet(db, wait)
        if cluster != before["cluster"]:
            raise CutoverStop("RECEIPT_MISMATCH")
        if not all(closed_layers(db)):
            raise CutoverStop("APP_NOT_CLOSED")
        if inspect(db) != version:
            raise CutoverStop("VERSION_MISMATCH")
        lock_tables(db)
        found = evidence(db, engine)
        if found != {k: before[k] for k in ("rows", "audit")}:
            raise CutoverStop("CHANGED_WHILE_CLOSED")
        verifiers = db.scalars(text("SELECT rolpassword FROM pg_authid WHERE rolcanlogin OR rolname = 'nexus_app'")).all()
        if any(same_password(value, password) for value in verifiers):
            raise CutoverStop("APP_PASSWORD_REUSED")
        db.exec_driver_sql("SET LOCAL ROLE nexus_migrator")
        _grant_permissions(db, version)
        db.exec_driver_sql("RESET ROLE")
        verifier = db.connection.driver_connection.pgconn.encrypt_password(
            password.encode(), b"nexus_app", b"scram-sha-256").decode()
        db.exec_driver_sql(f"ALTER ROLE nexus_app LOGIN PASSWORD '{verifier}'")
        db.exec_driver_sql(f"ALTER DATABASE {DATABASE} RESET default_transaction_read_only")
        if app_privileges(db) != app_grants(version) or any(closed_layers(db)):
            raise CutoverStop("OPEN_RESULT_MISMATCH")
        require_quiet(db)
    # 여는 것과 앱 기동은 다르다. 앱은 지정한 이미지로 사람이 따로 띄우고, 업무는 계속 기존 엑셀에서 한다.
    return receipt("OPENED_FOR_CHECK", cluster, before["from"], before["to"], version, found, before["reissued"])


def main() -> None:
    parser = argparse.ArgumentParser()
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("close", "migrate", "open"):
        command_parser = commands.add_parser(name)
        command_parser.add_argument("--wait", type=int, choices=range(MAX_WAIT + 1), default=10, metavar="SECONDS")
        if name == "close":
            command_parser.add_argument("--from", dest="start", required=True)
            command_parser.add_argument("--to", dest="target", required=True)
            command_parser.add_argument("--reissue", action="store_true")
        if name == "open":
            command_parser.add_argument("--version", required=True)
    args = parser.parse_args()
    # 닫힌 DB의 기본값은 읽기 전용이다. 이 도구의 연결 하나만 명시적으로 쓴다.
    engine = create_engine("postgresql+psycopg://", hide_parameters=True, poolclass=NullPool, connect_args=dict(
        application_name="nexus-cutover", connect_timeout=5, options="-c default_transaction_read_only=off"))
    try:
        if args.command == "close":
            done = close(engine, args.start, args.target, args.wait, args.reissue)
        elif args.command == "migrate":
            done = migrate(engine, read_receipt(sys.stdin.read()), args.wait)
        else:
            done = open_app(engine, read_receipt(sys.stdin.read()), args.version,
                            os.environ.get("CORIOPS_NEW_APP_PASSWORD", ""), args.wait)
    except CutoverStop as stop:
        raise SystemExit(f"CUTOVER_STOPPED ({stop})") from None
    except Exception as error:
        # 예외 원문에는 SQL·접속 정보가 있을 수 있다.
        raise SystemExit(f"CUTOVER_STOPPED ({cause(error)})") from None
    finally:
        engine.dispose()
    print(json.dumps(done))


def cause(error: Exception) -> str:
    state = getattr(getattr(error, "orig", None), "sqlstate", None)
    if state in SQLSTATES:
        return SQLSTATES[state]
    if isinstance(error, DBAPIError) and error.connection_invalidated:
        # 늦은 COMMIT이 가능하다. 재실행·기동을 보류하고 남은 작업의 종료와 DB 상태를 읽기 전용으로 대조한다.
        return "CONNECTION_LOST_RESULT_UNKNOWN"
    if isinstance(error, OperationalError) and state is None:
        return "DATABASE_UNREACHABLE"
    return "STEP_FAILED"


if __name__ == "__main__":
    main()
