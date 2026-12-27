"""constraint_rehearsal의 별도 합성 클라이언트. 고정 문구 트리거 없이 실제 PostgreSQL 제약 오류만 일으킨다."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import json
import os
import re
import sys
import time
import traceback
from uuid import uuid4

from sqlalchemy import create_engine
from sqlalchemy.exc import DBAPIError

from app.kernel.access_log import AccessLogger
from app.kernel.auth import AuthService
from ledger_helpers import request_fields
from scripts.privacy_probe import ADMIN, ERRORS, MARKERS, NURSE, client, inspect_error, sign_in
import test_auth_access_log as auth
import test_intake_handoff as intake


# 경우마다 값을 달리해 DB 로그의 어느 줄이 어느 경우인지 구분한다. 결과로는 유무와 건수만 출력한다.
CASES = []
NAMES = ("probe_check", "uq_exams_report_ref", "uq_lab_report_ref", "staff_username_key", "23505", "23514")


def record(name, path, place, **values):
    """place는 DB 로그에서 값이 남을 것으로 미리 정한 줄이다. 예상 밖의 줄에 있으면 대조에서 실패한다."""
    MARKERS.extend(values.values())
    CASES.append(dict(name=name, path=path, place=place, values=values))


def exercise(owner, app, read):
    tables = [t for t, in read("""SELECT tablename FROM pg_tables WHERE schemaname='public'
        AND tablename NOT IN ('auth_sessions', 'alembic_version') ORDER BY 1""")]

    def saved():
        # 세션의 마지막 사용 시각 외에는 업무·폼·감사 전체 행이 같아야 한다.
        return {t: sorted(json.dumps(r[0], sort_keys=True) for r in read(f"SELECT to_jsonb(t) FROM {t} t"))
                for t in tables}

    def unchanged(before):
        after = saved()
        assert not [t for t in tables if after[t] != before[t]]

    def one(sql, expected=1):
        assert read(sql) == [(expected,)]

    @contextmanager
    def check(table, condition):
        # 앱 입력으로 닿는 CHECK가 없어 일회용 DB에만 더한다. 오류와 DETAIL은 PostgreSQL이 직접 만든다.
        with owner.begin() as db:
            db.exec_driver_sql(f"ALTER TABLE {table} ADD CONSTRAINT probe_check CHECK ({condition}) NOT VALID")
        try:
            yield
        finally:
            with owner.begin() as db:
                db.exec_driver_sql(f"ALTER TABLE {table} DROP CONSTRAINT probe_check")

    def violates(stage, table, condition, invoke):
        before = saved()
        with check(table, condition):
            result = invoke()
        inspect_error(result, stage, "23514")
        assert not any(word in result.text for word in (*NAMES, "다시 입력", "이미 있는 번호"))
        unchanged(before)

    def race(statement, cleanup, invoke):
        """다른 연결이 같은 키를 먼저 쥔 상태에서 앱이 실제로 기다린 뒤 충돌하게 한다."""
        before = saved()
        with ThreadPoolExecutor(1) as pool, owner.connect() as gate, owner.connect() as watch:
            with gate.begin():
                gate.exec_driver_sql(statement)
                job = pool.submit(invoke)
                deadline = time.monotonic() + 10
                while not watch.exec_driver_sql("""SELECT EXISTS(SELECT 1 FROM pg_stat_activity
                        WHERE usename='nexus_app' AND wait_event_type='Lock')""").scalar_one():
                    assert not job.done() and time.monotonic() < deadline
                    time.sleep(0.01)
            result = job.result(timeout=15)
        with owner.begin() as db:
            assert db.exec_driver_sql(cleanup).rowcount == 1
        unchanged(before)
        return result

    def conflict(result):
        assert result.status_code == 409 and result.headers["cache-control"] == "no-store"
        assert not any(word in result.text for word in (*NAMES, *MARKERS)) and "오류번호" not in result.text

    with client() as a:
        token = sign_in(a, ADMIN)
        assert a.get("/dashboard").status_code == 200

        # 장부 접수 CHECK(H1): 충돌로 안내하지 않고 공통 오류로 보낸다.
        chart, name = "T-8801", "합성제약접수"
        record("장부 접수 CHECK", "HTTP", "DETAIL", 차트번호=chart, 성명=name)
        data = {**intake.intake(a, "BIOPSY", chart), "patient_name": name}
        violates("REGISTER", "patients", "false", lambda: intake.send(a, intake.REGISTER, data))
        one(f"SELECT count(*) FROM patients WHERE chart_no='{chart}'", 0)
        assert intake.send(a, intake.REGISTER, data).status_code == 303
        one(f"SELECT count(*) FROM patients WHERE chart_no='{chart}'")
        one("SELECT count(*) FROM access_logs WHERE target_type='ledger_entry' AND outcome='OK'")

        # 장부 결과 CHECK와 접수번호 고유키 경합.
        assert intake.send(a, intake.HANDOFF, intake.handoff(a)).status_code == 303
        (exam, patient), = read("SELECT id,patient_id FROM exams")

        def receive(ref):
            return intake.send(a, f"/ledger/cases/{exam}/receive",
                               dict(report_ref=ref, result_notation="H#1", site_summary="합성 위치"))

        record("장부 결과 CHECK", "HTTP", "DETAIL", 접수번호="T9708802")
        violates("RECEIVE", "exams", "report_ref IS NULL", lambda: receive("T9708802"))
        ref = "T9708803"
        record("장부 접수번호 고유키 경합", "HTTP", "DETAIL", 접수번호=ref)
        conflict(race(f"""INSERT INTO exams(id,patient_id,kind,exam_date,report_ref,source,version,created_at,updated_at)
            VALUES (gen_random_uuid(),'{patient}','BIOPSY','2026-11-05','{ref}','MANUAL',0,now(),now())""",
                      f"DELETE FROM exams WHERE report_ref='{ref}'", lambda: receive(ref)))
        one("SELECT count(*) FROM access_logs WHERE target_type='ledger_result'", 0)
        assert receive(ref).status_code == 303
        one(f"SELECT count(*) FROM exams WHERE report_ref='{ref}'")
        one("SELECT count(*) FROM access_logs WHERE target_type='ledger_result' AND outcome='OK'")

        # 혈액: 원의뢰 없이 번호를 점유한 예전 접수를 흉내 낸다.
        ref, first, second = "TEST-LAB-8804", uuid4(), uuid4()
        auth.source_order(owner, first, "TEST-LAB-0001")
        assert auth.lab_intake(a, token, intake_id=str(first), report_ref="TEST-LAB-0001",
                               **request_fields(a, "/lab/cases")).status_code == 303
        with owner.begin() as db:
            db.exec_driver_sql("UPDATE lab_cases SET report_ref=%s WHERE id=%s", (ref, first))
        auth.source_order(owner, second, ref, chart="T-8805")  # 같은 환자의 중복 확인 화면을 거치지 않게 한다.
        fields = dict(intake_id=str(second), chart_no="T-8805", report_ref=ref, **request_fields(a, "/lab/cases"))
        record("혈액 접수번호 고유키 중복", "HTTP", "DETAIL", 접수번호=ref)
        before = saved()
        conflict(auth.lab_intake(a, token, **fields))
        unchanged(before)

        # G23: 실패 때 사유는 어디에도 저장되지 않고, 정상 처리 때 DB 원문과 성공 감사가 한 건씩이다.
        assert intake.send(a, intake.REGISTER, intake.intake(a, "CLO", "T-8808")).status_code == 303
        note = "G23-CHECK-합성"
        record("할 일 사유 CHECK(G23)", "HTTP", "DETAIL", 사유=note, 직원=ADMIN)
        (task,), *_ = read("SELECT id FROM tasks WHERE assignee_role='ADMIN' AND status='OPEN' ORDER BY id")
        data = dict(csrf_token=token, status="DONE", note=note)
        violates("CLOSE", "tasks", "resolution_note = ''", lambda: a.post(f"/tasks/{task}/close", data=data))
        assert read(f"SELECT status,resolution_note FROM tasks WHERE id='{task}'") == [("OPEN", "")]
        one("SELECT count(*) FROM access_logs WHERE target_type='task_close'", 0)
        assert a.post(f"/tasks/{task}/close", data=data).status_code == 303
        one(f"SELECT count(*) FROM tasks WHERE status='DONE' AND resolution_note='{note}'")
        one("SELECT count(*) FROM access_logs WHERE target_type='task_close' AND outcome='OK'")

        # 직원 정보: 아이디 동시 생성은 기존처럼 500이다. 로그인 실패 횟수 갱신은 직원 행 전체가 대상이다.
        user = "raceprobe"
        record("직원 아이디 고유키 경합", "HTTP", "DETAIL", 아이디=user)
        inspect_error(race(f"""INSERT INTO staff(id,username,display_name,password_hash,active,must_change_password,
                failed_login_count,created_at,updated_at)
            VALUES (gen_random_uuid(),'{user}','합성경합','-',false,true,0,now(),now())""",
                           f"DELETE FROM staff WHERE username='{user}'",
                           lambda: a.post("/admin/staff", data=dict(
                               csrf_token=token, username=user, display_name="합성생성", roles=["NURSE"],
                               password=auth.PASSWORD + "-2", reason="합성 시험"))), "CREATE_STAFF", "23505")
        (digest,), = read(f"SELECT password_hash FROM staff WHERE username='{NURSE}'")
        record("직원 행 CHECK(로그인 실패)", "HTTP", "DETAIL", 아이디=NURSE, 암호해시앞부분=digest[:12])
        with client() as other:
            violates("LOGIN", "staff", "failed_login_count = 0",
                     lambda: auth.login(other, NURSE, "틀린-비밀번호-0000"))
            assert not other.cookies

    # 앱 화면에서는 닿는 경로를 찾지 못한 오류다. 앱 계정의 직접 SQL로 DB 로그의 모양만 확인한다.
    insert = "INSERT INTO patients(id,chart_no,name,created_at,updated_at) VALUES (gen_random_uuid(),%s,%s,now(),now())"
    before, missing = saved(), str(uuid4())
    for title, state, place, values, sql, parameters in (
        ("차트번호 고유키", "23505", "DETAIL", dict(차트번호="T-8801"), insert, ("T-8801", "합성직접")),
        ("NOT NULL", "23502", "DETAIL", dict(차트번호="T-8806"), insert, ("T-8806", None)),
        ("외래키", "23503", "DETAIL", dict(UUID=missing),
         "INSERT INTO staff_roles(id,staff_id,role,created_at,updated_at) VALUES (gen_random_uuid(),%s,'NURSE',now(),now())",
         (missing,)),
        ("형 변환", "22P02", "ERROR", dict(입력값="T-8807"), "SELECT id FROM patients WHERE id=CAST(%s::text AS uuid)",
         ("T-8807",)),
    ):
        record(title, "직접 SQL", place, **values)
        try:
            with app.begin() as db:
                db.exec_driver_sql(sql, parameters)
        except DBAPIError as error:
            assert error.orig.sqlstate == state
        else:
            raise AssertionError
    unchanged(before)


def main():
    if (not re.fullmatch("nx-close-[a-f0-9]{12}", os.getenv("SYNTHETIC_PROBE", ""))
            or [os.getenv(k) for k in ("PGHOST", "PGDATABASE", "PGUSER")] != ["db", "rehearsal", "rehearsal"]):
        raise RuntimeError("SYNTHETIC_STACK_REQUIRED")

    def engine(user, variable, **options):
        return create_engine("postgresql+psycopg://", hide_parameters=True, connect_args=dict(
            user=user, password=os.environ[variable], **options))

    owner = create_engine("postgresql+psycopg://", hide_parameters=True)
    app = engine("nexus_app", "CORIOPS_APP_PASSWORD")
    reader = engine("nexus_backup", "CORIOPS_BACKUP_PASSWORD", options="-c default_transaction_read_only=on")

    def read(sql):
        with reader.connect() as db:
            return db.exec_driver_sql(sql).all()

    assert read("""SELECT current_user,current_setting('transaction_read_only'),
        current_setting('server_version_num')::int/10000,(SELECT count(*) FROM staff),
        (SELECT count(*) FROM access_logs),(SELECT count(*) FROM patients)""") == [("nexus_backup", "on", 16, 0, 0, 0)]
    with app.connect() as db:
        assert db.exec_driver_sql("""SELECT current_user, (SELECT count(*) FROM pg_tables
            WHERE schemaname='public' AND tableowner=current_user)""").all() == [("nexus_app", 0)]
    account = AuthService(app)
    auth.make_staff(account, ADMIN, ["ADMIN", "PRIVACY_OFFICER"])
    auth.make_staff(account, NURSE, ["NURSE"])
    exercise(owner, app, read)
    assert AccessLogger(reader).verify()["ok"]
    print(json.dumps(dict(errors=ERRORS, cases=CASES)))


if __name__ == "__main__":
    try:
        main()
    except Exception as error:
        # 실제 제약 오류의 예외 문구에는 DETAIL의 값이 있다. CI에는 종류와 위치만 남긴다.
        places = [f"{f.name}:{f.lineno}" for f in traceback.extract_tb(error.__traceback__) if "/scripts/" in f.filename]
        print("CONSTRAINT_PROBE_FAILED", type(error).__name__, *places, file=sys.stderr)
        raise SystemExit(1) from None
