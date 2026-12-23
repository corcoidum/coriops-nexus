"""격리 PG16에서 실제 집합·규칙·감사 잠금과 별도 세션의 원행을 관찰한다."""

from concurrent.futures import ThreadPoolExecutor, wait
from contextlib import contextmanager

from sqlalchemy import create_engine

from app.modules.endoscopy_pathology.ledger_db import database_url
import test_excel_safety as safety
from test_excel_safety import COMMIT, auth, issue, state
from uvicorn_helpers import loopback_client, loopback_server


engine, clean, clock, parts, logged = safety.engine, safety.clean, safety.clock, safety.parts, safety.logged


@contextmanager
def observer():
    engine = create_engine(database_url())
    try:
        with engine.begin() as db:
            yield db
    finally:
        engine.dispose()


def test_fifteen_confirms_leave_connections_for_staff_and_timeout_without_late_write(logged, loopback_listener):
    client, service = logged
    with (loopback_server(client.app, {}, loopback_listener) as url,
          loopback_client(url, "firstshift", auth.PASSWORD) as a,
          loopback_client(url, "secondshift", auth.PASSWORD) as b, loopback_client(url) as anon,
          ThreadPoolExecutor(18) as pool):
        forms = [issue(a, f"T-71{i:02d}") for i in range(15)]
        before = state(service)
        with observer() as gate:
            gate.exec_driver_sql("SELECT pg_advisory_xact_lock(7340013)")
            jobs = [pool.submit(a.post, COMMIT, data=form) for form in forms]
            done, pending = wait(jobs, timeout=2)
            assert len(done) == 13 and len(pending) == 2
            assert all(job.result().status_code == 409 for job in done)
            assert gate.exec_driver_sql("SELECT count(*) FROM pg_locks WHERE objid=7340013 "
                                        "AND locktype='advisory' AND NOT granted").scalar_one() == 2
            assert pool.submit(b.get, "/ledger/excel").result(timeout=2).status_code == 200
            assert pool.submit(auth.login, anon, "secondshift").result(timeout=2).status_code == 303
            for job in pending:
                response = job.result(timeout=8)
                assert response.status_code == 409 and "대기 시간" in response.text
            assert state(service) == before
        assert state(service) == before and not service._confirming
