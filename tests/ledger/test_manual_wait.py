"""격리된 비소유 앱 두 개. 규칙 평가 순서와 중지·인계 원행은 별도 읽기 연결에서 검사한다."""

from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from time import sleep

import pytest
from sqlalchemy import event

from app.main import create_app
from app.modules.endoscopy_pathology import import_proof
from race_support import pause_call
import test_auth_access_log as auth
from test_corrections import form
from test_excel_concurrency import overdue_form
import test_excel_safety as excel
from test_intake_handoff import HANDOFF, REGISTER, handoff, intake, send


@pytest.mark.parametrize("ledger", ["tissue", "clo"])
def test_manual_wait_full_run_reads_new_open_tasks_after_import(pair, ledger):
    a, b = pair.a, pair.b
    for staff in (a, b):
        assert staff.service.tasks.run().status == "SUCCEEDED"
    pair.clock.moment += timedelta(minutes=6)
    fields = overdue_form(a.client, ledger)
    with pair.reader.connect() as db, ThreadPoolExecutor(2) as pool:
        with pause_call(import_proof, "record", after=True) as recorded:
            commit = pool.submit(a.client.post, excel.COMMIT, data=fields)
            assert recorded.wait(5)
            read = pool.submit(b.client.get, "/dashboard")
            excel.wait_for_lock(db, 7340012, read)
            assert db.exec_driver_sql("SELECT count(*) FROM tasks").scalar_one() == 0
        assert commit.result().status_code == read.result().status_code == 200
        assert db.exec_driver_sql("""SELECT p.chart_no,r.rule_id,t.status,rr.status FROM tasks t
            JOIN rules r ON r.id=t.rule_id JOIN rule_runs rr ON rr.id=t.run_id
            JOIN exams e ON t.subject_id=e.id JOIN patients p ON e.patient_id=p.id ORDER BY p.chart_no
        """).all() == [(chart, "PATH.L02", "OPEN", "SUCCEEDED") for chart in ("T-7301", "T-7302")]


def test_manual_wait_rollback_after_rules(pair, monkeypatch):
    a = pair.a
    fields = overdue_form(a.client, "clo")
    original = import_proof.record

    def failed(*args):
        original(*args)
        raise RuntimeError("SYNTHETIC_BEFORE_COMMIT")

    with monkeypatch.context() as patch:
        patch.setattr(import_proof, "record", failed)
        reply = a.client.post(excel.COMMIT, data=fields)
    assert reply.status_code == 500 and "이번 제출은 저장되지 않았습니다" in reply.text
    with pair.reader.connect() as db:
        for table in ("patients", "exams", "specimens", "ledger_import_batches", "rules", "tasks", "rule_runs"):
            assert db.exec_driver_sql(f"SELECT count(*) FROM {table}").scalar_one() == 0
        assert not db.exec_driver_sql("SELECT 1 FROM form_events WHERE operation='IMPORT_ROWS'").all()
        assert not db.exec_driver_sql("SELECT 1 FROM access_logs WHERE target_type='excel_commit'").all()
    assert not a.service.tasks._synced
    assert a.client.post(excel.COMMIT, data=fields).status_code == 200
    excel.reject(a.client, fields, 410)


@pytest.mark.parametrize("setting", ["lock_timeout", "statement_timeout"])
def test_manual_wait_shorter_db_limit_retires_form(pair, setting):
    a = pair.a
    fields = overdue_form(a.client, "clo")
    attempts = []

    @event.listens_for(a.engine, "begin")
    def short(db):
        db.exec_driver_sql(f"SET LOCAL {setting}='500ms'")

    @event.listens_for(a.engine, "before_cursor_execute")
    def count(db, cursor, sql, values, *args):
        if "pg_advisory_xact_lock" in sql and isinstance(values, dict) and values.get("key") == 7340012:
            attempts.append(1)

    with pair.b.engine.begin() as gate, ThreadPoolExecutor(1) as pool:
        gate.exec_driver_sql("SELECT pg_advisory_xact_lock(7340012)")
        job = pool.submit(a.client.post, excel.COMMIT, data=fields)
        reply = job.result(timeout=3)
        assert reply.status_code == 409 and "폼은 폐기" in reply.text and attempts == [1]
    excel.reject(a.client, fields, 410)
    with pair.reader.connect() as db:
        assert not db.exec_driver_sql("SELECT 1 FROM exams").all()
        assert not db.exec_driver_sql("SELECT 1 FROM access_logs WHERE target_type='excel_commit'").all()


def test_manual_wait_default_off_and_role_checked_before_capacity(pair):
    a = pair.a
    excel.test_default_server_and_read_only_paths_never_issue_or_upgrade((a.client, a.service))
    login = a.client.app.state.auth
    auth.make_staff(login, "manualnurse", ["NURSE"])
    key = a.service.register("CLO", "T-M05", "합성권한", excel.DAY)
    path = f"/ledger/cases/{key}/receive"
    with auth.client_for(create_app(a.service, auth=login)) as nurse:
        assert auth.login(nurse, "manualnurse").status_code == 303
        token = auth.csrf(nurse)
        with a.service._write_slots, a.service._write_slots:
            assert nurse.post(path, data=dict(csrf_token=token, result_notation="+")).status_code == 403
            assert a.client.post(path, data=dict(csrf_token="invalid")).status_code == 403
            assert send(a.client, path, dict(result_notation="+")).status_code == 409
    with pair.reader.connect() as db:
        assert db.exec_driver_sql("""SELECT action,target_type FROM access_logs
            WHERE action='DENIED' OR target_type='ledger_result'""").all() == [("DENIED", "ledger.result")]
        assert not db.exec_driver_sql("SELECT 1 FROM exam_results").all()


def test_manual_wait_expired_after_audit_rolls_back_before_commit(pair, monkeypatch):
    a = pair.a
    data = intake(a.client, "CLO", "T-M04")
    log = a.client.app.state.access_log
    original = log.record

    def pause(**kwargs):
        original(**kwargs)
        if kwargs["target_type"] == "ledger_entry":
            sleep(a.service.manual_writes["request_ms"] / 1000)

    with monkeypatch.context() as patch:
        patch.setattr(log, "record", pause)
        page = send(a.client, REGISTER, data)
    assert page.status_code == 503 and "이번 제출은 저장되지 않았습니다" in page.text
    with pair.reader.connect() as db:
        assert not db.exec_driver_sql("SELECT 1 FROM exams").all()
        assert not db.exec_driver_sql("SELECT 1 FROM access_logs WHERE target_type='ledger_entry' AND action='CREATE'").all()
        assert not db.exec_driver_sql("SELECT 1 FROM form_events WHERE phase='DONE'").all()
    fresh = intake(a.client, "CLO", "T-M04")
    assert fresh["request_id"] != data["request_id"]
    assert send(a.client, REGISTER, fresh).status_code == 303


def test_manual_wait_same_service_other_result_and_pending_handoff(pair):
    a, b = pair.a, pair.b
    for kind, chart in (("BIOPSY", "T-M01"), ("CLO", "T-M02")):
        assert send(a.client, REGISTER, intake(a.client, kind, chart)).status_code == 303
    fields = dict(handoff(a.client), csrf_token=auth.csrf(a.client))
    with pair.reader.connect() as db, ThreadPoolExecutor(1) as pool:
        keys = dict(db.exec_driver_sql("SELECT kind,id FROM exams").all())
        with b.engine.begin() as gate:
            gate.exec_driver_sql("SELECT pg_advisory_xact_lock(7340013)")
            job = pool.submit(a.client.post, HANDOFF, data=fields, follow_redirects=False)
            excel.wait_for_lock(db, 7340013, job)
            result = f"/ledger/cases/{keys['CLO']}/receive"
            assert send(a.client, result, dict(result_notation="+")).status_code == 303
            assert not job.done()
            assert db.exec_driver_sql("SELECT exam_id,result_code FROM exam_results").all() == [(keys["CLO"], "+")]
            assert not db.exec_driver_sql("SELECT 1 FROM ledger_handoffs").all()
        assert job.result().status_code == 303
        assert send(a.client, REGISTER, intake(a.client, "BIOPSY", "T-M03")).status_code == 303
        stale = handoff(a.client)
        key = db.exec_driver_sql("SELECT exam_id FROM specimens WHERE handoff_id IS NULL AND specimen_count=2").scalar_one()
        path = f"/corrections/exam/{key}"
        assert send(b.client, path, form(b.client, path)).status_code == 303
        assert send(a.client, HANDOFF, stale).status_code == 409
        assert db.exec_driver_sql("SELECT exam_id,source_version FROM correction_events").all() == [(key, 0)]
        assert db.exec_driver_sql("SELECT exam_id FROM specimens WHERE handoff_id IS NOT NULL").all() == [(keys["BIOPSY"],)]
        assert db.exec_driver_sql("SELECT subject_ref FROM access_logs WHERE target_type='ledger_handoff'").all() == [
            ("T-M01",)]
