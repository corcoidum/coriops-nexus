"""격리 PG16에서 실제 집합·규칙·감사 잠금과 별도 세션의 원행을 관찰한다."""

from concurrent.futures import ThreadPoolExecutor, wait
from contextlib import contextmanager
from uuid import uuid4

from sqlalchemy import create_engine

from app.kernel.access_log import LOCK_KEY
from app.modules.endoscopy_pathology.ledger_db import database_url
from app.modules.endoscopy_pathology.ledger_model import LedgerEntry
import test_excel_safety as safety
from test_excel_safety import COMMIT, DAY, auth, issue, state, wait_for_lock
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


def test_first_rule_sync_disconnect_does_not_poison_concurrent_result(logged, clock):
    client, service = logged
    entry_id = uuid4()
    # 기존 원행만 있고 아직 규칙을 한 번도 실행하지 않은 앱이다.
    service._store.write(inserted=[LedgerEntry(entry_id, "BIOPSY", "T-7200", "합성대조", DAY,
                                               clock.now(), clock.now(), entrusted_on=DAY,
                                               procedure_type="stomach", specimen_count=1)])
    form = issue(client)
    with auth.client_for(client.app) as b, ThreadPoolExecutor(2) as pool:
        assert auth.login(b, "secondshift").status_code == 303
        result = dict(csrf_token=auth.csrf(b), report_ref="T7200", result_notation="H#1", site_summary="합성 위치")
        with observer() as gate:
            assert gate.exec_driver_sql("SELECT count(*) FROM rules").scalar_one() == 0
            gate.exec_driver_sql("SELECT pg_advisory_xact_lock(%s)", (LOCK_KEY,))
            first = pool.submit(client.post, COMMIT, data=form)
            wait_for_lock(gate, LOCK_KEY, first)
            # 전용 합성 DB에서 이 요청이 집합 잠금을 보유하고 감사 순번을 기다리는지 교차 확인한다.
            pid = gate.exec_driver_sql("""
                SELECT a.pid FROM pg_locks a JOIN pg_locks f USING(pid)
                WHERE a.locktype='advisory' AND a.objid=%s AND NOT a.granted
                  AND f.locktype='advisory' AND f.objid=7340013 AND f.granted
                  AND a.database=(SELECT oid FROM pg_database WHERE datname=current_database())
            """, (LOCK_KEY,)).scalar_one()
            second = pool.submit(b.post, f"/ledger/cases/{entry_id}/receive", data=result, follow_redirects=False)
            wait_for_lock(gate, 7340012, second)
            assert gate.exec_driver_sql("SELECT pg_terminate_backend(%s)", (pid,)).scalar_one()
            assert first.result(timeout=5).status_code == 500
        assert second.result(timeout=5).status_code == 303
    saved = state(service)
    assert len(saved[0]) == len(saved[3]) == 1 and not saved[2] and not saved[-1]
    with observer() as db:
        assert db.exec_driver_sql("SELECT status FROM rule_runs").scalars().all() == ["SUCCEEDED"]
        assert db.exec_driver_sql("""
            SELECT t.subject_id, r.rule_id, t.status FROM tasks t JOIN rules r ON t.rule_id=r.id
        """).all() == [(entry_id, "PATH.L03", "OPEN")]
