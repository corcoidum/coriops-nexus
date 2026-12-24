"""새 격리 클러스터의 빈 합성 사본만 쓴다. 기존 DB 초기화나 앱 권한 변경은 하지 않는다."""

from contextlib import ExitStack
import os
import re
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine

from app.kernel.access_log import AccessLogger
from app.kernel.auth import AuthService
from app.ledger_server import block_outbound_sockets, check_runtime, database_address
from app.main import create_app
from app.modules.endoscopy_pathology.ledger_db import PostgresStore
from app.modules.endoscopy_pathology.manual_dashboard import ManualDashboardService
from ledger_helpers import FixedClock
import test_auth_access_log as auth


@pytest.fixture(scope="session", autouse=True)
def isolated():
    if (not re.fullmatch("nx-close-[a-f0-9]{12}", os.getenv("CORIOPS_CLOSE_TEST", ""))
            or (os.getenv("PGHOST"), os.getenv("PGDATABASE"), os.getenv("PGUSER"),
                os.getenv("CORIOPS_DATABASE_URL")) != ("db", "rehearsal", "nexus_app", "postgresql+psycopg://")):
        raise RuntimeError("SYNTHETIC_CLOSE_TEST_REQUIRED")
    block_outbound_sockets(*database_address())


@pytest.fixture
def pair(request, tmp_path, monkeypatch):
    name = f"close_test_{request.session.items.index(request.node)}"
    monkeypatch.setenv("PGDATABASE", name)
    check_runtime()
    clock = FixedClock()
    with ExitStack() as stack:
        def engine(**kwargs):
            db = create_engine("postgresql+psycopg://", connect_args=kwargs)
            stack.callback(db.dispose)
            return db

        reader = engine(user="nexus_backup", password=os.environ["CORIOPS_BACKUP_PASSWORD"],
                        options="-c default_transaction_read_only=on")
        with reader.connect() as db:
            assert db.exec_driver_sql("""SELECT current_database(),session_user,current_setting('transaction_read_only'),
                current_setting('server_version_num')::int/10000,(SELECT count(*) FROM staff)""").one() == (
                name, "nexus_backup", "on", 16, 0)

        def login(username):
            db = engine()
            service = ManualDashboardService(clock=clock, store=PostgresStore(db), export_dir=tmp_path)
            account = AuthService(db, clock)
            actor = auth.make_staff(account, username, ["ADMIN"])
            app = create_app(service, auth=account, access_log=AccessLogger(db, clock), synthetic_imports=True)
            client = stack.enter_context(auth.client_for(app))
            assert auth.login(client, username).status_code == 303
            return SimpleNamespace(client=client, actor=actor, service=service, engine=db)

        yield SimpleNamespace(a=login("firstshift"), b=login("secondshift"), reader=reader, folder=tmp_path, clock=clock)
        assert AccessLogger(reader, clock).verify()["ok"]
