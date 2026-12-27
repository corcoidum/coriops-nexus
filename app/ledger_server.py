"""DB 저장 장부 서버. 비소유 앱 역할을 확인하고, DB 외 발신 연결은 막는다."""

import os
import socket

from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url
import uvicorn

from app.demo_server import SERVER_PORT, block_outbound_sockets
from app.kernel.diagnostics import diagnostic, protect_server_logs
from app.kernel.network import NetworkPolicy
from app.modules.endoscopy_pathology.ledger_db import database_url
from app.schema_check import HEAD, guard_fault, version_fault


def check_runtime() -> None:
    engine = create_engine(database_url(), hide_parameters=True)
    try:
        with engine.connect() as db:
            # 버전이 둘 이상이면 아래 단일 조회부터 실패한다. 원인을 먼저 구별한다.
            if fault := version_fault(db):
                raise SystemExit(fault)
            allowed = db.scalar(text("""
                SELECT current_user = 'nexus_app' AND session_user = current_user
                  AND NOT (rolsuper OR rolcreatedb OR rolcreaterole OR rolreplication OR rolbypassrls)
                  AND NOT EXISTS (SELECT FROM pg_auth_members WHERE member=pg_roles.oid)
                  AND NOT has_schema_privilege('public','CREATE')
                  AND NOT has_database_privilege(current_database(),'CREATE,TEMP')
                  AND NOT EXISTS (
                    SELECT FROM pg_tables WHERE schemaname='public' AND
                      (tableowner <> 'nexus_migrator' OR has_table_privilege(
                         'public.' || quote_ident(tablename), 'TRUNCATE,TRIGGER,REFERENCES')
                       OR (tablename IN ('access_logs','permission_history','access_log_reviews','ledger_exports','lab_holds','form_events','correction_events')
                           AND has_table_privilege('public.' || quote_ident(tablename), 'UPDATE,DELETE'))))
                  AND (SELECT version_num FROM public.alembic_version) = :head
                  AND has_table_privilege(to_regclass('public.correction_events'), 'SELECT')
                  AND has_table_privilege(to_regclass('public.correction_events'), 'INSERT')
                  AND has_table_privilege(to_regclass('public.form_events'), 'SELECT')
                  AND has_table_privilege(to_regclass('public.form_events'), 'INSERT')
                  AND has_table_privilege(to_regclass('public.lab_holds'), 'SELECT')
                  AND has_table_privilege(to_regclass('public.lab_holds'), 'INSERT')
                  AND has_table_privilege(to_regclass('public.lab_orders'), 'SELECT')
                  AND NOT has_table_privilege(to_regclass('public.lab_orders'), 'INSERT,UPDATE,DELETE')
                FROM pg_roles WHERE rolname=current_user
            """), {"head": HEAD})
            if not allowed:
                raise SystemExit("UNSAFE_LEDGER_DB_ROLE_OR_SCHEMA")
            if fault := guard_fault(db):
                raise SystemExit(fault)
    finally:
        engine.dispose()


def database_address() -> tuple[frozenset[str], int]:
    url = make_url(database_url())
    host = url.host or os.environ.get("PGHOST", "localhost")
    port = url.port or int(os.environ.get("PGPORT", "5432"))
    # 이름과 실제 IP를 모두 허용 목록에 넣은 뒤 차단을 건다.
    addresses = {host, *(entry[4][0] for entry in socket.getaddrinfo(host, port, type=socket.SOCK_STREAM))}
    return frozenset(addresses), port


def main() -> None:
    if not os.environ.get("CORIOPS_DATABASE_URL"):
        raise SystemExit("CORIOPS_DATABASE_URL이 없습니다. 메모리 시연은 app.demo_server를 사용하세요.")
    NetworkPolicy.load()  # 잘못된 리허설 설정으로 DB 변경부터 실행하지 않는다.
    hosts, port = database_address()
    block_outbound_sockets(hosts, port, response_port=SERVER_PORT)
    check_runtime()
    # Uvicorn이 전달 헤더로 TCP 상대 주소를 먼저 바꾸지 않도록 앱 한 곳에서만 판정한다.
    uvicorn.run("app.main:app", host="0.0.0.0", port=SERVER_PORT, access_log=False, proxy_headers=False, log_config=None)


if __name__ == "__main__":
    protect_server_logs()
    try:
        main()
    except Exception as error:
        diagnostic("STARTUP", error)
        raise SystemExit(1) from None
