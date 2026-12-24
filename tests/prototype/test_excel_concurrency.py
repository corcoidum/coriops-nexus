"""격리 PG16에서 실제 집합·규칙·감사 잠금과 별도 세션의 원행을 관찰한다."""

import re
from concurrent.futures import ThreadPoolExecutor, wait
from contextlib import contextmanager, nullcontext
from datetime import date, timedelta
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, event

from app.kernel.access_log import LOCK_KEY
from app.modules.endoscopy_pathology.ledger_db import database_url
from app.modules.endoscopy_pathology.ledger_model import LedgerEntry
from ledger_helpers import biopsy_row, import_token, period_book
import test_excel_safety as safety
from test_excel_safety import COMMIT, DAY, auth, intake, issue, state, upload, wait_for_lock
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
            limited = next(iter(done))
            form = forms[jobs.index(limited)]
            page = limited.result()
            assert page.text.count('action="/ledger/import/review"') == 1 and COMMIT not in page.text
            assert f'name="token" value="{form["token"]}"' in page.text
            assert f'name="csrf_token" value="{form["csrf_token"]}"' in page.text
            assert form["token"] not in str(page.url) + str(page.headers)
            assert "no-store" in page.headers["cache-control"]
            busy = forms[jobs.index(next(iter(pending)))]
            for response in (a.post(COMMIT, data=busy),
                             b.post(COMMIT, data=dict(form, csrf_token=auth.csrf(b)))):
                assert response.status_code in (409, 410) and safety.REVIEW not in response.text
            assert a.post(safety.REVIEW, data=dict(form, csrf_token="invalid")).status_code == 403
            review = a.post(safety.REVIEW, data=form)
            assert import_token(review) == form["token"] and "시트 1" in review.text
            assert re.search(r"대조 번호 [a-f0-9]{12}", page.text)[0] in review.text
            assert gate.exec_driver_sql("SELECT count(*) FROM pg_locks WHERE objid=7340013 "
                                        "AND locktype='advisory' AND NOT granted").scalar_one() == 2
            assert pool.submit(b.get, "/ledger/excel").result(timeout=2).status_code == 200
            assert pool.submit(auth.login, anon, "secondshift").result(timeout=2).status_code == 303
            for job in pending:
                response = job.result(timeout=8)
                assert response.status_code == 409 and "대기 시간" in response.text
                assert safety.REVIEW not in response.text and COMMIT not in response.text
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
    safety.reject(client, form, 410)
    saved = state(service)
    assert len(saved[0]) == len(saved[3]) == 1 and not saved[2] and not saved[-1]
    with observer() as db:
        assert db.exec_driver_sql("SELECT status FROM rule_runs").scalars().all() == ["SUCCEEDED"]
        assert db.exec_driver_sql("""
            SELECT t.subject_id, r.rule_id, t.status FROM tasks t JOIN rules r ON t.rule_id=r.id
        """).all() == [(entry_id, "PATH.L03", "OPEN")]


def overdue_form(client, ledger):
    day = date(2026, 9, 1)
    charts = ("T-7301", "T-7302")
    if ledger == "tissue":
        rows = [biopsy_row(day, "", chart, "합성대조", result="") for chart in charts]
    else:
        rows = [[day, chart, "합성대조", "M", ""] for chart in charts]
    page = upload(client, period_book(ledger, rows), ledger)
    return dict(csrf_token=auth.csrf(client), token=import_token(page))


def overdue_tasks():
    with observer() as db:
        return db.exec_driver_sql("""
            SELECT e.id, t.status, t.id, t.resolved_by FROM exams e
            JOIN tasks t ON t.subject_id=e.id JOIN rules r ON r.id=t.rule_id
            WHERE r.rule_id='PATH.L02' ORDER BY e.id
        """).all()


@pytest.mark.parametrize("ledger", ["tissue", "clo"])
@pytest.mark.parametrize("other_app", [False, True])
@pytest.mark.parametrize("delay", ["audit", "commit", "rollback"])
def test_full_run_waits_for_latest_exam_candidates(logged, clock, ledger, other_app, delay):
    a, service = logged
    other = intake.another(clock, "secondshift") if other_app else auth.client_for(a.app)
    with other as b, ThreadPoolExecutor(2) as pool:
        if not other_app:
            assert auth.login(b, "secondshift").status_code == 303
        for app in (a.app, b.app):
            assert app.state.dashboard_service.tasks.run().status == "SUCCEEDED"
        clock.moment += timedelta(minutes=6)
        form = overdue_form(a, ledger)
        key = LOCK_KEY if delay == "audit" else 6149824
        trigger = (nullcontext() if delay == "audit" else
                   auth.delayed_review_rollback(service.engine, "excel_commit", rollback=delay == "rollback"))
        with trigger, observer() as gate:
            gate.exec_driver_sql("SELECT pg_advisory_xact_lock(%s)", (key,))
            commit = pool.submit(a.post, COMMIT, data=form)
            wait_for_lock(gate, key, commit)
            read = pool.submit(b.get, "/tasks?scope=all" if other_app else "/dashboard?new=1")
            wait_for_lock(gate, 7340012, read)
            assert not overdue_tasks()
        assert read.result(timeout=8).status_code == 200
        response = commit.result(timeout=8)
        if delay == "rollback":
            assert response.status_code == 500 and not overdue_tasks()
            empty = state(service)
            assert not any(empty[:4]) and not empty[-1] and not empty[7]
            response = a.post(COMMIT, data=form)
        assert response.status_code == 200 and a.post(COMMIT, data=form).status_code == 410
        saved = state(service)
        tasks = overdue_tasks()
        assert len(saved[0]) == len(saved[1]) == len(saved[-1]) == len(tasks) == 2
        assert len(saved[2]) == 1 and not saved[3]
        assert {str(t[0]) for t in tasks} == {e["id"] for e in saved[0]}
        assert all(t[1] == "OPEN" for t in tasks) and all(run["status"] == "SUCCEEDED" for run in saved[8])
        clock.moment += timedelta(minutes=6)
        page = b.get("/tasks?scope=all")
        path = "/dashboard" if ledger == "tissue" else "/clo"
        for entry_id, *_ in tasks:
            assert f'href="{path}?selected_id={entry_id}"' in page.text
        assert overdue_tasks() == tasks
        for index, (entry_id, *_) in enumerate(tasks):
            fields = (dict(report_ref=f"T73{index:02d}", result_notation="H#1", site_summary="합성 위치")
                      if ledger == "tissue" else dict(result_notation="+"))
            assert intake.send(b, f"/ledger/cases/{entry_id}/receive", fields).status_code == 303
            assert [t[1] for t in overdue_tasks()] == ["AUTO_RESOLVED"] * (index + 1) + ["OPEN"] * (1 - index)
        assert len(state(service)[3]) == 2


@pytest.mark.parametrize("status", ["DONE", "DISMISSED"])
def test_full_run_preserves_manual_resolution_and_original_task_ids(logged, clock, status):
    client, service = logged
    assert client.post(COMMIT, data=overdue_form(client, "tissue")).status_code == 200
    before = overdue_tasks()
    assert len(before) == 2
    for _, _, task_id, _ in before:
        service.tasks.close(task_id, status, "합성확인", "합성 수기 처리")
    clock.moment += timedelta(minutes=6)
    assert client.get("/tasks?scope=all").status_code == 200
    assert overdue_tasks() == [(entry, status, key, "합성확인") for entry, _, key, _ in before]


@pytest.mark.parametrize("stage", ["rule_insert", "commit"])
@pytest.mark.parametrize("next_path", [safety.REVIEW, COMMIT])
def test_database_disconnect_retires_form_before_any_retry(logged, stage, next_path):
    client, service = logged
    form = issue(client)
    before = state(service)
    target = None
    terminated = []

    def terminate(connection):
        # 다른 작업과 공유하지 않는 합성 PG에서 이 폼의 규칙 실행 연결만 끊는다.
        pid = connection.connection.driver_connection.info.backend_pid
        with observer() as db:
            assert db.exec_driver_sql("SELECT pg_terminate_backend(%s, 2000)", (pid,)).scalar_one()
        terminated.append(pid)

    def on_statement(connection, cursor, sql, params, context, many):
        nonlocal target
        if sql.startswith("INSERT INTO rule_runs") and target is None:
            target = connection
            if stage == "rule_insert":
                terminate(connection)

    def on_commit(connection):
        if connection is target and stage == "commit":
            terminate(connection)

    event.listen(service.engine, "before_cursor_execute", on_statement)
    event.listen(service.engine, "commit", on_commit)
    try:
        response = client.post(COMMIT, data=form)
    finally:
        event.remove(service.engine, "before_cursor_execute", on_statement)
        event.remove(service.engine, "commit", on_commit)
    assert len(terminated) == 1 and response.status_code == 500
    assert all(word not in response.text for word in ("57P01", "rule_runs", "INSERT", form["token"]))
    refused = client.post(next_path, data=form)
    assert refused.status_code == 410 and "저장 여부를 판단할 수 없습니다" in refused.text
    assert COMMIT not in refused.text and state(service) == before
    assert client.get("/dashboard").status_code == 200
    fresh = issue(client)
    assert client.post(COMMIT, data=fresh).status_code == 200
    safety.reject(client, fresh, 410)
    saved = state(service)
    assert len(saved[0]) == len(saved[1]) == len(saved[2]) == len(saved[-1]) == 1


def test_rule_timeout_is_not_retried_to_record_a_failed_import(logged):
    client, service = logged
    assert service.tasks.run().status == "SUCCEEDED"
    form = issue(client)
    before = state(service)
    attempts = []

    def count_lock(connection, cursor, sql, params, context, many):
        if "pg_advisory_xact_lock" in sql and isinstance(params, dict) and params.get("key") == 7340012:
            attempts.append(1)

    event.listen(service.engine, "before_cursor_execute", count_lock)
    try:
        with observer() as gate:
            gate.exec_driver_sql("SELECT pg_advisory_xact_lock(7340012)")
            result = client.post(COMMIT, data=form)
            assert attempts == [1]
            assert result.status_code == 409 and "대기 시간" in result.text
            assert state(service) == before
    finally:
        event.remove(service.engine, "before_cursor_execute", count_lock)
    safety.reject(client, form, 410)
    assert state(service) == before


def test_confirmed_check_violation_allows_one_explicit_retry(logged):
    client, service = logged
    form = issue(client)
    before = state(service)
    with auth.delayed_review_rollback(service.engine, "excel_commit", check_violation=True):
        failed = client.post(COMMIT, data=form)
    assert failed.status_code == 500 and "23514" not in failed.text and state(service) == before
    assert import_token(client.post(safety.REVIEW, data=form)) == form["token"]
    assert client.post(COMMIT, data=form).status_code == 200
    safety.reject(client, form, 410)
    saved = state(service)
    assert len(saved[0]) == len(saved[2]) == len(saved[-1]) == 1


@pytest.mark.parametrize("stage", ["before", "during_logout", "during_expiry"])
def test_authorization_loss_distinguishes_commit_window_without_exposing_receipt(logged, clock, stage):
    client, service = logged
    issued = upload(client)
    reference = issued.context["preview"]["reference"]
    form = dict(token=import_token(issued), csrf_token=auth.csrf(client))
    during = stage != "before"
    key = 6149824 if during else 7340013
    trigger = auth.delayed_review_rollback(service.engine, "excel_commit", rollback=False) if during else nullcontext()
    with ThreadPoolExecutor(1) as pool:
        with trigger, observer() as gate:
            gate.exec_driver_sql("SELECT pg_advisory_xact_lock(%s)", (key,))
            job = pool.submit(client.post, COMMIT, data=form)
            wait_for_lock(gate, key, job)
            if stage == "during_expiry":
                clock.moment += timedelta(minutes=16)
            else:
                client.app.state.auth.logout(client.cookies["coriops_session"])
        response = job.result(timeout=8)
    assert response.status_code == 403 and "no-store" in response.headers["cache-control"]
    assert ("확정 응답 확인 불가" in response.text) == during
    assert ("저장됐을 수 있으니" in response.text) == during
    assert all(value not in response.text for value in (form["token"], form["csrf_token"], reference,
                                                        "합성대조", "T-9111", "저장했습니다", "1건", "firstshift"))
    saved = state(service)
    assert len(saved[0]) == len(saved[2]) == len(saved[-1]) == int(during)
    assert client.post(COMMIT, data=form).status_code == 401
    assert auth.login(client, "firstshift").status_code == 303
    safety.reject(client, dict(form, csrf_token=auth.csrf(client)), 410)
    assert state(service) == saved
