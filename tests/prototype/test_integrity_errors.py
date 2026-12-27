"""실제 제약 오류. 고유키만 충돌(409)이고 CHECK 등은 공통 오류(500)로 간다. 고정 문구 트리거는 쓰지 않는다."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import re
import time
from uuid import uuid4

import pytest
from sqlalchemy.exc import IntegrityError

from app.modules.endoscopy_pathology.ledger_db import ConcurrentUpdate
import test_excel_safety as excel
import test_intake_handoff as intake
import test_ledger_db as ledger


engine, clean, clock, parts, logged = excel.engine, excel.clean, excel.clock, excel.parts, excel.logged
auth = excel.auth


def rows(service):
    tables = ("patients", "exams", "specimens", "exam_results", "ledger_import_batches", "ledger_exports", "tasks",
              "rule_runs", "form_events", "access_logs")
    with service.engine.connect() as db:
        return {t: db.exec_driver_sql(f"SELECT to_jsonb(t) FROM {t} t ORDER BY id").scalars().all() for t in tables}


@contextmanager
def check(engine, table):
    with engine.begin() as db:
        db.exec_driver_sql(f"ALTER TABLE {table} ADD CONSTRAINT synthetic_check CHECK (false) NOT VALID")
    try:
        yield
    finally:
        with engine.begin() as db:
            db.exec_driver_sql(f"ALTER TABLE {table} DROP CONSTRAINT synthetic_check")


@pytest.mark.parametrize("changes,state", [
    (dict(specimen_count=0), "23514"), (dict(sex="X"), "23514"), (dict(procedure_type="knee"), "23514"),
    (dict(patient_name=None), "23502"), (dict(handoff_id=uuid4()), "23503"),
])
def test_store_passes_other_integrity_errors_through(clean, changes, state):
    store = ledger.PostgresStore(clean)
    with pytest.raises(IntegrityError) as caught:
        store.write(inserted=[ledger.entry(), ledger.entry(chart_no="T-9002", **changes)])
    assert caught.value.orig.sqlstate == state and store.entries() == []


def test_store_keeps_unique_and_name_conflicts_as_business_conflicts(clean):
    store = ledger.PostgresStore(clean)
    first = ledger.entry(report_ref="T9700001")
    store.write(inserted=[first])
    for duplicate in (ledger.entry(chart_no="T-9002", report_ref="T9700001"), ledger.entry(id=first.id),
                      ledger.entry(patient_name="합성다른이름")):
        with pytest.raises(ConcurrentUpdate):
            store.write(inserted=[duplicate])
    assert len(store.entries()) == 1


@pytest.mark.parametrize("operation,table", [
    ("REGISTER", "patients"), ("RECEIVE", "exam_results"), ("IMPORT_COMMIT", "ledger_import_batches"),
    ("EXPORT", "ledger_exports")])
def test_http_check_violation_is_a_safe_error_not_a_conflict(logged, caplog, operation, table):
    client, service = logged
    if operation == "IMPORT_COMMIT":
        path, data = excel.COMMIT, excel.issue(client)
    elif operation == "RECEIVE":
        key = service.register("CLO", "T-9811", "합성제약", excel.DAY)
        path, data = f"/ledger/cases/{key}/receive", dict(result_notation="+")
    elif operation == "EXPORT":
        service.register("BIOPSY", "T-9811", "합성제약", excel.DAY, procedure_type="stomach", specimen_count="1")
        page = client.get("/ledger/excel").text
        request_id = re.search(r'action="/ledger/export"[^>]*>\s*<input [^>]*name="request_id" value="([^"]+)"', page)[1]
        path, data = "/ledger/export", dict(ledger="tissue", request_id=request_id)
    else:
        path, data = intake.REGISTER, {**intake.intake(client, "CLO", "T-9811"), "patient_name": "합성제약"}
    data["csrf_token"] = auth.csrf(client)
    before = rows(service)
    caplog.clear()
    with check(service.engine, table):
        failed = client.post(path, data=data, follow_redirects=False)
    assert failed.status_code == 500 and failed.headers["cache-control"] == "no-store"
    assert "이번 제출은 저장되지 않았습니다" in failed.text and "재전송 중지" in failed.text
    assert not any(word in failed.text for word in ("다시 입력", "이미 있는 번호", "이미 처리한", "<form", "23514",
                                                    "synthetic_check", "T-9811", "합성제약"))
    [line] = [r.getMessage() for r in caplog.records if r.name == "app.kernel.diagnostics"]
    number = re.search(r"오류번호 <strong>([a-f0-9]{24})</strong>", failed.text)[1]
    assert line.split()[1:] == [operation, "IntegrityError", "23514", number]
    assert rows(service) == before
    # 장애가 사라진 뒤 직원이 다시 낸 정상 요청은 그대로 처리된다.
    assert client.post(path, data=data, follow_redirects=False).status_code in (200, 303)


def test_http_unique_race_keeps_the_existing_conflict(logged, caplog):
    client, service = logged
    key = service.register("CLO", "T-9812", "합성경합", excel.DAY)
    path = f"/ledger/cases/{key}/receive"
    data = dict(report_ref="T9709812", result_notation="+", csrf_token=auth.csrf(client))
    before = rows(service)
    with ThreadPoolExecutor(1) as pool, service.engine.connect() as watch:
        with service.engine.begin() as gate:
            gate.exec_driver_sql("""INSERT INTO exams(id,patient_id,kind,exam_date,report_ref,source,version,created_at,
                updated_at) SELECT gen_random_uuid(),patient_id,kind,exam_date,'T9709812',source,0,now(),now() FROM exams""")
            job = pool.submit(client.post, path, data=data, follow_redirects=False)
            deadline = time.monotonic() + 10
            while not watch.exec_driver_sql("SELECT EXISTS(SELECT 1 FROM pg_locks WHERE locktype='transactionid' "
                                            "AND NOT granted)").scalar_one():
                assert not job.done() and time.monotonic() < deadline
                time.sleep(0.01)
        refused = job.result(timeout=10)
    assert refused.status_code == 409 and "먼저 바뀌었거나 이미 있는 번호" in refused.text
    assert refused.headers["cache-control"] == "no-store" and "T9709812" not in refused.text + caplog.text
    with service.engine.begin() as db:
        assert db.exec_driver_sql("DELETE FROM exams WHERE report_ref='T9709812'").rowcount == 1
    assert rows(service) == before
