"""privacy_rehearsal의 별도 합성 클라이언트. 새 클러스터에서만 시험용 트리거를 만든다."""

from contextlib import contextmanager
import json
import os
import re
from uuid import uuid4

import httpx
from sqlalchemy import create_engine

from app.kernel.access_log import AccessLogger
from app.kernel.auth import AuthService
from ledger_helpers import request_fields
from pdf_helpers import pdf_bytes
import test_auth_access_log as auth
import test_corrections as corrections
import test_excel_safety as excel
import test_intake_handoff as intake


ADMIN, NURSE = "probeadmin", "probenurse"
NOTES = ("G23-DONE-합성", "G23-DISMISS-합성")
MARKERS = [ADMIN, NURSE, *NOTES, auth.PASSWORD, "합성대조", "테스트혈액", "T-L0101", "TEST-LAB-0101",
           "합성접수", "합성인계", "합성수령", "PROBE_QUERY", "abcdefabcdef", "합성.xlsx"]
ERRORS = {}


def client():
    return httpx.Client(base_url="http://ledger:8000", headers={"Host": "127.0.0.1"}, trust_env=False, timeout=15)


def sign_in(browser, user):
    result = auth.login(browser, user)
    assert result.status_code == 303 and "secure" in result.headers["set-cookie"].lower()
    # 기존 합성 loopback_client와 같은 방식으로, 시험용 내부망에서 발급받은 쿠키만 전달한다.
    token = result.cookies["coriops_session"]
    browser.headers["Cookie"] = "coriops_session=" + token
    csrf = auth.csrf(browser)
    MARKERS.extend((token, csrf))
    return csrf


def inspect_error(result, stage, state="P0001", saved="NOTHING"):
    assert result.status_code == 500, (stage, result.status_code)
    assert "set-cookie" not in result.headers and "location" not in result.headers
    assert result.headers["cache-control"] == "no-store" and "재조회" in result.text
    assert "자동 재전송" in result.text and "인계" in result.text and "<form" not in result.text
    # 명시적 취소와 결과 불명을 섞지 않는다. 조회 화면은 저장 여부를 말하지 않는다.
    reading = result.request.method == "GET" or result.request.url.path in (
        "/ledger/preview", "/ledger/import/lookup")
    assert ("이번 제출은 저장되지" in result.text or "로그인되지 않았습니다" in result.text) == (
        not reading and saved == "NOTHING"), stage
    assert ("미저장으로 단정할 수 없습니다" in result.text) == (not reading and saved == "UNKNOWN"), stage
    surface = result.text + repr(result.headers)
    assert not any(word in surface for word in MARKERS + [
        "PROBE_DETAIL", "PROBE_FAILURE", "Traceback", "INSERT INTO", "UPDATE ", "P0001", "csrf_token"])
    assert not re.search(r"[a-f0-9]{8}-[a-f0-9-]{27}", surface)
    number = re.search(r"오류번호 <strong>([a-f0-9]{24})</strong>", result.text)[1]
    assert number not in ERRORS and result.text.count(number) == 1  # 복귀 주소에도 쓰지 않는다.
    ERRORS[number] = stage, state


@contextmanager
def fault(owner, table, condition="true", deferred=False, action="fail"):
    # 운영 테이블·권한·로깅 설정은 바꾸지 않는다. 시험용 함수는 상수만 예외로 보낸다.
    timing = "UPDATE" if table == "tasks" else "INSERT"
    trigger = (f"CONSTRAINT TRIGGER probe AFTER {timing} ON {table} DEFERRABLE INITIALLY DEFERRED"
               if deferred else f"TRIGGER probe BEFORE {timing} ON {table}")
    with owner.begin() as db:
        db.exec_driver_sql(f"CREATE {trigger} FOR EACH ROW WHEN ({condition}) EXECUTE FUNCTION probe_{action}()")
    try:
        yield
    finally:
        with owner.begin() as db:
            db.exec_driver_sql(f"DROP TRIGGER probe ON {table}")


def exercise(owner, read):
    def sessions():
        return read("SELECT id,staff_id,token_hash,revoked_at,expires_at > now() FROM auth_sessions ORDER BY id")

    def history():
        return read("SELECT * FROM access_logs ORDER BY sequence_no")

    def business():
        return [read(f"SELECT to_jsonb(t) FROM {table} t ORDER BY id") for table in (
            "patients", "lab_cases", "exams", "specimens", "tasks", "rule_runs", "ledger_handoffs",
            "correction_events", "ledger_exports", "ledger_import_batches")] + [
            read("SELECT * FROM form_events WHERE phase IN ('DONE','SNAPSHOT') ORDER BY id"), history()]

    def fail(stage, invoke, target="", *, table="access_logs", condition="", deferred=False, action="fail",
             state="P0001", saved="NOTHING"):
        before = business()
        with fault(owner, table, condition or f"NEW.target_type='{target}'", deferred, action):
            inspect_error(invoke(), stage, state, saved)
        changed = [i for i, (x, y) in enumerate(zip(before, business())) if x != y]
        assert not changed, (stage, changed)

    with client() as a, client() as nurse:
        token = sign_in(a, ADMIN)
        assert len(sessions()) == len(history()) == 1
        login_row = "NEW.action='LOGIN'"
        for stage, options in (
            ("LOGIN_AUDIT", dict(condition=login_row)),
            ("LOGIN_COMMIT", dict(condition=login_row, deferred=True)),
            ("LOGIN_AUDIT", dict(condition=login_row, action="skip", state="-")),
            ("LOGIN", dict(table="auth_sessions", condition="true", action="skip", state="-")),
            # 서버 쪽에서는 취소되지만 앱은 COMMIT 결과를 받지 못한다.
            ("LOGIN_COMMIT", dict(condition=login_row, deferred=True, action="kill", state="57P01", saved="UNKNOWN")),
        ):
            prior = sessions(), history()
            with client() as fresh:
                fail(stage, lambda: auth.login(fresh, ADMIN), **options)
                assert not fresh.cookies
            assert (sessions(), history()) == prior and auth.csrf(a) == token
            with client() as recovered:
                csrf = sign_in(recovered, ADMIN)
                assert sum(r[3] is None and r[4] for r in sessions()) == 2
                assert recovered.post("/logout", data={"csrf_token": csrf}).status_code == 303
                assert recovered.get("/tasks").status_code == 303
                assert sum(r[3] is None and r[4] for r in sessions()) == 1
                assert [r.action for r in history()[-2:]] == ["LOGIN", "LOGOUT"]
                assert auth.csrf(a) == token

        sign_in(nurse, NURSE)
        assert a.get("/dashboard").status_code == 200  # 최초 전체 규칙 실행을 먼저 확정한다.
        fail("RECALLS", lambda: a.get("/recalls?kind=ALL"), "recall_list")
        fail("LAB_DASHBOARD", lambda: a.get("/lab?new=1"), table="form_events", condition="NEW.operation='LAB'")
        fail("DASHBOARD", lambda: a.get("/dashboard?new=1"), table="form_events", condition="NEW.operation='BIOPSY'")
        for kind, chart, target in (("STOOL", "T-8711", "patients"), ("BIOPSY", "T-8712", "exams"),
                                    ("CLO", "T-8713", "specimens")):
            MARKERS.append(chart)
            data = intake.intake(a, kind, chart)
            fail("REGISTER", lambda: intake.send(a, intake.REGISTER, data), table=target, condition="true")
            assert intake.send(a, intake.REGISTER, data).status_code == 303
        assert read("SELECT p.chart_no,e.kind FROM patients p JOIN exams e ON p.id=e.patient_id ORDER BY 1") == [
            ("T-8711", "STOOL"), ("T-8712", "BIOPSY"), ("T-8713", "CLO")]
        for path, stage in (("/dashboard?q=PROBE_QUERY", "DASHBOARD"), ("/clo", "CLO"), ("/fobt", "FOBT")):
            fail(stage, lambda: a.get(path), "ledger_list")
        close = "/ledger/closing?start=2026-11-05&end=2026-11-05"
        evidence = """SELECT (SELECT count(*) FROM form_events WHERE operation='CLOSE_CHECK'),
            (SELECT count(*) FROM access_logs WHERE target_type='closing'),
            (SELECT count(DISTINCT outcome) FROM access_logs l JOIN form_events f ON f.request_id::text=l.outcome
             WHERE l.target_type='closing' AND f.operation='CLOSE_CHECK')"""
        for options in (dict(target="closing"), dict(target="closing", deferred=True),
                        # G22: 근거나 감사 INSERT가 오류 없이 생략돼도 다른 한쪽만 남지 않는다.
                        dict(target="closing", action="skip", state="-"),
                        dict(table="form_events", condition="NEW.operation='CLOSE_CHECK'", action="skip", state="-")):
            fail("CLOSE_CHECK", lambda: a.get(close), **options)
            assert read(evidence) == [(0, 0, 0)]
        assert a.get(close).status_code == 200
        assert read(evidence) == [(1, 3, 1)]  # 합성 접수 세 건의 정보주체마다 감사 한 행
        fail("EXCEL_PAGE", lambda: a.get("/ledger/excel"), table="form_events", condition="true")
        page = a.get("/ledger/excel")
        assert page.status_code == 200 and "저장용 가져오기 중지" in page.text
        assert excel.upload(a).status_code == 403
        assert a.post(excel.COMMIT, data={"csrf_token": token, "token": "blocked"}).status_code == 403
        fail("INSPECT_EXCEL", lambda: excel.upload(a, path="/ledger/preview"), "excel_inspect")
        fail("LOOKUP_IMPORT", lambda: a.post("/ledger/import/lookup", data={
            "reference": "abcdefabcdef", "csrf_token": token}), "import_lookup")
        match = re.search(r'action="/ledger/export"[^>]*>\s*<input [^>]*name="request_id" value="([^"]+)"', page.text)
        assert match
        fail("EXPORT", lambda: intake.send(a, "/ledger/export", dict(ledger="tissue", request_id=match[1])),
             "excel_export")

        tasks = read("SELECT id FROM tasks WHERE assignee_role='ADMIN' AND status='OPEN' ORDER BY id")
        assert len(tasks) == 2
        for (key,), status, note in zip(tasks, ("DONE", "DISMISSED"), NOTES):
            path = f"/tasks/{key}/close"
            data = dict(csrf_token=token, status=status, note=note)
            before = business()
            rejected = a.post(path, data={**data, "note": note + "\x00"})
            assert rejected.status_code == 422 and note not in rejected.text and business() == before
            fail("CLOSE", lambda: a.post(path, data=data), table="tasks", condition="true")
            assert a.post(path, data=data).status_code == 303
        assert read("SELECT status,resolution_note FROM tasks WHERE resolved_by='probeadmin' ORDER BY id") == [
            ("DONE", NOTES[0]), ("DISMISSED", NOTES[1])]
        assert len(read("SELECT id FROM access_logs WHERE target_type='task_close' AND outcome='OK'")) == 2
        for staff in (a, nurse):
            result = staff.get("/tasks?bucket=done&scope=all")
            assert result.status_code == 200 and "G23-" not in result.text

        handoff = intake.handoff(a)
        fail("HANDOFF", lambda: intake.send(a, intake.HANDOFF, handoff), "ledger_handoff")
        exam = read("SELECT id FROM exams WHERE kind='CLO'")[0][0]
        path = f"/corrections/exam/{exam}"
        data = corrections.form(a, path)
        fail("SUBMIT", lambda: intake.send(a, path, data), "correction_correct", deferred=True)

        lab_id = uuid4()
        auth.source_order(owner, lab_id)
        fields = dict(intake_id=str(lab_id), report_ref="TEST-LAB-0101", **request_fields(a, "/lab/cases"))
        fail("REGISTER", lambda: auth.lab_intake(a, token, **fields), table="lab_cases", condition="true")
        assert auth.lab_intake(a, token, **fields).status_code == 303
        assert read("SELECT id,version FROM lab_cases") == [(lab_id, 1)]
        fail("LAB_DASHBOARD", lambda: a.get("/lab"), "lab_list")
        path = f"/lab/cases/{lab_id}/"
        fail("ENTER_RESULT", lambda: auth.lab_result(a, token, lab_id), "lab_result")
        assert auth.lab_result(a, token, lab_id, item_name=["AST", "Hb"], item_flag=["H", "L"],
                               item_value=["52", "8"]).status_code == 303
        mark = dict(version=2, no_critical="1")
        assert intake.send(nurse, path + "mark-critical", mark).status_code == 403
        fail("MARK_CRITICAL", lambda: intake.send(nurse, path + "mark-critical", mark),
             condition="NEW.action='DENIED'")
        assert intake.send(a, path + "mark-critical", mark).status_code == 303
        fail("CHECK", lambda: intake.send(a, path + "check", dict(version=3)), "lab_check")
        fail("MARK_CRITICAL", lambda: intake.send(a, path + "mark-critical",
             dict(version=3, critical_items=["AST"])), "lab_review_start", deferred=True)
        assert read("SELECT version,checked_at FROM lab_cases") == [(3, None)]

        # 성공 감사가 오류 없이 생략되면 업무도 취소한다. 확정된 뒤의 재전송은 저장 없이 원장부로 돌려보낸다.
        def resent(result, status, guide, back):
            assert result.status_code == status and result.headers["cache-control"] == "no-store"
            assert guide in result.text and f'href="{back}"' in result.text and "<form" not in result.text
            assert not any(word in result.text for word in MARKERS)

        exam, = read("SELECT id FROM exams WHERE kind='STOOL'")[0]
        assert intake.send(a, f"/ledger/cases/{exam}/receive", dict(result_notation="Negative 1")).status_code == 303
        MARKERS.append("합성일괄지시")
        form = dict(entry_ids=[str(exam)], reason="합성일괄지시", ledger="fobt")
        fail("BULK_DECIDE", lambda: intake.send(a, "/ledger/bulk-decide", form), "ledger_decision_bulk",
             action="skip", state="-")
        assert intake.send(a, "/ledger/bulk-decide", form).status_code == 303
        before = business()
        resent(intake.send(a, "/ledger/bulk-decide", form), 400, "모두 재조회하세요", "/fobt?stage=ALL")
        assert business() == before

        MARKERS.extend(("T-PDF0001", "테스트PDF", "TEST-PDF-0001"))
        case, kinds = uuid4(), ("일반검진6종", "추가b형간염", "추가c형간염")
        auth.source_order(owner, case, "TEST-PDF-0001", chart="T-PDF0001", name="테스트PDF", kinds=kinds)
        assert auth.lab_intake(a, token, intake_id=str(case), report_ref="TEST-PDF-0001", chart_no="T-PDF0001",
                               patient_name="테스트PDF", exam_kinds=list(kinds),
                               **request_fields(a, "/lab/cases")).status_code == 303
        page = a.post(f"/lab/pdf/preview/{case}", data=dict(csrf_token=token),
                      files={"file": ("합성.pdf", pdf_bytes())}).headers["location"]
        MARKERS.append(page.rsplit("/", 1)[1])
        path = page.replace("/preview/", "/commit/")
        fail("COMMIT", lambda: intake.send(a, path, dict(acknowledged="1")), "lab_pdf_commit", action="skip", state="-")
        assert intake.send(a, path, dict(acknowledged="1")).status_code == 303
        assert read("""SELECT (SELECT count(*) FROM doctor_reviews), (SELECT count(*) FROM lab_cases WHERE result_received
            AND report_ref='TEST-PDF-0001'), (SELECT count(*) FROM access_logs WHERE target_type='ledger_decision_bulk'),
            (SELECT count(*) FROM access_logs WHERE target_type='lab_pdf_commit')""") == [(1, 1, 1, 1)]
        with client() as other:
            sign_in(other, ADMIN)
            before = business()
            for browser in (a, other):  # 확정에 쓴 세션과 다른 세션 모두 회차를 알리지 않는다.
                resent(intake.send(browser, path, dict(acknowledged="1")), 404, "같은 회차를 재조회하세요", "/lab")
            assert business() == before
            # 다시 로그인한 옛 탭은 이전 세션의 폼 확인값을 보낸다. 거부는 유지하고 해당 장부로 돌려보낸다.
            for target, data, guide, back in (
                    ("/ledger/bulk-decide", form, "선택했던 건을 모두 재조회하세요", "/fobt?stage=ALL"),
                    ("/ledger/bulk-decide", dict(form, ledger="tissue"), "선택했던 건을", "/dashboard?stage=ALL"),
                    (path, dict(acknowledged="1"), "같은 회차를 재조회하세요", "/lab")):
                resent(other.post(target, data=dict(data, csrf_token=token)), 403, guide, back)
                assert other.get(back).status_code == 200
            assert [r.outcome for r in history() if r.action in ("UPDATE", "IMPORT")] == [
                r.outcome for r in before[-1] if r.action in ("UPDATE", "IMPORT")]
        before, denied = business(), sum(r.action == "DENIED" for r in history())
        resent(intake.send(nurse, "/ledger/bulk-decide", form), 403, "선택했던 건을 모두 재조회하세요", "/fobt?stage=ALL")
        resent(intake.send(nurse, path, dict(acknowledged="1")), 403, "같은 회차를 재조회하세요", "/lab")
        assert business()[:-1] == before[:-1] and history()[:-2] == before[-1]
        assert sum(r.action == "DENIED" for r in history()) == denied + 2

        # 일반 규칙 실패는 업무를 막지 않는다. 접수·감사는 남고 서버에는 예외 종류만 기록된다.
        MARKERS.append("T-8714")
        data, logged = intake.intake(a, "CLO", "T-8714"), len(history())
        with fault(owner, "rule_runs", "NEW.status <> 'FAILED'"):
            assert intake.send(a, intake.REGISTER, data).status_code == 303
        assert read("SELECT count(*) FROM patients WHERE chart_no='T-8714'") == [(1,)]
        assert read("SELECT error_code FROM rule_runs WHERE status='FAILED'") == [("ProgrammingError",)]
        assert len(history()) == logged + 1


def main():
    if (not re.fullmatch("nx-close-[a-f0-9]{12}", os.getenv("SYNTHETIC_PROBE", ""))
            or [os.getenv(k) for k in ("PGHOST", "PGDATABASE", "PGUSER")] != ["db", "rehearsal", "rehearsal"]):
        raise RuntimeError("SYNTHETIC_STACK_REQUIRED")
    owner = create_engine("postgresql+psycopg://", hide_parameters=True)
    app = create_engine("postgresql+psycopg://", connect_args=dict(
        user="nexus_app", password=os.environ["CORIOPS_APP_PASSWORD"]), hide_parameters=True)
    reader = create_engine("postgresql+psycopg://", connect_args=dict(
        user="nexus_backup", password=os.environ["CORIOPS_BACKUP_PASSWORD"],
        options="-c default_transaction_read_only=on"), hide_parameters=True)

    def read(sql):
        with reader.connect() as db:
            return db.exec_driver_sql(sql).all()

    assert read("""SELECT current_user,current_setting('transaction_read_only'),
        current_setting('server_version_num')::int/10000,(SELECT count(*) FROM staff),
        (SELECT count(*) FROM access_logs),(SELECT count(*) FROM patients)""") == [("nexus_backup", "on", 16, 0, 0, 0)]
    with owner.begin() as db:
        db.exec_driver_sql("""CREATE FUNCTION probe_fail() RETURNS trigger LANGUAGE plpgsql AS $$
            BEGIN RAISE EXCEPTION 'PROBE_FAILURE' USING DETAIL='PROBE_DETAIL'; END; $$""")
        db.exec_driver_sql("""CREATE FUNCTION probe_skip() RETURNS trigger LANGUAGE plpgsql AS $$
            BEGIN RETURN NULL; END; $$""")
        db.exec_driver_sql("""CREATE FUNCTION probe_kill() RETURNS trigger LANGUAGE plpgsql AS $$
            BEGIN PERFORM pg_terminate_backend(pg_backend_pid()); PERFORM pg_sleep(1); RETURN NEW; END; $$""")
    account = AuthService(app)
    auth.make_staff(account, ADMIN, ["ADMIN"])
    auth.make_staff(account, NURSE, ["NURSE"])
    exercise(owner, read)
    assert AccessLogger(reader).verify()["ok"]
    print(json.dumps({"errors": ERRORS, "markers": MARKERS}))


if __name__ == "__main__":
    main()
