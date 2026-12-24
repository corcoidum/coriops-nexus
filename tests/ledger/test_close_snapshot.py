"""마감 시점과 변경·감사의 커밋 순서를 실제 두 직원 요청에서 대조한다."""

from concurrent.futures import ThreadPoolExecutor
from threading import Event
from uuid import UUID

import pytest

from app.kernel.access_log import LOCK_KEY
from app.kernel.database import transaction
from race_support import change, pause_call
import test_auth_access_log as auth
from test_corrections import form
from test_intake_handoff import HANDOFF, handoff
from test_excel_safety import DAY, wait_for_lock
from test_intake_handoff import send


CLOSE = "/ledger/closing"


def check_snapshots(pair, pages, charts):
    # 조회 결과를 키로만 사용한다. 발급 기록과 감사 각각의 전체 집합을 독립 조회한다.
    assert all(p.status_code == 200 for p in pages)
    expected = {str(p.context["key"]): p.context["rows"] for p in pages}
    with pair.reader.connect() as db:
        saved = db.exec_driver_sql("""
            SELECT request_id::text, actor_id, phase, targets FROM form_events WHERE operation='CLOSE_CHECK'
        """).all()
        logs = db.exec_driver_sql("""
            SELECT outcome, actor_id, action, subject_ref FROM access_logs WHERE target_type='closing'
        """).all()
    assert len(expected) == len(pages) == len(saved)
    assert all(r.actor_id == pair.a.actor and r.phase == "SNAPSHOT" for r in saved)
    assert {r.request_id: r.targets["rows"] for r in saved} == expected
    assert len(logs) == len(pages) * len(charts)
    assert {(r.outcome, r.actor_id, r.action, r.subject_ref) for r in logs} == {
        (key, pair.a.actor, "LIST", chart) for key in expected for chart in charts}


def test_real_audit_commit_ahead_of_closing(pair):
    a, b = pair.a, pair.b
    key = a.service.register("CLO", "T-9031", "합성감사", DAY)
    pages = []
    with ThreadPoolExecutor(1) as pool:
        for _ in range(5):
            # 먼저 잠금을 잡은 직원의 실제 감사 한 행이 COMMIT되기 전에 마감을 시작한다.
            with transaction(b.engine) as gate:
                b.client.app.state.access_log.record(actor_id=b.actor, actor_label="secondshift",
                    client_ip="local", action="LIST", target_type="ledger_list", subjects=["T-9031"])
                job = pool.submit(a.client.get, CLOSE)
                wait_for_lock(gate, LOCK_KEY, job)
            pages.append(job.result(timeout=10))
    assert [p.status_code for p in pages] == [200] * 5
    assert all(p.context["rows"][0]["key"] == str(key) for p in pages)
    check_snapshots(pair, pages, {"T-9031"})


def test_busy_closing_keeps_every_chart_and_audit(pair):
    charts = {f"T-{i:05d}" for i in range(2000)}
    with pair.a.engine.begin() as db:
        db.exec_driver_sql("""
            INSERT INTO patients SELECT gen_random_uuid(), 'T-'||lpad(i::text,5,'0'), '합성마감', now(), now()
            FROM generate_series(0,1999) i
        """)
        db.exec_driver_sql("""
            INSERT INTO exams(id, patient_id, kind, exam_date, source, version, created_at, updated_at)
            SELECT gen_random_uuid(), id, 'STOOL', '2026-11-05', 'SEED', 0, now(), now() FROM patients
        """)
        db.exec_driver_sql("""
            INSERT INTO specimens(id, exam_id, site, registered_by, handed_by, received_by, created_at, updated_at)
            SELECT gen_random_uuid(), id, '', '', '', '', now(), now() FROM exams
        """)
    with pair.reader.connect() as db:
        keys = set(db.exec_driver_sql("SELECT id::text FROM exams").scalars())
    assert len(keys) == 2000
    stop, started = Event(), Event()

    def browse():
        n = 0
        while not stop.is_set():
            assert pair.b.client.get("/clo").status_code == 200
            n += 1
            started.set()
            stop.wait(.1)
        return n

    with ThreadPoolExecutor(1) as pool:
        job = pool.submit(browse)
        try:
            assert started.wait(10)
            pages = [pair.a.client.get(CLOSE) for _ in range(25)]
        finally:
            stop.set()
        assert job.result(timeout=15) > 1
    assert [p.status_code for p in pages] == [200] * 25
    for page in pages:
        rows = page.context["rows"]
        assert len(rows) == len(keys) and {r["key"] for r in rows} == keys
        assert all(r["kind"] == "STOOL" and not r["flags"] and r["version"] == 0 for r in rows)
    check_snapshots(pair, pages, charts)


@pytest.mark.parametrize("timing", ["insert", "commit"])
def test_closing_failure_remains_atomic(pair, caplog, timing):
    from test_close_reprint import test_closing_audit_and_evidence_rollback_together

    test_closing_audit_and_evidence_rollback_together((pair.a.client, pair.a.service), caplog, timing)


@pytest.mark.parametrize("commit", [False, True])
@pytest.mark.parametrize("action", ["mark", "report"])
def test_four_ledgers_keep_one_snapshot_during_changes(pair, commit, action):
    a, b = pair.a, pair.b
    biopsy = a.service.register("BIOPSY", "T-9121", "합성조직", DAY, procedure_type="colon", specimen_count="2")
    clo = a.service.register("CLO", "T-9122", "합성검사", DAY)
    stool = a.service.register("STOOL", "T-9123", "합성분변", DAY)
    lab = UUID("00000000-0000-4000-8000-000000001101")
    token = auth.csrf(b.client)
    assert auth.lab_intake(b.client, token, intake_id=str(lab), report_ref="TEST-LAB-0101").status_code == 303
    assert auth.lab_result(b.client, token, lab).status_code == 303
    case = f"/lab/cases/{lab}/"
    mark = dict(version=2, critical_items="AST")
    if action == "report":
        assert send(b.client, case + "mark-critical", mark).status_code == 303
    old = {str(biopsy): ("BIOPSY", 0, []), str(clo): ("CLO", 0, []), str(stool): ("STOOL", 0, []),
           str(lab): ("lab", 2, []) if action == "mark" else ("lab", 3, ["CRITICAL"])}
    new = {str(biopsy): ("BIOPSY", 1, []), str(clo): ("CLO", 1, []), str(stool): ("STOOL", 1, ["CORRECTION"]),
           str(lab): ("lab", 3, ["CRITICAL"]) if action == "mark" else ("lab", 4, [])}
    correction = f"/corrections/exam/{stool}"
    operations = [(HANDOFF, handoff(b.client), "ledger_handoff"),
                  (f"/ledger/cases/{clo}/receive", dict(result_notation="+"), "ledger_result"),
                  (correction, form(b.client, correction), "correction_correct"),
                  (case + action + "-critical", mark if action == "mark" else dict(version=3, reported_items="AST"),
                   "lab_critical_" + action)]
    # 세 검사 장부를 읽은 뒤, 같은 혈액 회차를 읽기 전에 다른 앱이 작업을 끝낸다.
    with ThreadPoolExecutor(1) as pool:
        with pause_call(a.client.app.state.corrections.lab, "cases") as waiting:
            job = pool.submit(a.client.get, CLOSE)
            assert waiting.wait(10)
            for path, fields, target in operations:
                change(b, path, fields, target, commit)
        before = job.result(timeout=10)
    assert before.status_code == 200
    after = a.client.get(f"{CLOSE}?prior={before.context['key']}")
    assert after.status_code == 200
    assert after.context["before"].targets["rows"] == before.context["rows"]
    for page, expected in ((before, old), (after, new if commit else old)):
        rows = page.context["rows"]
        assert len(rows) == 4
        assert {r["key"]: (r["kind"], r["version"], r["flags"]) for r in rows} == expected
    check_snapshots(pair, [before, after], {"T-9121", "T-9122", "T-9123", "T-L0101"})
    with pair.reader.connect() as db:
        versions = dict(db.exec_driver_sql("SELECT id::text,version FROM exams UNION ALL "
                                           "SELECT id::text,version FROM lab_cases").all())
        assert versions == {k: v[1] for k, v in (new if commit else old).items()}
        assert db.exec_driver_sql("SELECT exam_id FROM correction_events").scalars().all() == ([stool] if commit else [])
        assert db.exec_driver_sql("SELECT exam_id FROM exam_results").scalars().all() == ([clo] if commit else [])
        assert db.exec_driver_sql("SELECT exam_id FROM specimens WHERE handoff_id IS NOT NULL").scalars().all() == (
            [biopsy] if commit else [])
    assert not list(pair.folder.iterdir())
