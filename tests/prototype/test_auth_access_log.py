"""로그인·세션·권한·접속기록. 실제 PostgreSQL 16과 Alembic 스키마로 시험한다."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, wait
from contextlib import contextmanager
from dataclasses import replace
from datetime import date, timedelta
from io import BytesIO
from itertools import permutations
import multiprocessing
import re
import os
from pathlib import Path
import signal
from threading import Event
from uuid import UUID, uuid4

from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
from openpyxl import Workbook, load_workbook
import pytest
import time
from sqlalchemy import create_engine, event, inspect, select, text
from sqlalchemy.exc import DBAPIError

from app.kernel.access_log import AccessLogger
from app.kernel.auth import Actor, AuthError, AuthService
from app.kernel.patients import patients
from app.kernel.security_db import access_logs, metadata as kernel_metadata, permission_history, staff
from app.main import create_app
from app.manage import main as manage_main
from app.modules.endoscopy_pathology import ledger, manual_dashboard
from app.modules.endoscopy_pathology.ledger_db import PostgresStore, database_url, exports
from app.modules.endoscopy_pathology.manual_dashboard import ManualDashboardService
from app.modules.screening_lab.dashboard import LabDashboardService
from app.modules.screening_lab.model import LabOrder
from app.modules.screening_lab.store import MemoryLabStore, PostgresLabStore, lab_orders
from ledger_helpers import import_token, request_fields, FixedClock, biopsy_row, period_book, workbook_bytes

ROOT = Path(__file__).resolve().parents[2]
PASSWORD = "합성-비밀번호-0001"
ALL_TABLES = ("correction_events", "form_events", "lab_holds", "lab_orders", "tasks", "rule_runs", "rules", "access_log_reviews", "access_logs", "auth_sessions", "permission_history", "staff_roles", "staff",
              "followups", "doctor_reviews", "exam_results", "specimens", "exams", "patients", "ledger_exports",
              "ledger_import_batches", "ledger_handoffs")


def alembic_config() -> Config:
    config = Config(str(ROOT / "alembic.ini"))
    config.set_main_option("script_location", str(ROOT / "migrations"))
    return config


@pytest.fixture(scope="module")
def engine():
    engine = create_engine(database_url())
    command.upgrade(alembic_config(), "head")
    yield engine
    # 다음 모듈의 빈 DB 이관 시험에 합성 보류가 넘어가지 않도록 전용 시험 DB에서만 정리한다.
    with engine.begin() as connection:
        connection.execute(text("SET LOCAL session_replication_role = replica"))
        connection.execute(text("TRUNCATE correction_events, form_events, lab_holds"))
    engine.dispose()


@pytest.fixture
def clean(engine):
    # 추가 전용 트리거를 잠시 끄고(복제 모드) 시험 사이에만 비운다. 앱 계정에는 이 권한을 주지 않는다.
    with engine.begin() as connection:
        connection.execute(text("SET LOCAL session_replication_role = replica"))
        connection.execute(text("TRUNCATE " + ", ".join(ALL_TABLES) + " CASCADE"))
    return engine


@pytest.fixture
def clock():
    return FixedClock()


@pytest.fixture
def parts(clean, clock, tmp_path):
    auth = AuthService(clean, clock)
    logger = AccessLogger(clean, clock)
    service = ManualDashboardService(clock=clock, store=PostgresStore(clean), export_dir=tmp_path)
    app = create_app(service, auth=auth, access_log=logger, synthetic_imports=True)
    return app, auth, logger, service


def make_staff(auth, username, roles, must_change=False):
    return auth.create_staff(username, f"테스트 {username}", roles, PASSWORD, changed_by=None, reason="합성 시험",
                             must_change_password=must_change)


OFFICE_PC = ("192.168.0.20", 50000)  # config/security.yaml의 [가정] 업무 PC 대역 안


def client_for(app, client=OFFICE_PC) -> TestClient:
    return TestClient(app, base_url="https://testserver", client=client)


def login(client, username, password=PASSWORD):
    return client.post("/login", data={"username": username, "password": password}, follow_redirects=False)


def csrf(client) -> str:
    page = client.get("/account/password").text
    return page.split('name="csrf_token" value="')[1].split('"')[0]


def check_recovery(client, response, destination):
    assert response.status_code == 500 and response.headers["cache-control"] == "no-store"
    assert "자동 재전송" in response.text and "csrf_token" not in response.text
    assert not re.findall(r"[a-f0-9]{8}-[a-f0-9-]{27}", response.text)
    link = re.search(r'href="(/recovery/[a-f0-9]{24})"', response.text)[1]
    # 오류번호는 로그를 찾는 데만 쓴다. 복귀 주소와 연결하지 않는다.
    assert link.split("/")[-1] != re.search(r"오류번호 <strong>([a-f0-9]{24})</strong>", response.text)[1]
    lookup = client.get(link, follow_redirects=False)
    assert lookup.status_code == 303 and lookup.headers["location"] == destination
    return link


def logs(engine):
    with engine.connect() as connection:
        return connection.execute(select(access_logs).order_by(access_logs.c.sequence_no)).all()


def test_task_close_is_audited_atomic_and_role_checked(parts, clock, monkeypatch):
    app, auth, logger, service = parts
    make_staff(auth, "tasknurse", ["NURSE"])
    make_staff(auth, "taskadmin", ["ADMIN"])
    entry_id = service.register("BIOPSY", "T-0910", "테스트할일", date(2026, 11, 4),
                                procedure_type="stomach", specimen_count="1")
    service.tasks.run()
    task = next(t for t in service.tasks.store.tasks() if t.rule_id == "PATH.L01")
    path = f"/tasks/{task.id}/close"
    with client_for(app) as client:
        login(client, "taskadmin")
        response = client.post(path, data={"status": "DONE", "csrf_token": csrf(client)})
        assert response.status_code == 403
    original = logger.record
    def fail(**kwargs):
        original(**kwargs)
        if kwargs["target_type"] == "task_close":
            raise RuntimeError("SYNTHETIC_AUDIT_FAILURE")
    with client_for(app) as client:
        login(client, "tasknurse")
        token = csrf(client)
        before = len(logs(service.engine))
        monkeypatch.setattr(logger, "record", fail)
        failed = client.post(path, data={"status": "DONE", "csrf_token": token})
        assert failed.status_code == 500 and "SYNTHETIC_AUDIT_FAILURE" not in failed.text
        assert next(t for t in service.tasks.store.tasks() if t.id == task.id).status == "OPEN"
        assert len(logs(service.engine)) == before
        monkeypatch.setattr(logger, "record", original)
        response = client.post(path, data={"status": "DONE", "csrf_token": token}, follow_redirects=False)
        assert response.status_code == 303
        assert next(t for t in service.tasks.store.tasks() if t.id == task.id).resolved_by == "tasknurse"
        assert service.subject_of(entry_id) == "T-0910"
        assert client.post(path, data={"status": "DONE", "csrf_token": token}).status_code == 409


@pytest.mark.parametrize("operation,target", [
    ("register", "ledger_entry"), ("handoff", "ledger_handoff"), ("receive", "ledger_result"),
    ("decide", "ledger_decision"), ("bulk", "ledger_decision_bulk"), ("followup", "ledger_followup"),
    ("import", "excel_commit"), ("export", "excel_export"), ("export_followups", "followup_list"),
    ("export_paper", "paper_ledger"),
])
def test_audit_failure_rolls_back_business_tasks_and_outputs(parts, clean, tmp_path, monkeypatch, operation, target):
    app, auth, logger, service = parts
    actor = make_staff(auth, "atomicdoctor", ["DOCTOR"])
    day = date(2026, 11, 5)
    entry_ids = []
    if operation not in {"register", "import"}:
        count = 2 if operation == "bulk" else 1
        for index in range(count):
            entry_ids.append(service.register("BIOPSY", f"T-94{index:02}", "테스트원자성", day,
                                               procedure_type="stomach", specimen_count="1"))
        if operation not in {"handoff", "export", "export_paper"}:
            service.handoff("테스트접수", "테스트인계", "테스트수령", count)
        if operation in {"decide", "bulk", "followup", "export_followups"}:
            for index, entry_id in enumerate(entry_ids):
                service.receive(entry_id, f"T94000{index}", "H#1", "합성 위치")
        if operation in {"followup", "export_followups"}:
            service.decide(entry_ids[0], "required", date(2026, 11, 20), actor="atomicdoctor")
    token = None
    if operation == "import":
        content = workbook_bytes(biopsy=[biopsy_row(day, "T9499999", "T-9499", "테스트가져오기")])
    paths = {
        "register": ("/ledger/register", {"kind": "BIOPSY", "chart_no": "T-9498", "patient_name": "테스트신규",
                                         "exam_date": day.isoformat(), "procedure_type": "stomach", "specimen_count": "1"}),
        "handoff": ("/ledger/handoff", {"registered_by": "테스트접수", "handed_by": "테스트인계",
                                        "receiver_name": "테스트수령", "confirmed_count": "1"}),
        "bulk": ("/ledger/bulk-decide", {"entry_ids": [str(i) for i in entry_ids], "reason": "합성 원장 지시"}),
        "import": ("/ledger/import/commit", {"token": token}),
        "export": ("/ledger/export", {}),
        "export_followups": ("/ledger/export/followups", {}),
        "export_paper": ("/ledger/paper/export", {}),
    }
    if operation in {"receive", "decide", "followup"}:
        action, data = {
            "receive": ("receive", {"report_ref": "T9499998", "result_notation": "H#1", "site_summary": "합성 위치"}),
            "decide": ("decide", {"mode": "not_required", "reason": "합성 원장 지시"}),
            "followup": ("followup-done", {"done_on": day.isoformat()}),
        }[operation]
        paths[operation] = (f"/ledger/cases/{entry_ids[0]}/{action}", data)
    before_entries = {e.id: e for e in service._store.entries()}
    original = logger.record
    failing = True

    def fail_after_record(**kwargs):
        original(**kwargs)
        if failing and kwargs["target_type"] == target:
            raise RuntimeError("SYNTHETIC_AUDIT_FAILURE")

    monkeypatch.setattr(logger, "record", fail_after_record)
    with TestClient(app, base_url="https://testserver", client=OFFICE_PC, raise_server_exceptions=False) as client:
        assert login(client, "atomicdoctor").status_code == 303
        csrf_token = csrf(client)
        path, data = paths[operation]
        if operation == "import":
            token = import_token(client.post("/ledger/import/preview", data={"csrf_token": csrf_token},
                                             files={"ledger_file": ("합성.xlsx", content)}))
            data["token"] = token
        data.update(request_fields(client, path, data.get("kind")))
        if operation.startswith("export"):
            data["request_id"] = _issued(service, actor, operation.removeprefix("export_") if "_" in operation else "tissue")
        before_logs = len(logs(clean))
        before_runs = service.tasks.store.runs()
        before_tasks = service.tasks.store.tasks()
        response = client.post(path, data={"csrf_token": csrf_token, **data}, follow_redirects=False)
        assert response.status_code == 500
        assert {e.id: e for e in service._store.entries()} == before_entries
        assert service.tasks.store.tasks() == before_tasks
        assert service.tasks.store.runs() == before_runs
        assert service._store.exports() == [] and list(tmp_path.glob("*.xlsx")) == []
        assert len(logs(clean)) == before_logs and logger.verify()["ok"]
        if token is not None:
            assert import_token(client.post("/ledger/import/review",
                                            data={"csrf_token": csrf_token, "token": token})) == token
            assert service._store.imports() == []
        # rollback 뒤 같은 입력으로 다시 시도할 수 있어야 한다(미리보기·파일명·규칙 ID 포함).
        failing = False
        retried = client.post(path, data={"csrf_token": csrf_token, **data}, follow_redirects=False)
        assert retried.status_code == (200 if operation == "import" else 303)
        if operation.startswith("export"):
            assert service._store.exports()[0].actor_id == actor
            exported = [r for r in logs(clean) if r.action == "EXPORT"]
            assert [(r.actor_id, r.subject_ref, r.detail_count) for r in exported] == [
                (actor, str(service._store.entries()[0].patient_id), 1)]
        assert logger.verify()["ok"] and len(logs(clean)) > before_logs
        assert service.tasks.store.runs()[-1].status == "SUCCEEDED"


# ---------- 스키마·추가 전용

def test_kernel_schema_matches_code_and_is_append_only(engine, clean):
    inspector = inspect(engine)
    for table in kernel_metadata.sorted_tables:
        columns = {c["name"]: c for c in inspector.get_columns(table.name)}
        assert set(columns) == set(table.columns.keys()), table.name
        assert str(columns["id"]["type"]) == "UUID"
    AccessLogger(engine).record(actor_id=None, actor_label="t", client_ip="local", action="LOGIN", target_type="t")
    AuthService(engine).create_staff("history1", "합성", ["NURSE"], PASSWORD, changed_by=None, reason="합성")
    for sql in ("UPDATE access_logs SET outcome = 'X'", "DELETE FROM access_logs", "TRUNCATE access_logs",
                "DELETE FROM permission_history"):
        with pytest.raises(DBAPIError, match="APPEND_ONLY_TABLE"):
            with engine.begin() as connection:
                connection.execute(text(sql))
    assert len(logs(engine)) == 1


# ---------- 계정·비밀번호

def test_passwords_are_stored_as_argon2id_only(parts, clean):
    _, auth, _, _ = parts
    make_staff(auth, "nurse1", ["NURSE"])
    with clean.connect() as connection:
        stored = connection.execute(select(staff.c.password_hash)).scalar_one()
    assert stored.startswith("$argon2id$") and PASSWORD not in stored


@pytest.mark.parametrize(("username", "password", "code"), [
    ("nurse1", "short", "WEAK_PASSWORD"),
    ("nurse1", "xxnurse1xxyy", "WEAK_PASSWORD"),
    ("NO SPACES", PASSWORD, "INVALID_USERNAME"),
])
def test_weak_passwords_and_bad_usernames_are_rejected(parts, username, password, code):
    _, auth, _, _ = parts
    with pytest.raises(AuthError) as error:
        auth.create_staff(username, "테스트", ["NURSE"], password, changed_by=None, reason="합성")
    assert error.value.code == code


# ---------- 로그인·세션

def test_login_sets_strict_cookie_and_forces_first_password_change(parts):
    app, auth, _, _ = parts
    make_staff(auth, "admin1", ["ADMIN"], must_change=True)
    with client_for(app) as client:
        response = login(client, "admin1")
        assert response.status_code == 303 and response.headers["location"] == "/account/password"
        cookie = response.headers["set-cookie"].lower()
        assert "httponly" in cookie and "secure" in cookie and "samesite=strict" in cookie
        assert client.get("/dashboard", follow_redirects=False).headers["location"] == "/account/password"
        token = csrf(client)
        changed = client.post("/account/password", data={"csrf_token": token, "current": PASSWORD,
                                                         "new": "새-합성-비밀번호-02", "confirm": "새-합성-비밀번호-02"},
                              follow_redirects=False)
        assert changed.status_code == 303
        assert client.get("/dashboard").status_code == 200


@contextmanager
def insert_fault(engine, table, action, when="", timing="BEFORE INSERT"):
    """시험 DB에서만 한 표의 INSERT 또는 COMMIT을 실패·생략·단절시킨다."""
    with engine.begin() as db:
        db.exec_driver_sql(f"CREATE FUNCTION insert_fault() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN {action} END; $$")
        kind, tail = ("CONSTRAINT TRIGGER", "DEFERRABLE INITIALLY DEFERRED") if timing == "COMMIT" else ("TRIGGER", "")
        timing = "AFTER INSERT" if timing == "COMMIT" else timing
        db.exec_driver_sql(f"CREATE {kind} insert_fault {timing} ON {table} {tail} FOR EACH ROW {when} "
                           "EXECUTE FUNCTION insert_fault()")
    try:
        yield
    finally:
        with engine.begin() as db:
            db.exec_driver_sql(f"DROP TRIGGER insert_fault ON {table}")
            db.exec_driver_sql("DROP FUNCTION insert_fault()")


FAIL = "RAISE EXCEPTION 'PRIVATE_LOGIN_FAILURE';"
LOGIN_ROW = "WHEN (NEW.action = 'LOGIN')"


@pytest.mark.parametrize("table,action,when,timing,saved", [
    ("access_logs", FAIL, LOGIN_ROW, "BEFORE INSERT", "NOTHING"),
    ("access_logs", FAIL, LOGIN_ROW, "COMMIT", "NOTHING"),
    ("access_logs", "RETURN NULL;", LOGIN_ROW, "BEFORE INSERT", "NOTHING"),
    ("auth_sessions", "RETURN NULL;", "", "BEFORE INSERT", "NOTHING"),
    # COMMIT 처리 중 연결이 끊기면 실제로는 취소돼도 클라이언트는 결과를 알 수 없다.
    ("access_logs", "PERFORM pg_terminate_backend(pg_backend_pid()); PERFORM pg_sleep(1); RETURN NEW;", LOGIN_ROW,
     "COMMIT", "UNKNOWN"),
], ids=["audit-insert", "commit", "audit-omitted", "session-omitted", "commit-disconnected"])
def test_login_failure_keeps_session_and_success_audit_together(parts, clean, caplog, table, action, when, timing, saved):
    app, auth, logger, _ = parts
    make_staff(auth, "loginatomic", ["NURSE"])
    with client_for(app) as before, client_for(app) as client:
        assert login(before, "loginatomic").status_code == 303
        assert login(client, "loginatomic", "틀린-비밀번호-0000").status_code == 401
        sessions = "SELECT id, token_hash, revoked_at FROM auth_sessions ORDER BY id"
        with clean.connect() as db:
            kept, history = db.exec_driver_sql(sessions).all(), len(logs(clean))
        caplog.clear()
        with insert_fault(clean, table, action, when, timing):
            # 같은 브라우저의 기존 쿠키를 가진 채로도, 새 브라우저에서도 실패한다.
            for browser in (client, before):
                failed = login(browser, "loginatomic")
                assert failed.status_code == 500 and failed.headers["cache-control"] == "no-store"
                assert "set-cookie" not in failed.headers and "location" not in failed.headers
                assert ("세션은 발급되지 않았습니다" in failed.text) == (saved == "NOTHING")
                assert ("미저장으로 단정할 수 없습니다" in failed.text) == (saved == "UNKNOWN")
                assert "<form" not in failed.text and "재전송 중지" in failed.text
        surface = failed.text + caplog.text
        assert all(word not in surface for word in ("PRIVATE_LOGIN", "loginatomic", PASSWORD, "INSERT INTO", "Traceback"))
        with clean.connect() as db:
            assert db.exec_driver_sql(sessions).all() == kept and len(logs(clean)) == history
            # 실패 횟수 초기화도 함께 취소되고 잠금은 남지 않는다.
            assert db.exec_driver_sql("SELECT failed_login_count FROM staff").scalar_one() == 1
            assert not db.exec_driver_sql("SELECT 1 FROM pg_locks WHERE locktype='advisory'").first()
        assert before.get("/tasks", follow_redirects=False).status_code == 200
        assert login(client, "loginatomic").status_code == 303 and client.get("/tasks").status_code == 200
        with clean.connect() as db:
            assert len(db.exec_driver_sql(sessions).all()) == len(kept) + 1
        assert [r.action for r in logs(clean)].count("LOGIN") == 2 and logger.verify()["ok"]


def test_login_response_lost_after_commit_is_reported_as_unknown(parts, clean, monkeypatch):
    from app.kernel.database import after_commit

    app, auth, logger, _ = parts
    make_staff(auth, "loginlost", ["NURSE"])
    original = logger.record

    def lost():
        raise RuntimeError("PRIVATE_LOST")

    def record(**values):
        original(**values)
        after_commit(clean, lost)

    with client_for(app) as client:
        with monkeypatch.context() as patch:
            patch.setattr(logger, "record", record)
            failed = login(client, "loginlost")
        assert failed.status_code == 500 and "set-cookie" not in failed.headers and "PRIVATE_LOST" not in failed.text
        assert "미저장으로 단정할 수 없습니다" in failed.text and "세션은 발급되지" not in failed.text
    with clean.connect() as db:
        assert db.exec_driver_sql("SELECT count(*) FROM auth_sessions").scalar_one() == 1
    assert [r.action for r in logs(clean)] == ["LOGIN"]


def test_login_waiting_for_audit_does_not_block_same_staff_writes(parts, clean):
    from app.kernel.access_log import LOCK_KEY
    from test_excel_safety import wait_for_lock

    app, auth, *_ = parts
    make_staff(auth, "loginwait", ["ADMIN"])
    with client_for(app) as working, client_for(app) as other, ThreadPoolExecutor(1) as pool:
        assert login(working, "loginwait").status_code == 303
        with clean.begin() as gate:
            gate.exec_driver_sql("SELECT pg_advisory_xact_lock(%s)", (LOCK_KEY,))
            job = pool.submit(login, other, "loginwait")
            wait_for_lock(gate, LOCK_KEY, job)
            # 폼 발급의 직원 외래키 확인이 로그인 행 잠금 뒤에서 기다리면 여기서 55P03이 난다.
            with clean.begin() as db:
                db.exec_driver_sql("SET LOCAL lock_timeout = '1s'")
                db.exec_driver_sql("SELECT 1 FROM staff FOR KEY SHARE")
            assert working.get("/ledger/excel").status_code == 200 and not job.done()
        assert job.result(timeout=10).status_code == 303


def test_logout_failure_is_not_reported_as_cancelled(parts, monkeypatch):
    app, auth, _, _ = parts
    make_staff(auth, "logoutfail", ["NURSE"])
    with client_for(app) as client:
        login(client, "logoutfail")

        def fail(token):
            raise RuntimeError("PRIVATE_LOGOUT")

        token = csrf(client)
        resolved = auth.resolve(client.cookies["coriops_session"])
        with monkeypatch.context() as patch:
            patch.setattr(auth, "resolve", lambda _: resolved)
            patch.setattr("app.kernel.auth._token_hash", fail)
            failed = client.post("/logout", data={"csrf_token": token}, follow_redirects=False)
        # 감사는 이미 확정됐고 세션 폐기만 취소됐다. 전체 취소로 안내하지 않는다.
        assert failed.status_code == 500 and "미저장으로 단정할 수 없습니다" in failed.text
        assert "set-cookie" not in failed.headers and "PRIVATE_LOGOUT" not in failed.text


def test_anonymous_requests_are_sent_to_login(parts):
    app, *_ = parts
    with client_for(app) as client:
        assert client.get("/dashboard", follow_redirects=False).headers["location"] == "/login"
        assert client.post("/ledger/handoff", data={}).status_code == 401
        assert client.get("/login").status_code == 200


def test_five_failures_lock_for_thirty_minutes_and_log_without_typed_names(parts, clock, clean):
    app, auth, _, _ = parts
    make_staff(auth, "nurse1", ["NURSE"])
    with client_for(app) as client:
        for _ in range(5):
            assert login(client, "nurse1", "틀린-비밀번호-0000").status_code == 401
        assert login(client, "nurse1").status_code == 423  # 맞는 비밀번호도 잠김
        assert login(client, "typed-unknown-name", "아무거나-0000000").status_code == 401
        clock.moment += timedelta(minutes=31)
        assert login(client, "nurse1").status_code == 303
    rows = logs(clean)
    fails = [r for r in rows if r.action == "LOGIN_FAIL"]
    assert [r.outcome for r in fails] == ["INVALID"] * 4 + ["LOCKED_NOW", "LOCKED", "INVALID"]
    assert fails[-1].actor_label == "unknown" and fails[0].actor_id is not None
    assert all("typed-unknown-name" not in str(tuple(r)) for r in rows)
    assert rows[-1].action == "LOGIN"


def test_idle_and_absolute_timeouts_end_the_session(parts, clock):
    app, auth, _, _ = parts
    make_staff(auth, "nurse1", ["NURSE"])
    with client_for(app) as client:
        login(client, "nurse1")
        clock.moment += timedelta(minutes=14)
        assert client.get("/dashboard").status_code == 200
        clock.moment += timedelta(minutes=16)
        assert client.get("/dashboard", follow_redirects=False).headers["location"] == "/login?notice=expired"
        login(client, "nurse1")
        for _ in range(52):  # 14분마다 활동해도 12시간(720분)이 지나면 끝난다
            clock.moment += timedelta(minutes=14)
            client.get("/dashboard")
        assert client.get("/dashboard", follow_redirects=False).status_code == 303


def test_logout_revokes_the_server_session(parts):
    app, auth, _, _ = parts
    make_staff(auth, "nurse1", ["NURSE"])
    with client_for(app) as client:
        login(client, "nurse1")
        cookie = client.cookies.get("coriops_session")
        assert client.post("/logout", data={"csrf_token": csrf(client)}, follow_redirects=False).status_code == 303
    with client_for(app) as other:
        other.cookies.set("coriops_session", cookie)
        assert other.get("/dashboard", follow_redirects=False).headers["location"].startswith("/login")


def test_cross_site_posts_and_missing_csrf_are_rejected(parts):
    app, auth, _, _ = parts
    make_staff(auth, "admin1", ["ADMIN"])
    with client_for(app) as client:
        login(client, "admin1")
        token = csrf(client)
        foreign = client.post("/ledger/register", data={"csrf_token": token}, headers={"Origin": "https://evil.example"})
        missing = client.post("/ledger/register", data={"kind": "CLO"})
    assert foreign.status_code == 403 and missing.status_code == 403


# ---------- 권한

@pytest.mark.parametrize(("roles", "path", "allowed"), [
    (["NURSE"], "/dashboard", True),
    (["NURSE"], "/admin/staff", False),
    (["NURSE"], "/privacy/access-logs", False),
    (["ADMIN"], "/privacy/access-logs", False),
    (["PRIVACY_OFFICER"], "/dashboard", False),
    (["PRIVACY_OFFICER"], "/privacy/access-logs", True),
    (["PRIVACY_OFFICER"], "/admin/staff", True),
])
def test_pages_follow_the_role_matrix(parts, clean, roles, path, allowed):
    app, auth, _, _ = parts
    make_staff(auth, "person1", roles)
    with client_for(app) as client:
        login(client, "person1")
        status = client.get(path).status_code
    assert (status == 200) is allowed
    if not allowed:
        assert status == 403 and logs(clean)[-1].action == "DENIED"


def test_nurse_can_register_but_not_record_results_or_decisions(parts, clean):
    app, auth, _, service = parts
    make_staff(auth, "nurse1", ["NURSE"])
    with client_for(app) as client:
        login(client, "nurse1")
        token = csrf(client)
        created = client.post("/ledger/register", data={
            **request_fields(client, "/ledger/register", "CLO"),
            "csrf_token": token, "kind": "CLO", "chart_no": "N-0001", "patient_name": "합성환자",
            "exam_date": "2026-11-05"}, follow_redirects=False)
        assert created.status_code == 303
        entry_id = service._store.entries()[0].id
        denied = client.post(f"/ledger/cases/{entry_id}/receive", data={"csrf_token": token, "result_notation": "+"})
    assert denied.status_code == 403
    assert service._store.entries()[0].reported_on is None


# ---------- 접속기록 내용

def test_views_changes_and_exports_are_logged_per_chart_and_chain_verifies(parts, clean):
    app, auth, logger, service = parts
    actor = make_staff(auth, "admin1", ["ADMIN"])
    service.register("BIOPSY", "C-0001", "합성일", date(2026, 11, 5), procedure_type="colon", specimen_count="1")
    service.register("BIOPSY", "C-0002", "합성이", date(2026, 11, 5), procedure_type="stomach", specimen_count="1")
    with client_for(app) as client:
        login(client, "admin1")
        client.get("/dashboard")
        token = csrf(client)
        client.post("/ledger/export", data={"csrf_token": token, "request_id": _issued(service, actor, "tissue")})
    rows = logs(clean)
    by_action = {}
    for row in rows:
        by_action.setdefault(row.action, []).append(row)
    assert {r.subject_ref for r in by_action["LIST"]} == {"C-0001", "C-0002"}
    assert len(by_action["VIEW"]) == 1 and by_action["VIEW"][0].subject_ref in {"C-0001", "C-0002"}
    assert {r.subject_ref for r in by_action["EXPORT"]} == {str(e.patient_id) for e in service._store.entries()}
    assert [r.detail_count for r in by_action["EXPORT"]] == [2, 2]
    assert all(r.actor_label == "admin1" and r.client_ip for r in rows if r.action != "LOGIN_FAIL")
    assert [r.sequence_no for r in rows] == list(range(1, len(rows) + 1))
    assert logger.verify()["ok"] is True


@pytest.mark.parametrize("ledger,kind,column", [("tissue", "BIOPSY", 2), ("clo", "CLO", 1)])
def test_copy_uses_written_rows_once_and_rolls_back_partial_audit(
        parts, clean, clock, tmp_path, monkeypatch, ledger, kind, column):
    app, auth, logger, service = parts
    actor = make_staff(auth, "exportdoctor", ["DOCTOR"])
    day = date(2026, 11, 5)
    for number, offset in [(1, 1), (1, 0), (2, 0)]:
        entry_id = service.register(kind, f"T-80{number}", f"합성대상{number}", day - timedelta(days=offset),
                                    procedure_type="stomach", specimen_count="1", site="합성위치")
    if kind == "BIOPSY":
        service.handoff("테스트접수", "테스트인계", "테스트수령", 3)
    result = "H#1" if kind == "BIOPSY" else "양성"
    service.receive(entry_id, "T908010", result, "합성위치")
    service.register("STOOL", "T-899", "합성제외", day)
    with clean.connect() as db:
        refs = {chart: str(key) for chart, key in db.execute(select(patients.c.chart_no, patients.c.id))}

    reads = 0
    entries = service._sources

    def read_once():
        nonlocal reads
        reads += 1
        return entries()

    def fail_second_log(conn, cursor, statement, params, context, many):
        nonlocal inserts
        if statement.startswith("INSERT INTO access_logs") and params["action"] == "EXPORT":
            inserts += 1
            if inserts == 2:
                raise RuntimeError("SYNTHETIC_SECOND_EXPORT_FAILURE")

    with TestClient(app, base_url="https://testserver", client=OFFICE_PC, raise_server_exceptions=False) as client:
        assert login(client, "exportdoctor").status_code == 303
        data = {"csrf_token": csrf(client), "ledger": ledger, "request_id": _issued(service, actor, ledger)}
        initial = logs(clean)
        inserts = 0
        event.listen(clean, "after_cursor_execute", fail_second_log)
        try:
            assert client.post("/ledger/export", data=data, follow_redirects=False).status_code == 500
        finally:
            event.remove(clean, "after_cursor_execute", fail_second_log)
        assert inserts == 2 and logs(clean) == initial and logger.verify()["ok"]
        assert not service._store.exports() and not list(tmp_path.iterdir())
        # 파일용 원접수 조회 한 번과 준비·게시 잠금 뒤의 버전 재검사를 구별한다.
        monkeypatch.setattr(service, "_sources", read_once)
        assert client.post("/ledger/export", data=data, follow_redirects=False).status_code == 303
        assert reads == 1

    record, = service._store.exports()
    assert record.actor_id == actor and record.row_count == 3
    book = load_workbook(tmp_path / record.file_name, read_only=True)
    try:
        rows = list(book.active.iter_rows(min_row=2, values_only=True))
        assert any(result in row for row in rows)
        written = [row[column] for row in rows]
    finally:
        book.close()
    assert sorted(written) == ["T-801", "T-801", "T-802"]
    exported = [r for r in logs(clean) if r.action == "EXPORT"]
    assert len(exported) == 2 and {r.subject_ref for r in exported} == {refs[chart] for chart in written}
    assert all((r.actor_id, r.target_type, r.detail_count, r.outcome) == (actor, "excel_export", 3, f"PREPARED:{record.id}")
               for r in exported)
    result_row, = [r for r in logs(clean) if r.action == "EXPORT_FILE"]
    assert (result_row.target_type, result_row.outcome, result_row.subject_ref) == (str(record.id), "PUBLISHED", None)
    assert record.publication == "PUBLISHED"
    private = (*refs, "합성대상", "합성위치", "T908010", result, record.file_name, str(tmp_path))
    assert not any(value in repr([*exported, result_row]) for value in private)
    found, total = logger.search(clock.now() - timedelta(days=1), clock.now() + timedelta(days=1),
                                 subject="T-801", action="EXPORT")
    assert total == 1 and found[0].subject_ref == refs["T-801"]
    assert logger.verify()["ok"]


def _issued(service, actor, case):
    if case == "paper":
        context = service.paper_rows("specimen")
        scope = context["paper_scope"] = "검체관리장부_20261105-20261105"
    elif case == "followups":
        context = service.snapshot(stage="FOLLOWUP")
        scope = "재검대상"
    else:
        scope = service.export_scopes()[case]
        context = service.excel_context()
    return str(service.issue_output(actor, scope, context)[0])


def _export_case(service, case, actor):
    day = date(2026, 11, 5)
    ids = [service.register("CLO" if case == "clo" else "BIOPSY", f"T-77{n}", f"합성출력{n}", day,
                            procedure_type="stomach", specimen_count="1") for n in (1, 2)]
    if case == "followups":
        service.handoff("테스트접수", "테스트인계", "테스트수령", 2)
        for n, entry_id in enumerate(ids):
            service.receive(entry_id, f"T77000{n}", "H#1", "합성위치")
            service.decide(entry_id, "required", day + timedelta(days=5))
        return "/ledger/export/followups", {"request_id": _issued(service, actor, case)}
    key = {"request_id": _issued(service, actor, case)}
    if case == "paper":
        return "/ledger/paper/export", key
    return "/ledger/export", {**key, "ledger": case}


@pytest.mark.parametrize("case", ["tissue", "clo", "followups", "paper"])
@pytest.mark.parametrize("timing", ["IMMEDIATE", "DEFERRED"])
def test_no_public_file_during_second_export_insert_or_commit(parts, clean, tmp_path, case, timing):
    """별도 DB 연결이 두 번째 감사 행을 대기시킨 사이 호스트 관찰자가 출력 폴더 전체를 확인한다."""
    app, auth, logger, service = parts
    actor = make_staff(auth, "waitdoctor", ["DOCTOR"])
    path, data = _export_case(service, case, actor)
    with TestClient(app, base_url="https://testserver", client=OFFICE_PC, raise_server_exceptions=False) as client:
        login(client, "waitdoctor")
        data["csrf_token"] = csrf(client)
        before = logs(clean)
        with clean.begin() as db:
            db.exec_driver_sql("""
                CREATE FUNCTION block_second_export() RETURNS trigger LANGUAGE plpgsql AS $$
                BEGIN
                    IF (SELECT count(*) FROM access_logs WHERE action='EXPORT'
                        AND sequence_no <= NEW.sequence_no) = 2 THEN
                        PERFORM pg_advisory_xact_lock(771120);
                        RAISE EXCEPTION 'SYNTHETIC_SECOND_EXPORT_FAILURE';
                    END IF;
                    RETURN NEW;
                END $$""")
            db.exec_driver_sql(f"""
                CREATE CONSTRAINT TRIGGER block_export AFTER INSERT ON access_logs
                DEFERRABLE INITIALLY {timing} FOR EACH ROW WHEN (NEW.action = 'EXPORT')
                EXECUTE FUNCTION block_second_export()""")
        try:
            with ThreadPoolExecutor(max_workers=1) as pool:
                with clean.begin() as observer:
                    observer.exec_driver_sql("SELECT pg_advisory_xact_lock(771120)")
                    future = pool.submit(client.post, path, data=data, follow_redirects=False)
                    deadline = time.monotonic() + 10
                    while not observer.scalar(text("""SELECT EXISTS (SELECT FROM pg_locks
                            WHERE locktype='advisory' AND objid=771120 AND NOT granted
                            AND pg_backend_pid() = ANY(pg_blocking_pids(pid)))""")):
                        assert not future.done() and time.monotonic() < deadline
                        time.sleep(0.02)
                    assert not list(tmp_path.iterdir())
                    assert not observer.execute(select(exports)).first()
                    assert logs(clean) == before
                assert future.result(timeout=10).status_code == 500
        finally:
            with clean.begin() as db:
                db.exec_driver_sql("DROP TRIGGER block_export ON access_logs")
                db.exec_driver_sql("DROP FUNCTION block_second_export()")
        assert not list(tmp_path.iterdir()) and not service._store.exports()
        assert logs(clean) == before and logger.verify()["ok"]
        assert client.post(path, data=data, follow_redirects=False).status_code == 303
        record, = service._store.exports()
        assert record.publication == "PUBLISHED" and (tmp_path / record.file_name).is_file()
        prepared = [row for row in logs(clean) if row.action == "EXPORT"]
        assert len(prepared) == 2 and all(row.outcome == f"PREPARED:{record.id}" for row in prepared)
        assert {row.subject_ref for row in prepared} == {str(e.patient_id) for e in service._store.entries()}
        assert logger.verify()["ok"]


@pytest.mark.parametrize("mode,status,expected", [
    ("success", 303, "PUBLISHED"), ("collision", 409, "CONFLICT"), ("write", 503, "FAILED"),
    ("result_lost", 503, None), ("replaced_folder", 503, "FAILED"),
    ("unsupported", 503, "FAILED"), ("directory_sync", 503, None), ("link_response", 503, None),
])
@pytest.mark.parametrize("case", ["tissue", "followups", "paper"])
def test_export_publication_after_commit_preserves_evidence(parts, clean, tmp_path, monkeypatch, mode, status, expected, case):
    app, auth, logger, service = parts
    actor = make_staff(auth, "publishdoctor", ["DOCTOR"])
    path, data = _export_case(service, case, actor)
    original = manual_dashboard.publish_workbook
    original_log = logger.record
    existing = b"SYNTHETIC_EXISTING"
    sentinel = tmp_path / "keep.xlsx"
    sentinel.write_bytes(existing)
    observed = []

    def publish(content, target, **options):
        # 타 연결에서 환자별 감사와 파일 이력이 모두 보이는 시점에만 파일을 연다.
        with clean.connect() as reader:
            record = reader.execute(select(exports)).one()
            assert record.actor_id == actor and record.file_name == target.name and record.row_count == 2
            prepared = reader.execute(select(access_logs).where(access_logs.c.action == "EXPORT")).all()
            assert len(prepared) == 2 and all(r.outcome == f"PREPARED:{record.id}" for r in prepared)
        observed.append(record.id)
        if mode == "collision":
            target.write_bytes(existing)
        if mode in {"unsupported", "link_response"}:
            link = os.link

            def link_error(*args, **kwargs):
                if mode == "link_response":
                    link(*args, **kwargs)
                raise OSError("SYNTHETIC_LINK_ERROR")

            with monkeypatch.context() as patch:
                patch.setattr(os, "link", link_error)
                return original(content, target, **options)
        if mode == "directory_sync":
            sync = os.fsync

            def fail_after_link(fd):
                if target.exists():
                    raise OSError("SYNTHETIC_DIRECTORY_SYNC")
                sync(fd)

            with monkeypatch.context() as patch:
                patch.setattr(os, "fsync", fail_after_link)
                return original(content, target, **options)
        if mode == "write":
            def fail_sync(fd):
                assert not target.exists()
                assert ledger.os.fstat(fd).st_size == len(content)
                raise OSError("SYNTHETIC_PRIVATE_PATH")

            with monkeypatch.context() as patch:
                patch.setattr(ledger.os, "fsync", fail_sync)
                return original(content, target, **options)
        return original(content, target, **options)

    def record_event(**kwargs):
        if kwargs["action"] == "EXPORT_FILE" and mode == "result_lost":
            raise RuntimeError("SYNTHETIC_RESULT_FAILURE")
        original_log(**kwargs)
        if kwargs["action"] == "EXPORT" and mode == "replaced_folder":
            tmp_path.rename(tmp_path.with_name(tmp_path.name + "_original"))
            tmp_path.mkdir()

    monkeypatch.setattr(manual_dashboard, "publish_workbook", publish)
    monkeypatch.setattr(logger, "record", record_event)
    with client_for(app) as client:
        login(client, "publishdoctor")
        response = client.post(path, data={**data, "csrf_token": csrf(client)}, follow_redirects=False)
        assert response.status_code == status and "SYNTHETIC_" not in response.text
        assert str(tmp_path) not in response.text
        record, = service._store.exports()
        assert record.publication == expected and record.actor_id == actor
        assert record.publication_label in client.get("/ledger/excel").text
    if mode == "replaced_folder":
        assert not observed and not list(tmp_path.iterdir())
        sentinel = tmp_path.with_name(tmp_path.name + "_original") / sentinel.name
    else:
        assert observed == [record.id]
    assert sentinel.read_bytes() == existing and not list(tmp_path.glob(".coriops-*"))
    target = tmp_path / record.file_name
    if mode == "collision":
        assert target.read_bytes() == existing
    elif mode in {"success", "result_lost", "directory_sync", "link_response"}:
        book = load_workbook(target, read_only=True)
        assert book.active.max_row == (3 if case == "tissue" else 5)
        book.close()
    else:
        assert not target.exists()
    rows = [row for row in logs(clean) if row.action in {"EXPORT", "EXPORT_FILE"}]
    assert [r.outcome for r in rows] == [f"PREPARED:{record.id}"] * 2 + ([expected] if expected else [])
    assert not any(value in repr(rows) for value in ("합성출력", "T-77", str(tmp_path), record.file_name, "SYNTHETIC_"))
    assert logger.verify()["ok"]


@pytest.mark.parametrize("case", ["tissue", "followups", "paper"])
@pytest.mark.parametrize("fault", ["fstat", "cleanup_lock"])
def test_link_error_with_secondary_failure_stays_unconfirmed(parts, clean, clock, tmp_path, monkeypatch, case, fault):
    """실제 링크 생성 후 응답 유실에 이어 링크 수 검사나 ExitStack 정리까지 실패한다."""
    app, auth, logger, service = parts
    actor = make_staff(auth, "linkdoctor", ["DOCTOR"])
    path, data = _export_case(service, case, actor)
    request_id = UUID(data["request_id"])
    link, fstat, unlink = os.link, os.fstat, os.unlink
    observed = []

    def lose_response(*args, **kwargs):
        link(*args, **kwargs)
        observed.append("linked")
        raise OSError("SYNTHETIC_RESPONSE_LOST")

    def check_links(fd):
        info = fstat(fd)
        if observed == ["linked"] and info.st_nlink == 2:
            observed.append("two_links")
            if fault == "fstat":
                raise OSError("SYNTHETIC_FSTAT_FAILED")
        return info

    def locked(name, **kwargs):
        if name == "pending" and fault == "cleanup_lock":
            observed.append("locked")
            raise PermissionError("SYNTHETIC_FILE_LOCKED")
        return unlink(name, **kwargs)

    with client_for(app) as client:
        login(client, "linkdoctor")
        data["csrf_token"] = csrf(client)
        with monkeypatch.context() as patch:
            patch.setattr(os, "link", lose_response)
            patch.setattr(os, "fstat", check_links)
            patch.setattr(os, "unlink", locked)
            response = client.post(path, data=data, follow_redirects=False)
        assert observed == ["linked", "two_links"] + (["locked"] if fault == "cleanup_lock" else [])
        assert response.status_code == 503 and "SYNTHETIC_" not in response.text and str(tmp_path) not in response.text
        record, = service._store.exports()
        assert (record.id, record.actor_id, record.row_count) == (request_id, actor, 2)
        target = tmp_path / record.file_name
        original = target.read_bytes()
        book = load_workbook(target, read_only=True)
        try:
            assert len(list(book.active.values)) == (3 if case == "tissue" else 5)
        finally:
            book.close()
        if fault == "cleanup_lock":
            pending, = tmp_path.glob(f".coriops-{request_id}-*/pending")
            assert pending.samefile(target) and pending.stat().st_mode & 0o077 == 0
        audit = [row for row in logs(clean) if row.action.startswith("EXPORT")]
        page = client.get("/ledger/excel").text
        clock.moment += timedelta(seconds=5)
        retries = [client.post(path, data={**data, "request_id": key}, follow_redirects=False).status_code
                   for key in (str(request_id), str(uuid4()))]
        assert (record.publication, [row.outcome for row in audit], retries, len(list(tmp_path.glob("*.xlsx")))) == (
            None, [f"PREPARED:{request_id}"] * 2, [409, 409], 1)
        assert "게시 미확인 전체 · 1건" in page and str(request_id) in page and record.file_name in page
        assert service.unconfirmed_exports() == [record] and service._store.exports() == [record]
        assert target.read_bytes() == original and logger.verify()["ok"]
        assert [row for row in logs(clean) if row.action.startswith("EXPORT")] == audit


def test_empty_and_denied_copy_leave_no_success_or_file(parts, clean, tmp_path):
    app, auth, logger, service = parts
    for username, role, expected in [("emptydoctor", "DOCTOR", 422), ("deniednurse", "NURSE", 403)]:
        make_staff(auth, username, [role])
        with client_for(app) as client:
            assert login(client, username).status_code == 303
            result = client.post("/ledger/export", data={"csrf_token": csrf(client), "request_id": str(uuid4())}, follow_redirects=False)
            assert result.status_code == expected
    for subjects in (None, [], ["T-801"], [""]):
        with pytest.raises(ValueError, match="EXPORT_PATIENT_UUID_REQUIRED"):
            logger.record(actor_id=None, actor_label="합성", client_ip="local", action="EXPORT",
                          target_type="excel_export", subjects=subjects)
    assert not service._store.exports() and not list(tmp_path.iterdir())
    assert not any(r.action == "EXPORT" for r in logs(clean))
    assert logger.verify()["ok"]


def test_tampering_is_detected_at_the_changed_row(parts, clean):
    _, _, logger, _ = parts
    for number in range(5):
        logger.record(actor_id=None, actor_label="t", client_ip="local", action="VIEW", target_type="t",
                      subjects=[f"C-{number}"])
    with clean.begin() as connection:
        connection.execute(text("SET LOCAL session_replication_role = replica"))
        connection.execute(text("UPDATE access_logs SET subject_ref = 'C-9' WHERE sequence_no = 3"))
    assert logger.verify() == {**logger.verify(), "ok": False, "broken_at": 3}
    with clean.begin() as connection:
        connection.execute(text("SET LOCAL session_replication_role = replica"))
        connection.execute(text("DELETE FROM access_logs WHERE sequence_no = 3"))
    assert logger.verify()["broken_at"] == 4


def test_bulk_view_warning_and_review_record(parts, clock, clean):
    _, auth, logger, _ = parts
    officer = make_staff(auth, "officer1", ["PRIVACY_OFFICER"])
    logger.record(actor_id=None, actor_label="busy", client_ip="local", action="VIEW", target_type="t",
                  subjects=[f"C-{n}" for n in range(51)])
    logger.record(actor_id=None, actor_label="calm", client_ip="local", action="VIEW", target_type="t",
                  subjects=[f"C-{n}" for n in range(50)])
    start, end = clock.moment - timedelta(days=1), clock.moment + timedelta(days=1)
    alerts = logger.bulk_alerts(start, end)
    assert [(a["actor_label"], a["distinct"]) for a in alerts] == [("busy", 51)]
    logger.add_review(officer, start, end, "합성 점검")
    review = logger.reviews()[0]
    assert review["last_sequence"] == 101 and review["chain_ok"] is True and review["bulk_alerts"] == 1


def test_access_log_page_is_itself_logged(parts, clean):
    app, auth, _, _ = parts
    make_staff(auth, "officer1", ["PRIVACY_OFFICER"])
    with client_for(app) as client:
        login(client, "officer1")
        page = client.get("/privacy/access-logs?subject=C-0001")
    assert page.status_code == 200 and "위·변조 검사" in page.text
    last = logs(clean)[-1]
    assert (last.action, last.subject_ref) == ("LOG_VIEW", "C-0001")


# ---------- 계정 관리

def test_role_change_revokes_sessions_and_writes_history(parts, clean):
    app, auth, _, _ = parts
    make_staff(auth, "officer1", ["PRIVACY_OFFICER"])
    nurse = make_staff(auth, "nurse1", ["NURSE"])
    with client_for(app) as nurse_client, client_for(app) as officer:
        login(nurse_client, "nurse1")
        assert nurse_client.get("/dashboard").status_code == 200
        login(officer, "officer1")
        changed = officer.post(f"/admin/staff/{nurse}/roles", data={
            "csrf_token": csrf(officer), "roles": ["NURSE", "ADMIN"], "reason": "합성 업무 변경"},
            follow_redirects=False)
        assert changed.status_code == 303
        assert nurse_client.get("/dashboard", follow_redirects=False).status_code == 303  # 즉시 로그아웃
    with clean.connect() as connection:
        history = connection.execute(select(permission_history).where(permission_history.c.staff_id == nurse)
                                     .order_by(permission_history.c.at)).all()
    assert [h.after_roles for h in history] == [["NURSE"], ["ADMIN", "NURSE"]]


def test_last_privacy_officer_and_self_changes_are_protected(parts):
    app, auth, _, _ = parts
    officer = make_staff(auth, "officer1", ["PRIVACY_OFFICER", "DOCTOR"])
    with client_for(app) as client:
        login(client, "officer1")
        token = csrf(client)
        self_cut = client.post(f"/admin/staff/{officer}/roles", data={"csrf_token": token, "roles": ["DOCTOR"],
                                                                     "reason": "합성"})
        self_off = client.post(f"/admin/staff/{officer}/active", data={"csrf_token": token, "active": "0",
                                                                      "reason": "합성"})
    assert self_cut.status_code == 403 and self_off.status_code == 403
    # 책임자가 아닌 주체(예: 오프라인 도구)도 마지막 책임자를 없앨 수 없다.
    outsider = Actor(None, "system", "system", frozenset(), "x")
    with pytest.raises(AuthError) as error:
        auth.set_roles(officer, ["DOCTOR"], by=outsider, reason="합성")
    assert error.value.code == "LAST_OFFICER"
    with pytest.raises(AuthError) as error:
        auth.set_active(officer, False, by=outsider, reason="합성")
    assert error.value.code == "LAST_OFFICER"


def test_deactivated_account_cannot_log_in(parts):
    app, auth, _, _ = parts
    make_staff(auth, "officer1", ["PRIVACY_OFFICER"])
    nurse = make_staff(auth, "nurse1", ["NURSE"])
    actor, _ = auth.login("officer1", PASSWORD)
    auth.set_active(nurse, False, by=actor, reason="합성 퇴사")
    with client_for(app) as client:
        assert login(client, "nurse1").status_code == 403


def test_manage_cli_creates_the_first_officer_with_forced_change(clean):
    answers = iter([PASSWORD, PASSWORD])
    assert manage_main(["create-staff", "--username", "wonjang", "--display-name", "원장",
                        "--roles", "DOCTOR,PRIVACY_OFFICER"], read_password=lambda _: next(answers)) == 0
    auth = AuthService(clean)
    actor, _ = auth.login("wonjang", PASSWORD)
    assert actor.roles == {"DOCTOR", "PRIVACY_OFFICER"} and actor.must_change_password is True
    assert logs(clean)[-1].actor_label == "SYSTEM:manage"
    mismatch = iter([PASSWORD, "다른-비밀번호-0002"])
    assert manage_main(["create-staff", "--username", "nurse9", "--display-name", "간호", "--roles", "NURSE"],
                       read_password=lambda _: next(mismatch)) == 2


def test_memory_demo_keeps_working_without_login(monkeypatch):
    monkeypatch.delenv("CORIOPS_DATABASE_URL", raising=False)
    app = create_app()
    with TestClient(app) as client:
        assert client.get("/dashboard").status_code == 200
        assert client.get("/admin/staff").status_code == 404
        assert client.get("/login", follow_redirects=False).headers["location"] == "/"


def test_lab_db_mode_starts_empty_without_synthetic_seed(parts):
    app, auth, _, _ = parts
    assert app.state.lab_service.persistent
    assert app.state.lab_service.snapshot()["total"] == 0
    make_staff(auth, "admin1", ["ADMIN"])
    with client_for(app) as client:
        login(client, "admin1")
        assert 'href="/lab"' in client.get("/dashboard").text
        assert client.get("/lab").status_code == 200
        assert client.get("/lab/paper").status_code == 200
        assert client.get("/critical").status_code == 200
        home = client.get("/").text
        assert "오늘 할 일" in home and "조직검체 장부 열기" in home
        assert "혈액검체 장부 열기" in home and "critical-alert" not in home


def source_order(engine, case_id, ref="TEST-LAB-0101", *, chart="T-L0101", name="테스트혈액",
                 day=date(2026, 11, 5), kinds=("일반검진6종",)):
    now = FixedClock().now()
    with engine.begin() as db:
        db.execute(lab_orders.insert().values(id=case_id, chart_no=chart, patient_name=name, received_date=day,
                   exam_kinds=kinds, report_ref=ref, created_at=now, updated_at=now))


def ordered_intake(client, token, **changes):
    case_id = uuid4()
    source_order(client.app.state.lab_service._store.engine, case_id)
    return lab_intake(client, token, intake_id=str(case_id), report_ref="TEST-LAB-0101", **changes)


def lab_intake(client, token, *, repeat=False, **changes):
    data = {"csrf_token": token, "intake_id": str(uuid4()), "chart_no": "T-L0101", "patient_name": "테스트혈액",
            "received_date": "2026-11-05", "exam_kinds": ["일반검진6종"], "sex": "F", "age": "45"}
    data.update(changes)
    if "request_id" not in data:
        data.update(request_fields(client, "/lab/cases"))
    response = client.post("/lab/cases", data=data, follow_redirects=False)
    if repeat and response.status_code == 409 and "confirm_repeat" in response.text:
        data["confirm_repeat"] = re.search(r'name="confirm_repeat" value="([^"]+)"', response.text).group(1)
        return client.post("/lab/cases", data=data, follow_redirects=False)
    return response


def lab_result(client, token, case_id, **changes):
    data = {"csrf_token": token, "version": 1, "received_date": "2026-11-05", "exam_kinds": ["일반검진6종"],
            "report_ref": "TEST-LAB-0101", "report_date": "2026-11-05",
            "item_name": ["AST"], "item_value": ["52"], "item_flag": ["H"], "entered_by": "FORGED"}
    data.update(changes)
    return client.post(f"/lab/cases/{case_id}/result", data=data, follow_redirects=False)


def test_lab_persistent_workflow_survives_new_service_and_ignores_forged_staff(parts, clock):
    app, auth, _, service = parts
    make_staff(auth, "labdoctor", ["DOCTOR"])
    with client_for(app) as client:
        login(client, "labdoctor")
        token = csrf(client)
        response = ordered_intake(client, token)
        assert response.status_code == 303
        case = app.state.lab_service.snapshot()["cases"][0]
        assert case.registered_by == "labdoctor" and case.stage == "RESULT_PENDING"
        assert lab_result(client, token, case.id).status_code == 303
        assert client.post(f"/lab/cases/{case.id}/mark-critical", data={"csrf_token": token,
                           "version": 2, "critical_items": ["AST"], "marked_by": "FORGED"}).status_code == 200
        assert "원장 보고 대기 1건" in client.get("/critical").text
        assert client.post(f"/lab/cases/{case.id}/check", data={"csrf_token": token, "version": 3}).status_code == 400
        assert client.post(f"/lab/cases/{case.id}/report-critical", data={"csrf_token": token,
                           "version": 3, "reported_items": ["AST"], "reported_by": "FORGED", "back": "critical"}, follow_redirects=False).status_code == 303
        assert client.post(f"/lab/cases/{case.id}/check", data={"csrf_token": token,
                           "version": 4, "checked_by": "FORGED", "followup_note": "테스트 대조 완료"}).status_code == 200
        restarted = LabDashboardService(clock=clock, store=PostgresLabStore(service.engine))
        [saved] = restarted.snapshot()["cases"]
        assert saved.id == case.id and saved.stage == "DONE"
        assert {saved.registered_by, saved.result_entered_by, saved.critical_marked_by,
                saved.critical_reported_by, saved.checked_by} == {"labdoctor"}
        assert saved.record.items[0].value == "52" and saved.version == 5
        page = client.get("/lab/paper").text
        assert "AST 52 H" in page and "테스트 대조 완료" in page
        assert client.post("/lab/reset", data={"csrf_token": token}).status_code == 403
        assert restarted.snapshot()["total"] == 1


def test_lab_reuses_patient_and_rejects_name_or_receipt_conflicts(parts):
    app, auth, _, service = parts
    service.register("BIOPSY", "T-L0101", "테스트혈액", date(2026, 11, 5),
                     procedure_type="stomach", specimen_count="1")
    make_staff(auth, "labadmin", ["ADMIN"])
    with client_for(app) as client:
        login(client, "labadmin")
        token = csrf(client)
        assert lab_intake(client, token, patient_name="테스트다른이름").status_code == 409
        assert app.state.lab_service.snapshot()["total"] == 0
        assert ordered_intake(client, token).status_code == 303
        assert lab_intake(client, token, chart_no="T-L0102").status_code == 303
        first, second = sorted(app.state.lab_service.snapshot()["cases"], key=lambda c: c.record.chart_no)
        assert lab_result(client, token, first.id).status_code == 303
        assert lab_result(client, token, second.id).status_code == 409
        assert app.state.lab_service.snapshot(selected_id=second.id)["selected"].stage == "RESULT_PENDING"
        with service.engine.connect() as connected:
            assert connected.execute(text("SELECT count(*) FROM patients WHERE chart_no = 'T-L0101'")).scalar() == 1


@pytest.mark.parametrize("operation,target", [("register", "lab_entry"), ("result", "lab_result"),
    ("mark", "lab_critical_mark"), ("report", "lab_critical_report"), ("check", "lab_check")])
def test_lab_audit_failure_rolls_back_changes(parts, monkeypatch, operation, target):
    app, auth, logger, service = parts
    make_staff(auth, "atomiclab", ["DOCTOR"])
    lab = app.state.lab_service
    with client_for(app) as client:
        login(client, "atomiclab")
        token = csrf(client)
        if operation != "register":
            ordered_intake(client, token)
            case = lab.snapshot()["cases"][0]
            if operation in {"mark", "report", "check"}:
                lab_result(client, token, case.id)
            if operation == "report":
                lab.mark_critical(case.id, ["AST"], "atomiclab", version=2)
            if operation == "check":
                lab.mark_critical(case.id, [], "atomiclab", version=2, none=True)
        # 폼 발급 GET의 목록 조회 감사는 실패시킬 접수 트랜잭션보다 먼저 확정된다.
        if operation == "register":
            fields = request_fields(client, "/lab/cases")
        before = lab.snapshot()
        history = logs(service.engine)
        failures = []
        original = logger.record
        def fail(**kwargs):
            original(**kwargs)
            if kwargs["target_type"] == target:
                failures.append(target)
                raise RuntimeError("SYNTHETIC_AUDIT_FAILURE")
        monkeypatch.setattr(logger, "record", fail)
        if operation == "register":
            failed = lab_intake(client, token, **fields)
            assert failed.status_code == 500 and "SYNTHETIC_AUDIT_FAILURE" not in failed.text
        else:
            if operation == "result":
                response = lab_result(client, token, case.id)
            else:
                suffix = {"mark": "mark-critical", "report": "report-critical", "check": "check"}[operation]
                response = client.post(f"/lab/cases/{case.id}/{suffix}", data={"csrf_token": token,
                                       "critical_items": ["AST"], "reported_items": ["AST"],
                                       "version": 2 if operation == "mark" else 3})
            assert response.status_code == 500 and "SYNTHETIC_AUDIT_FAILURE" not in response.text
            check_recovery(client, response, f"/lab?selected_id={case.id}")
        assert failures == [target] and logs(service.engine) == history
        assert lab.snapshot()["cases"] == before["cases"]


def test_lab_nurse_can_register_but_not_result_and_repeat_intake_is_idempotent(parts):
    from uuid import uuid4
    app, auth, _, _ = parts
    make_staff(auth, "labnurse", ["NURSE"])
    with client_for(app) as client:
        login(client, "labnurse")
        token = csrf(client)
        intake_id = str(uuid4())
        fields = request_fields(client, "/lab/cases")
        assert lab_intake(client, token, intake_id=intake_id, **fields).status_code == 303
        assert lab_intake(client, token, intake_id=intake_id, **fields).status_code == 303
        assert lab_intake(client, token, intake_id=intake_id).status_code == 409
        assert app.state.lab_service.snapshot()["total"] == 1
        case = app.state.lab_service.snapshot()["cases"][0]
        assert lab_result(client, token, case.id).status_code == 403
        assert "조회 가능한 기록" in client.get(f"/lab?selected_id={case.id}").text
        assert client.post("/lab/cases", data={"chart_no": "T-L0103"}).status_code == 403


@pytest.mark.parametrize("persistent", [False, True], ids=["memory", "postgres"])
def test_lab_serializes_result_through_audit_and_commit(request, clock, persistent):
    order = LabOrder(uuid4(), "T-L0101", "테스트혈액", date(2026, 11, 5), ("일반검진6종",), "TEST-LAB-FIRST")
    if persistent:
        store = PostgresLabStore(request.getfixturevalue("clean"))
        source_order(store.engine, order.id, order.report_ref)
    else:
        store = MemoryLabStore((order,))
    lab = LabDashboardService(clock=clock, store=store)
    day = date(2026, 11, 5)
    case_id = lab.register(intake_id=order.id, report_ref=order.report_ref,
                           chart_no="T-L0101", patient_name="테스트혈액", received_date=day,
                           exam_kinds=["일반검진6종"], registered_by="테스트접수")
    wrote_result = Event()
    second_started = Event()
    finish_audit = Event()

    def save_first():
        with lab.transaction():
            lab.enter_result(case_id, version=1, report_ref="TEST-LAB-FIRST", report_date=day,
                             rows=[("AST", "52", "H")], qualitative={}, no_flagged=False, entered_by="테스트직원1")
            wrote_result.set()
            assert finish_audit.wait(10)
            assert lab.subject_of(case_id) == "T-L0101"

    def save_second():
        second_started.set()
        from app.kernel.web import UserError
        with pytest.raises(UserError) as error:
            with lab.transaction():
                lab.enter_result(case_id, version=1, report_ref="TEST-LAB-SECOND", report_date=day,
                                 rows=[("AST", "53", "H")], qualitative={}, no_flagged=False, entered_by="테스트직원2")
        return error.value.status_code

    with ThreadPoolExecutor(max_workers=2) as executor:
        first = executor.submit(save_first)
        try:
            assert wrote_result.wait(10)
            # 첫 요청이 접속기록을 남기기 전에 다른 요청에 서비스 잠금이 넘어가면 안 된다.
            acquired = lab._lock.acquire(blocking=False)
            if acquired:
                lab._lock.release()
            assert not acquired
            second = executor.submit(save_second)
            assert second_started.wait(10)
        finally:
            finish_audit.set()
        first.result(timeout=10)
        assert second.result(timeout=10) == 409
    assert lab.case(case_id).record.report_ref == "TEST-LAB-FIRST"


def test_lab_optimistic_updates_do_not_overwrite_concurrent_change(parts, clock):
    app, _, _, service = parts
    lab = app.state.lab_service
    case_id = lab.register(chart_no="T-L0101", patient_name="테스트혈액", received_date=date(2026, 11, 5),
                           exam_kinds=["일반검진6종"], registered_by="테스트계정")
    before = lab.snapshot(selected_id=case_id)["selected"]
    store = PostgresLabStore(service.engine)
    store.write(replace(before, checked_by="FIRST"), clock.now(), before.version)
    from app.kernel.web import UserError
    with pytest.raises(UserError) as error:
        store.write(replace(before, checked_by="SECOND"), clock.now(), before.version)
    assert error.value.status_code == 409
    assert lab.snapshot(selected_id=case_id)["selected"].checked_by == "FIRST"


def test_lab_migration_can_downgrade_and_upgrade_again(clean):
    command.downgrade(alembic_config(), "0004_rules_tasks")
    assert "lab_cases" not in inspect(clean).get_table_names()
    command.upgrade(alembic_config(), "head")
    assert "lab_cases" in inspect(clean).get_table_names()


@pytest.mark.parametrize("flag", ["H", "L"])
@pytest.mark.parametrize("column", ["Hb 13.8 g/dL", "D1890 28 U/L", "REPORT_REF:", "REPORT_REF: TEST-PDF-0001"])
def test_pdf_mixed_flag_cannot_commit_or_create_success_log(parts, flag, column):
    from pdf_helpers import TEXT, pdf_bytes
    app, auth, _, service = parts
    make_staff(auth, "pdfadmin", ["ADMIN"])
    with client_for(app) as client:
        login(client, "pdfadmin")
        token = csrf(client)
        receipt = uuid4()
        source_order(service.engine, receipt, "TEST-PDF-0001", chart="T-PDF0001", name="테스트PDF",
                     kinds=("일반검진6종", "추가b형간염", "추가c형간염"))
        lab_intake(client, token, intake_id=str(receipt), report_ref="TEST-PDF-0001",
                   chart_no="T-PDF0001", patient_name="테스트PDF",
                   exam_kinds=["일반검진6종", "추가b형간염", "추가c형간염"])
        case = app.state.lab_service.snapshot()["cases"][0]
        assert case.record.report_ref == "TEST-PDF-0001"
        content = TEXT.replace("Hb 13.8 g/dL", "CHOL 220 mg/dL")
        if column.startswith("REPORT_REF:"):
            content = content.replace("REPORT_REF: TEST-PDF-0001", f"{column} {flag}")
        else:
            content = content.replace("CHOL 220 mg/dL", f"CHOL 220 mg/dL\n{flag}    {column}")
        response = client.post(f"/lab/pdf/preview/{case.id}", data={"csrf_token": token},
                               files={"file": ("synthetic.pdf", pdf_bytes(content))}, follow_redirects=False)
        assert response.status_code == 303
        location = response.headers["location"]
        page = client.get(location)
        assert page.status_code == 200 and "저장할 수 없습니다" in page.text
        assert "수기 입력으로 돌아가기" in page.text and "/lab/pdf/commit/" not in page.text
        path = "/lab/pdf/commit/" + location.rsplit("/", 1)[1]
        blocked = client.post(path, data={"csrf_token": token, "acknowledged": "1"})
        assert blocked.status_code == 422 and f'href="/lab?selected_id={case.id}"' in blocked.text
        assert app.state.lab_service.case(case.id) == case
        assert not any(row.target_type == "lab_pdf_commit" and row.outcome == "OK" for row in logs(service.engine))


def test_pdf_confirmation_audit_failure_rolls_back_and_preserves_preview(parts, monkeypatch):
    from pdf_helpers import TEXT, pdf_bytes
    app, auth, logger, service = parts
    make_staff(auth, "pdfadmin", ["ADMIN"])
    with client_for(app) as client:
        login(client, "pdfadmin")
        token = csrf(client)
        receipt = uuid4()
        source_order(service.engine, receipt, "TEST-PDF-0001", chart="T-PDF0001", name="테스트PDF",
                     kinds=("일반검진6종", "추가b형간염", "추가c형간염"))
        lab_intake(client, token, intake_id=str(receipt), report_ref="TEST-PDF-0001",
                   chart_no="T-PDF0001", patient_name="테스트PDF",
                   exam_kinds=["일반검진6종", "추가b형간염", "추가c형간염"])
        case = app.state.lab_service.snapshot()["cases"][0]
        content = TEXT + "CHOL 220 mg/dL L\nD1890 28 U/L H\n"
        response = client.post(f"/lab/pdf/preview/{case.id}", data={"csrf_token": token},
                               files={"file": ("synthetic.pdf", pdf_bytes(content))}, follow_redirects=False)
        assert response.status_code == 303
        preview_token = response.headers["location"].rsplit("/", 1)[1]
        path = f"/lab/pdf/commit/{preview_token}"
        original = logger.record
        def fail(**kwargs):
            original(**kwargs)
            if kwargs["target_type"] == "lab_pdf_commit":
                raise RuntimeError("SYNTHETIC_AUDIT_FAILURE")
        monkeypatch.setattr(logger, "record", fail)
        history = logs(service.engine)
        failed = client.post(path, data={"csrf_token": token, "acknowledged": "1"})
        assert failed.status_code == 500 and "SYNTHETIC_AUDIT_FAILURE" not in failed.text
        check_recovery(client, failed, f"/lab?selected_id={case.id}")
        assert logs(service.engine) == history
        assert app.state.lab_service.case(case.id) == case
        assert client.get(response.headers["location"]).status_code == 200
        monkeypatch.setattr(logger, "record", original)
        assert client.post(path, data={"csrf_token": token, "acknowledged": "1"}).status_code == 200
        assert app.state.lab_service.case(case.id).result_entered_by == "pdfadmin"
        assert app.state.lab_service.case(case.id).version == 2
        items = app.state.lab_service.case(case.id).record.items
        assert [(i.name, i.value, i.flag) for i in items if i.flag] == [
            ("AST", "52", "H"), ("CHOL", "220", "L"), ("GGT", "28", "H")]
        assert sum(row.target_type == "lab_pdf_commit" and row.outcome == "OK" for row in logs(service.engine)) == 1


# ---------- 접속 대역 제한 (고시 제6조①)

def test_outside_network_is_denied_and_logged(parts, clean):
    app, auth, _, _ = parts
    make_staff(auth, "admin1", ["ADMIN"])
    with client_for(app, client=("10.0.0.5", 50000)) as client:
        response = client.get("/login")
        assert response.status_code == 403
        assert "10.0.0.5" not in response.text and "원내 업무 PC" in response.text
        # 헤더로 원내 주소를 사칭해도 통과하지 못하고 로그인도 시도할 수 없다.
        spoofed = client.post("/login", data={"username": "admin1", "password": PASSWORD},
                              headers={"X-Forwarded-For": "192.168.0.20"}, follow_redirects=False)
        assert spoofed.status_code == 403 and "coriops_session" not in spoofed.cookies
    denied = [row for row in logs(clean) if row.target_type == "network"]
    assert len(denied) == 2
    assert {(row.action, row.outcome, row.client_ip, row.actor_label) for row in denied} == {
        ("DENIED", "DENIED", "10.0.0.5", "anonymous")}


def test_office_pc_address_is_recorded_in_access_log(parts, clean):
    app, auth, _, _ = parts
    make_staff(auth, "admin1", ["ADMIN"])
    with client_for(app) as client:
        assert login(client, "admin1").status_code == 303
    assert logs(clean)[-1].client_ip == OFFICE_PC[0]


def test_https_rehearsal_checks_source_before_login_and_logs_denials(parts, clean, monkeypatch):
    _, auth, logger, service = parts
    make_staff(auth, "admin1", ["ADMIN"])
    monkeypatch.setenv("CORIOPS_NETWORK_MODE", "https-rehearsal")
    with pytest.raises(ValueError):
        create_app(ManualDashboardService())
    app = create_app(service, auth=auth, access_log=logger)
    proxy, pc = "198.51.100.2", "192.0.2.20"
    headers = {"X-Forwarded-For": pc, "X-Forwarded-Host": "nexus.test", "X-Forwarded-Proto": "https",
               "Origin": "https://nexus.test"}
    denied = []
    for peer, changes, recorded in [
        (pc, {}, pc), ("192.0.2.42", {}, "192.0.2.42"),
        (proxy, {"X-Forwarded-For": "192.0.2.42"}, "192.0.2.42"),
        (proxy, {"X-Forwarded-For": "bad"}, proxy), (proxy, {"X-Forwarded-For": f"192.0.2.42, {pc}"}, proxy),
        (proxy, {"X-Forwarded-For": proxy}, proxy), (proxy, {"X-Forwarded-Proto": "http"}, pc),
        (proxy, {"Host": "localhost"}, pc), (proxy, {"Host": "nexus.test:8000"}, pc),
        (proxy, {"X-Forwarded-Host": "other.test"}, pc), (proxy, {"Origin": "null"}, pc),
        (proxy, {"Origin": "http://nexus.test"}, pc), (proxy, {"Origin": "https://other.test"}, pc),
        (proxy, {"Forwarded": "for=192.0.2.42"}, pc), (proxy, {"X-Real-IP": "192.0.2.42"}, pc),
    ]:
        with TestClient(app, base_url="http://nexus.test", client=(peer, 50000), headers=headers | changes) as client:
            response = login(client, "admin1")
            assert response.status_code == 403 and "set-cookie" not in response.headers
            assert response.headers["cache-control"] == "no-store"
        denied.append(recorded)
    assert [(r.action, r.target_type, r.client_ip) for r in logs(clean)] == [
        ("DENIED", "network", address) for address in denied]
    with TestClient(app, base_url="http://nexus.test", client=(proxy, 50000), headers=headers) as client:
        response = login(client, "admin1")
        assert response.status_code == 303
        assert all(flag in response.headers["set-cookie"].lower() for flag in ("secure", "httponly", "samesite=strict"))
        assert logs(clean)[-1].client_ip == pc


def test_external_checkpoint_uses_verified_prefix_without_personal_fields(clean, clock, tmp_path):
    from app.kernel.database import transaction
    from scripts.audit_checkpoint import compare, issue, parse, store

    logger = AccessLogger(clean, clock)
    assert compare(logger, "") == "NO_BASELINE"
    with pytest.raises(ValueError):
        issue(logger)
    args = dict(actor_id=None, actor_label="합성담당", client_ip="127.0.0.1", action="VIEW",
                target_type="test", subjects=["T-0012"])
    logger.record(**args)
    baseline = issue(logger)
    assert set(parse(baseline)) == {"count", "last_hash"}
    assert all(value not in baseline for value in ("합성담당", "127.0.0.1", "T-0012", "VIEW"))
    exports = tmp_path / "exports"
    exports.mkdir()
    approval = tmp_path / "approved.txt"
    approval.write_text(str(exports), encoding="utf-8")
    with pytest.raises(ValueError, match="CHECKPOINT_NOT_ISOLATED"):
        store(exports / "first.json", baseline, approval)
    target = tmp_path / "first.json"
    store(target, baseline, approval)
    assert compare(logger, target.read_text()) == "MATCH"
    with pytest.raises(FileExistsError):
        store(target, baseline, approval)
    logger.record(**args)
    assert compare(logger, baseline) == "APPENDED"
    assert compare(logger, compare(logger, baseline, advance=True)) == "MATCH"
    # 합성 트랜잭션에서 3번째 행까지 고정한 뒤 2행 상태로 되돌려 끝부분 누락을 재현한다.
    with pytest.raises(RuntimeError, match="synthetic rollback"):
        with transaction(clean):
            logger.record(**args)
            later = issue(logger)
            raise RuntimeError("synthetic rollback")
    assert compare(logger, later) == "TAIL_MISSING"
    assert compare(logger, baseline.replace('"count": 1', '"count": 2')) == "MISMATCH"
    for invalid in ("{}", "null", "broken", '{"count":true,"last_hash":"x"}'):
        assert compare(logger, invalid) == "INVALID_BASELINE"


@pytest.mark.parametrize("ledger", ["tissue", "clo"])
def test_reconcile_inclusive_range_across_months_and_audit(parts, ledger):
    app, auth, logger, service = parts
    make_staff(auth, "compareoffice", ["ADMIN"])
    make_staff(auth, "comparenurse", ["NURSE"])
    days = [date(2026, 10, 31) + timedelta(days=i) for i in range(3)]
    rows = [biopsy_row(day, f"T80000{i}", f"T-800{i}", "합성대조", reported=day, count=2) if ledger == "tissue"
            else [day, f"T-800{i}", "합성대조", "F", "+"] for i, day in enumerate(days)]
    content = period_book(ledger, rows)
    assert service.commit_import(service.preview_import(content, ledger)) == 3
    before = service._store.entries()
    for lost in ([0, 1, 2], [0], [1], [2], []):
        # 경계 날짜를 포함해 하루의 전 행이 없어져도 대상 기간은 달라지지 않는다.
        remaining = [r for i, r in enumerate(rows) if i not in lost]
        result = service.reconcile(period_book(ledger, remaining[:1], remaining[1:]), ledger, days[0], days[2])
        assert {item["entry"].exam_date for item in result["missing"]} == {days[i] for i in lost}
        assert (result["db_total"], result["same_total"], result["missing_total"]) == (3, 3 - len(lost), len(lost))
        assert result["new_total"] == result["difference_total"] == 0
        assert not result["incomplete"]

    # 원본과 정정본의 순서·시트가 바뀌어도 어느 쪽도 동일·차이·누락으로 확정하지 않는다.
    corrected = rows[0].copy()
    if ledger == "tissue":
        corrected[10] = 4
    else:
        corrected[4] = "-"
    field = "검체수량" if ledger == "tissue" else "CLO결과"
    for pair in ([rows[0], corrected], [corrected, rows[0]]):
        for sheets in ([pair], [[pair[0]], [pair[1]]]):
            result = service.reconcile(period_book(ledger, *sheets), ledger, days[0], days[0])
            assert result["incomplete"] and result["pending_total"] == 1
            assert result["same_total"] == result["difference_total"] == 0
            assert result["new_total"] == result["missing_total"] == result["excel_total"] == 0
            locations = [(issue.sheet, issue.row) for issue in result["issues"] if issue.code == "DUPLICATE_REVIEW"]
            assert locations == [("시트 1", 2), ("시트 1", 3) if len(sheets) == 1 else ("시트 2", 2)]
            assert [issue.column for issue in result["issues"]] == [field, field]
    data = {"ledger": ledger, "start": days[0].isoformat(), "end": days[0].isoformat()}
    files = {"ledger_file": ("합성.xlsx", period_book(ledger, []))}
    with client_for(app) as client:
        login(client, "comparenurse")
        assert client.post("/ledger/reconcile", data={**data, "csrf_token": csrf(client)}, files=files).status_code == 403
    with client_for(app) as client:
        login(client, "compareoffice")
        data["csrf_token"] = csrf(client)
        page = client.post("/ledger/reconcile", data=data, files=files)
        assert page.status_code == 200 and "DB에만 1건" in page.text and "합성대조" not in page.text
        assert '/ledger/import/commit' not in page.text and 'name="token"' not in page.text
        entry = next(e for e in before if e.exam_date == days[0])
        path = "/dashboard" if ledger == "tissue" else "/clo"
        link = f"{path}?selected_id={entry.id}"
        assert link in page.text and "합성대조" in client.get(link).text
        assert [(log.action, log.subject_ref) for log in logs(service.engine)
                if log.target_type == "excel_reconcile"] == [("LIST", str(entry.patient_id))]
        duplicate = period_book(ledger, [rows[0], corrected])
        held = client.post("/ledger/reconcile", data=data, files={"ledger_file": ("합성.xlsx", duplicate)})
        assert "DB 대조 보류 1건" in held.text and "시트 1 2행" in held.text and "시트 1 3행" in held.text
        assert held.text.count(f"<td>{field}</td>") == 2 and "합성1" not in held.text
        assert "합성대조" not in held.text and "/ledger/import/commit" not in held.text
        assert logs(service.engine)[-1].target_type == "excel_reconcile"
    assert service._store.entries() == before


def test_reconcile_duplicate_ref_holds_db_before_numberless_row_in_any_order(parts):
    app, auth, _, service = parts
    day = date(2026, 10, 31)
    original = biopsy_row(day, "T870001", "T-8700", "합성보류", kind="colon", reported=day, count=2)
    corrected = original.copy()
    corrected[10] = 4
    blank = original.copy()
    blank[1] = ""
    assert service.commit_import(service.preview_import(period_book("tissue", [original]), "tissue")) == 1
    before = service._store.entries()
    for rows in permutations((original, corrected, blank)):
        for sheets in ([rows], [rows[:1], rows[1:]], [[r] for r in rows]):
            result = service.reconcile(period_book("tissue", *sheets), "tissue", day, day)
            assert result["incomplete"] and result["pending_total"] == 1
            assert result["same_total"] == result["difference_total"] == result["excel_total"] == 0
            assert result["missing_total"] == result["new_total"] == 0
            expected = []
            for number, group in enumerate(sheets, 1):
                counts = result["sheets"][number - 1]["counts"]
                assert counts["duplicates"] == len(group) - group.count(blank)
                assert counts["invalid"] == group.count(blank)
                for position, row in enumerate(group, 2):
                    code, field = ("AMBIGUOUS", "") if row is blank else ("DUPLICATE_REVIEW", "검체수량")
                    expected.append((f"시트 {number}", position, code, field))
            assert [(i.sheet, i.row, i.code, i.column) for i in result["issues"]] == expected

    make_staff(auth, "holdoffice", ["ADMIN"])
    with client_for(app) as client:
        login(client, "holdoffice")
        data = {"ledger": "tissue", "start": day.isoformat(), "end": day.isoformat(), "csrf_token": csrf(client)}
        files = {"ledger_file": ("합성.xlsx", period_book("tissue", [blank], [original, corrected]))}
        page = client.post("/ledger/reconcile", data=data, files=files)
        assert page.status_code == 200 and "대조 미완료" in page.text and "DB 대조 보류 1건" in page.text
        assert "동일 0건 · 차이 0건" in page.text and "시트 1 2행" in page.text and "보류된 건" in page.text
        for marker in ("합성보류", "T870001", "T-8700", "합성1", "합성2", "/ledger/import/commit", 'name="token"'):
            assert marker not in page.text
    assert service._store.entries() == before and not service._previews


def test_blood_recovery_previous_month_duplicate_and_recheck(parts, clock):
    _, _, _, service = parts
    lab = LabDashboardService(clock=clock, store=PostgresLabStore(service.engine))
    original = date(2026, 10, 31)
    intake = dict(chart_no="T-8800", patient_name="합성보충", received_date=original,
                  exam_kinds=["일반검진6종"], registered_by="테스트접수")
    case_id = uuid4()
    source_order(service.engine, case_id, "T880001", chart="T-8800", name="합성보충", day=original)
    intake["report_ref"] = "T880001"
    assert lab.register(**intake, intake_id=case_id) == case_id
    assert lab.register(**intake, intake_id=case_id) == case_id
    assert not lab.paper_snapshot()["rows"]
    report = dict(version=1, report_ref="T880001", report_date=date(2026, 11, 2), rows=[], qualitative={},
                  no_flagged=True, entered_by="테스트입력")
    lab.enter_result(case_id, **report)
    from app.kernel.web import UserError
    with pytest.raises(UserError) as error:
        lab.enter_result(case_id, **{**report, "report_date": date(2026, 11, 3)})
    assert error.value.status_code == 409
    lab.mark_critical(case_id, [], "테스트재확인", version=2, none=True)
    lab.check(case_id, "테스트재확인", version=3)
    snapshot = lab.paper_snapshot(original, date(2026, 11, 5))
    assert len(snapshot["rows"]) == 1 and len(snapshot["headers"]) == 13
    values = snapshot["rows"][0]["values"]
    assert (values[0], values[7], values[10]) == (original, None, report["report_date"])
    assert snapshot["cases"][0].checked_by == "테스트재확인"


def test_excel_sheet_names_never_reach_responses_or_audit_and_commit_remains_one_time(parts):
    app, auth, _, service = parts
    make_staff(auth, "sheetoffice", ["ADMIN"])
    marker = "합성시트명표식"
    book = Workbook()
    book.active.title = marker + "요약"
    book.active.append(["합성통계"])
    sheet = book.create_sheet(marker + "장부")
    sheet.append(["검사일", "차트번호", "수진자명", "성별", "CLO결과"])
    sheet.append([date(2026, 10, 31), "T-8610", "합성접수", "F", "+"])
    sheet.append(["합성날짜오류", "T-8611", "합성제외", "M", "-"])
    buf = BytesIO()
    book.save(buf)
    files = {"ledger_file": ("합성.xlsx", buf.getvalue())}
    with client_for(app) as client:
        login(client, "sheetoffice")
        token = csrf(client)
        data = {"csrf_token": token, "ledger": "clo"}
        preview = client.post("/ledger/import/preview", data=data, files=files)
        assert preview.status_code == 200 and "읽지 않은 시트: 시트 1" in preview.text and "시트 2 3행" in preview.text
        assert "전체 저장 보류" in preview.text and 'name="token"' not in preview.text
        sheet.delete_rows(3)
        valid = BytesIO()
        book.save(valid)
        good = client.post("/ledger/import/preview", data=data, files={"ledger_file": ("합성.xlsx", valid.getvalue())})
        commit = {"csrf_token": token, "token": import_token(good)}
        check = client.post("/ledger/reconcile", data={**data, "start": "2026-10-31", "end": "2026-10-31"}, files=files)
        assert "시트 2 2행" in check.text and "시트 2 3행" in check.text
        assert "대조 미완료" in check.text and 'name="token"' not in check.text and not service._store.entries()
        saved = client.post("/ledger/import/commit", data=commit)
        reused = client.post("/ledger/import/commit", data=commit)
        assert saved.status_code == 200 and reused.status_code == 410
        assert all(marker not in response.text for response in (check, preview, saved, reused))
        assert len(service._store.entries()) == 1 and service._store.imports()[0].sheet_counts == {"시트 2": 1}
    assert all(marker not in str(value) for record in logs(service.engine) for value in record)


# ---------- 엑셀 게시 중단과 복구


def _kill_export(case, actor, request_id, folder, phase):
    """부모와 다른 엔진·프로세스에서 실제 일반 시트를 만들고 finally 없이 종료한다."""
    from openpyxl.worksheet import _writer

    def reject_xml():
        raise AssertionError("SHARED_TEMP_XML")

    _writer.create_temporary_file = reject_xml
    clock = FixedClock()
    store = PostgresStore()
    service = ManualDashboardService(clock=clock, store=store, export_dir=folder)
    source = manual_dashboard.ExportAudit(AccessLogger(service.engine, clock), "crashdoctor", "local", request_id)
    link, fdopen = os.link, os.fdopen

    def at_link(*args, **kwargs):
        if phase == "after_link":
            link(*args, **kwargs)
        os.kill(os.getpid(), signal.SIGKILL)

    def at_write(fd, mode):
        stream = fdopen(fd, mode)
        write = stream.write

        def partial(data):
            write(data[:100])
            stream.flush()
            os.kill(os.getpid(), signal.SIGKILL)

        stream.write = partial
        return stream

    if phase == "partial":
        os.fdopen = at_write
    else:
        os.link = at_link
    if case == "followups":
        service.export_followups(actor_id=actor, source=source)
    elif case == "paper":
        service.export_paper("specimen", actor_id=actor, source=source)
    else:
        service.export(actor_id=actor, source=source)


@pytest.mark.parametrize("case", ["tissue", "followups", "paper"])
@pytest.mark.parametrize("phase", ["partial", "before_link", "after_link"])
def test_killed_export_is_private_or_complete_and_retry_stops(parts, clean, clock, tmp_path, case, phase):
    _, auth, logger, service = parts
    actor = make_staff(auth, "crashdoctor", ["DOCTOR"])
    path, data = _export_case(service, case, actor)
    request_id = UUID(data["request_id"])
    foreign = tmp_path / ".coriops-unverified"
    foreign.mkdir()
    (foreign / "pending").write_bytes(b"KEEP")
    child = multiprocessing.get_context("spawn").Process(
        target=_kill_export, args=(case, actor, request_id, tmp_path, phase))
    child.start()
    child.join(timeout=30)
    if child.is_alive():
        child.kill()
        child.join()
        pytest.fail("출력 중단 지점에 도달하지 못했습니다.")
    assert child.exitcode == -signal.SIGKILL
    restarted = ManualDashboardService(clock=clock, store=PostgresStore(clean), export_dir=tmp_path)
    record, = restarted.unconfirmed_exports()
    assert (record.id, record.actor_id, record.row_count) == (request_id, actor, 2)
    stage, = tmp_path.glob(f".coriops-{request_id}-*")
    pending, = stage.iterdir()
    assert stage.stat().st_mode & 0o777 == 0o700 and pending.stat().st_mode & 0o777 == 0o600
    assert (pending.stat().st_size == 100) == (phase == "partial")
    original = pending.read_bytes()
    copies = list(tmp_path.glob("*.xlsx"))
    if phase == "after_link":
        assert copies == [tmp_path / record.file_name] and copies[0].samefile(pending)
        book = load_workbook(copies[0], read_only=True)
        assert len(list(book.active.values)) >= 3
        book.close()
    else:
        assert not copies
    initial = [row for row in logs(clean) if row.action.startswith("EXPORT")]
    assert [row.outcome for row in initial] == [f"PREPARED:{request_id}"] * 2
    clock.moment += timedelta(seconds=5)
    with client_for(create_app(restarted, auth=auth, access_log=logger)) as client:
        login(client, "crashdoctor")
        data["csrf_token"] = csrf(client)
        for key in (str(request_id), str(uuid4())):
            blocked = client.post(path, data={**data, "request_id": key})
            assert blocked.status_code == 409 and str(tmp_path) not in blocked.text
        assert list(tmp_path.glob("*.xlsx")) == copies
        assert [row for row in logs(clean) if row.action.startswith("EXPORT")] == initial
        assert str(request_id) in client.get("/ledger/excel").text
        # 이전 미확인 번호를 직접 보내도 새로 발행하지 않는다.
        separate = {**data, "request_id": str(uuid4()), "reviewed_id": str(request_id)}
        assert client.post(path, data=separate, follow_redirects=False).status_code == 409
        assert client.post(path, data=separate, follow_redirects=False).status_code == 409
    assert pending.read_bytes() == original and (foreign / "pending").read_bytes() == b"KEEP"
    assert len(list(tmp_path.glob("*.xlsx"))) == len(copies)
    assert restarted.unconfirmed_exports() == [record] and logger.verify()["ok"]


@pytest.mark.parametrize("case", ["tissue", "followups", "paper"])
def test_same_request_in_two_services_and_new_request(parts, clean, clock, tmp_path, case):
    app, auth, logger, service = parts
    actor = make_staff(auth, "twodoctor", ["DOCTOR"])
    path, data = _export_case(service, case, actor)
    other = ManualDashboardService(clock=clock, store=PostgresStore(clean), export_dir=tmp_path)
    with client_for(app) as first, client_for(create_app(other, auth=auth, access_log=logger)) as second:
        for client in (first, second):
            login(client, "twodoctor")
        forms = [{**data, "csrf_token": csrf(client)} for client in (first, second)]
        with ThreadPoolExecutor(max_workers=2) as pool:
            jobs = [pool.submit(c.post, path, data=form, follow_redirects=False)
                    for c, form in zip((first, second), forms)]
            assert sorted(job.result(timeout=15).status_code for job in jobs) == [303, 409]
        clock.moment += timedelta(seconds=10)
        assert first.post(path, data=forms[0], follow_redirects=False).status_code == 409
        assert len(list(tmp_path.iterdir())) == 1 and len(service._store.exports()) == 1
        for invalid in ("", "SYNTHETIC_PRIVATE_TEXT"):
            response = first.post(path, data={**forms[0], "request_id": invalid})
            assert response.status_code == 422 and "SYNTHETIC_PRIVATE_TEXT" not in response.text
        assert first.post(path, data={**forms[0], "request_id": str(uuid4())}).status_code == 409
        new = {**forms[0], "request_id": _issued(service, actor, case),
               "reviewed_id": forms[0]["request_id"], "reason": "CHECK"}
        assert first.post(path, data=new, follow_redirects=False).status_code == 303
    assert len(list(tmp_path.iterdir())) == 2
    assert [r.publication for r in service._store.exports()] == ["PUBLISHED"] * 2
    assert len([r for r in logs(clean) if r.action == "EXPORT_FILE"]) == 2 and logger.verify()["ok"]


@pytest.mark.parametrize("fault", ["wrong_actor", "wrong_count", "unknown", "duplicate", "conflicting",
                                   "extra_invalid", "missing", "subject"])
def test_ambiguous_result_is_one_unconfirmed_row_even_outside_recent(parts, clean, tmp_path, clock, monkeypatch, fault):
    app, auth, logger, service = parts
    actor = make_staff(auth, "resultdoctor", ["DOCTOR"])
    other = make_staff(auth, "anotherdoctor", ["DOCTOR"])
    make_staff(auth, "officer", ["PRIVACY_OFFICER"])
    make_staff(auth, "nurse", ["NURSE"])
    path, data = _export_case(service, "tissue", actor)
    original = logger.record

    def result(**kwargs):
        if kwargs["action"] != "EXPORT_FILE":
            return original(**kwargs)
        if fault == "missing":
            raise OSError("SYNTHETIC_PRIVATE_TEXT")
        if fault in {"duplicate", "conflicting", "extra_invalid"}:
            original(**kwargs)
        changes = {"wrong_actor": {"actor_id": other}, "wrong_count": {"detail_count": 3},
                   "unknown": {"outcome": "UNEXPECTED"}, "subject": {"subjects": [str(uuid4())]},
                   "conflicting": {"outcome": "FAILED"}, "extra_invalid": {"detail_count": 0}}
        original(**{**kwargs, **changes.get(fault, {})})

    with client_for(app) as client:
        login(client, "resultdoctor")
        with monkeypatch.context() as patch:
            patch.setattr(logger, "record", result)
            response = client.post(path, data={**data, "csrf_token": csrf(client)}, follow_redirects=False)
            assert "SYNTHETIC_PRIVATE_TEXT" not in response.text
            assert response.status_code == 503
        record, = service._store.exports()
        assert record.publication is None and record.actor_id == actor
        for _ in range(4):
            clock.moment += timedelta(seconds=1)
            prior = [r.id for r in service._store.exports() if r.scope.startswith("검체관리장부")]
            source = manual_dashboard.ExportAudit(logger, "resultdoctor", "local", UUID(_issued(service, actor, "paper")),
                                                  prior[-1] if prior else None, "CHECK" if prior else "")
            service.export_paper("specimen", actor_id=actor, source=source)
        assert len(service._store.exports()) == 5
        assert record not in service.snapshot()["exports"]
        page = client.get("/ledger/excel").text
        assert "게시 미확인 전체 · 1건" in page and record.file_name in page and str(record.id) in page
        assert client.get("/privacy/unconfirmed-exports").status_code == 403
    for user in ("anotherdoctor", "nurse", "officer"):
        with client_for(app) as client:
            login(client, user)
            assert str(record.id) not in client.get("/ledger/excel").text
            listing = client.get("/privacy/unconfirmed-exports")
            if user == "officer":
                assert listing.status_code == 200 and str(record.id) in listing.text and str(actor) in listing.text
                assert all(x not in listing.text for x in ("합성출력", "T-77", str(tmp_path), record.file_name))
            else:
                assert listing.status_code == 403 and str(record.id) not in listing.text
    assert any(r.action == "LOG_VIEW" and r.target_type == "unconfirmed_exports" for r in logs(clean))
    assert logger.verify()["ok"]


def test_lab_same_day_pdf_cannot_take_another_receipt(parts):
    from pdf_helpers import pdf_bytes
    app, auth, _, service = parts
    make_staff(auth, "pairlab", ["ADMIN"])
    with client_for(app) as client:
        login(client, "pairlab")
        token = csrf(client)
        ids = [uuid4(), uuid4()]
        for case_id, kinds, ref in zip(ids, (["일반검진6종"], ["일반검진6종", "추가b형간염", "추가c형간염"]),
                                       ("TEST-PDF-OTHER", "TEST-PDF-0001")):
            source_order(service.engine, case_id, ref, chart="T-PDF0001", name="테스트PDF", kinds=kinds)
            assert lab_intake(client, token, repeat=True, chart_no="T-PDF0001", patient_name="테스트PDF",
                              exam_kinds=kinds, intake_id=str(case_id), report_ref=ref).status_code == 303
        previews = []
        for case_id in ids:
            response = client.post(f"/lab/pdf/preview/{case_id}", data={"csrf_token": token},
                                   files={"file": ("synthetic.pdf", pdf_bytes())}, follow_redirects=False)
            previews.append(response.headers["location"])
        visible = ["/lab/pdf/commit/" in client.get(path).text for path in previews]
        responses = [client.post(path.replace("/preview/", "/commit/"),
                     data={"csrf_token": token, "acknowledged": "1"}, follow_redirects=False).status_code
                     for path in previews]
        with service.engine.connect() as db:
            received = dict(db.exec_driver_sql("SELECT id, result_received FROM lab_cases").all())
        assert (visible, responses, [received[i] for i in ids]) == ([False, True], [422, 303], [False, True])
        assert sum(row.target_type == "lab_pdf_commit" for row in logs(service.engine)) == 1


def test_lab_two_sessions_failed_review_cannot_close(parts):
    app, auth, logger, service = parts
    make_staff(auth, "reviewera", ["DOCTOR"])
    make_staff(auth, "reviewerb", ["ADMIN"])
    with TestClient(app, base_url="https://testserver", client=OFFICE_PC, raise_server_exceptions=False) as a, \
            client_for(app) as b:
        login(a, "reviewera")
        login(b, "reviewerb")
        ta, tb = csrf(a), csrf(b)
        assert ordered_intake(a, ta).status_code == 303
        [case] = app.state.lab_service.snapshot()["cases"]
        assert lab_result(a, ta, case.id, item_name=["AST", "Hb"], item_flag=["H", "L"],
                          item_value=["52", "8"]).status_code == 303
        base = f"/lab/cases/{case.id}/"
        mark = {"csrf_token": ta, "version": 2, "critical_items": ["Hb"]}
        check = {"csrf_token": tb, "version": 2}
        page = b.get(f"/lab?selected_id={case.id}").text
        assert "위급 여부 미검토" in page and 'name="version" value="2"' in page and base + "check" not in page
        # 검토와 감사 INSERT가 끝난 뒤 실제 PostgreSQL의 최상위 COMMIT에서만 실패시킨다.
        with service.engine.begin() as db:
            db.exec_driver_sql("""
                CREATE FUNCTION synthetic_review_failure() RETURNS trigger LANGUAGE plpgsql AS $$
                BEGIN RAISE EXCEPTION 'SYNTHETIC_COMMIT_FAILURE'; END; $$
            """)
            db.exec_driver_sql("""
                CREATE CONSTRAINT TRIGGER synthetic_fail_at_commit AFTER INSERT ON access_logs
                DEFERRABLE INITIALLY DEFERRED FOR EACH ROW WHEN (NEW.target_type='lab_critical_mark')
                EXECUTE FUNCTION synthetic_review_failure()
            """)
        try:
            assert a.post(base + "mark-critical", data=mark, follow_redirects=False).status_code == 500
        finally:
            with service.engine.begin() as db:
                db.exec_driver_sql("DROP TRIGGER synthetic_fail_at_commit ON access_logs")
                db.exec_driver_sql("DROP FUNCTION synthetic_review_failure()")
        with service.engine.connect() as db:
            assert db.exec_driver_sql("SELECT version, critical_marked_at FROM lab_cases").one() == (2, None)
        assert not any(row.target_type == "lab_critical_mark" for row in logs(service.engine))
        closed = b.post(base + "check", data=check, follow_redirects=False)
        retry = a.post(base + "mark-critical", data=mark, follow_redirects=False)
        assert (closed.status_code, retry.status_code, app.state.lab_service.case(case.id).stage) == (
            400, 303, "CRITICAL_PENDING")
        page = b.get(f"/critical?selected_id={case.id}").text
        assert "선택된 위급 항목 1건" in page and 'name="reported_items" value="Hb"' in page
        assert 'name="reported_items" value="AST"' not in page
        assert b.post(base + "check", data={**check, "version": 3}).status_code == 400
        report = {"csrf_token": tb, "version": 3, "reported_items": ["Hb"]}
        assert b.post(base + "report-critical", data=report, follow_redirects=False).status_code == 303
        assert b.post(base + "check", data=check).status_code == 409  # v2 화면은 v4 확인 불가
        assert b.post(base + "check", data={"csrf_token": tb}).status_code == 409
        assert a.post(base + "mark-critical", data={**mark, "version": 4, "no_critical": "1",
                      "critical_items": []}).status_code == 409
        assert a.post(base + "mark-critical", data={**mark, "version": 4, "critical_items": ["AST", "Hb"]},
                      follow_redirects=False).status_code == 303
        assert b.post(base + "check", data={**check, "version": 4}).status_code == 409
        assert b.post(base + "check", data={**check, "version": 5}).status_code == 409
        assert b.post(base + "check", data={**check, "version": 6}).status_code == 400
        assert b.post(base + "report-critical", data=report).status_code == 409
        assert b.post(base + "report-critical", data={**report, "version": 6}).status_code == 422
        assert "선택된 위급 항목 2건" in b.get(f"/critical?selected_id={case.id}").text
        assert b.post(base + "report-critical", data={**report, "version": 6, "reported_items": ["Hb", "AST"]},
                      follow_redirects=False).status_code == 303
        assert b.post(base + "check", data={**check, "version": 7}, follow_redirects=False).status_code == 303
        with service.engine.connect() as db:
            row = db.exec_driver_sql("SELECT version, reviewed_by, checked_by, review_history FROM lab_cases").one()
            assert row[:3] == (8, "reviewera", "reviewerb")
            assert [(item["action"], item["items"], item["version"]) for item in row.review_history] == [
                ("REVIEW", ["Hb"], 3), ("REPORT", ["Hb"], 4),
                ("REVIEW_STARTED", ["AST", "Hb"], 5), ("REVIEW", ["AST", "Hb"], 6), ("REPORT", ["AST", "Hb"], 7)]
        assert [r.detail_count for r in logs(service.engine) if r.target_type == "lab_critical_report"] == [1, 2]
        assert sum(r.target_type == "lab_check" for r in logs(service.engine)) == 1
        assert logger.verify()["ok"] and "확인된 기록입니다" in b.get(f"/lab?selected_id={case.id}").text


def test_lab_late_order_repeat_manual_dates_and_reference(parts, monkeypatch):
    app, auth, logger, service = parts
    make_staff(auth, "laborder", ["ADMIN"])
    with client_for(app) as client:
        login(client, "laborder")
        token = csrf(client)
        first, second = uuid4(), uuid4()
        for case_id in (first, second):
            assert lab_intake(client, token, repeat=True, intake_id=str(case_id), received_date="2026-01-01").status_code == 303
        base = f"/lab/cases/{first}/bind-order"
        binding = {"csrf_token": token, "version": 1, "report_ref": "TEST-LAB-0101"}
        assert client.post(base, data=binding).status_code == 422
        assert lab_result(client, token, first, received_date="2026-01-01").status_code == 422
        for case_id, ref in ((first, "TEST-LAB-0101"), (second, "TEST-LAB-0202")):
            source_order(service.engine, case_id, ref, day=date(2026, 1, 1))
        assert client.post(base, data={**binding, "report_ref": "TEST-LAB-0202"}).status_code == 422
        assert client.post(base, data={**binding, "csrf_token": "wrong"}).status_code == 403
        original = logger.record

        def fail(**kwargs):
            original(**kwargs)
            if kwargs["target_type"] == "lab_order":
                raise RuntimeError("SYNTHETIC_BIND_FAILURE")

        with monkeypatch.context() as patch:
            patch.setattr(logger, "record", fail)
            history = logs(service.engine)
            failed = client.post(base, data=binding)
            assert failed.status_code == 500 and "SYNTHETIC_BIND_FAILURE" not in failed.text
            check_recovery(client, failed, f"/lab?selected_id={first}")
            assert logs(service.engine) == history
        assert not app.state.lab_service.case(first).record.report_ref
        for case_id, ref in ((first, "TEST-LAB-0101"), (second, "TEST-LAB-0202")):
            path = f"/lab/cases/{case_id}/bind-order"
            data = {**binding, "report_ref": ref}
            assert client.post(path, data=data, follow_redirects=False).status_code == 303
            assert client.post(path, data=data).status_code == 409
        args = dict(version=2, received_date="2026-01-01")
        assert lab_result(client, token, first, **args, report_date="2025-12-31").status_code == 422
        assert lab_result(client, token, first, **args, exam_kinds=["일반검진9종"]).status_code == 422
        assert lab_result(client, token, first, **args, report_ref="TEST-LAB-0202").status_code == 409
        assert lab_result(client, token, first, **args, report_date="2026-01-01").status_code == 303
        assert lab_result(client, token, second, **args, report_ref="TEST-LAB-0202").status_code == 303
        assert [row.target_type for row in logs(service.engine) if row.target_type in {"lab_order", "lab_result"}] == [
            "lab_order", "lab_order", "lab_result", "lab_result"]


def test_lab_no_critical_is_explicit_and_permission_bound(parts):
    app, auth, _, service = parts
    make_staff(auth, "labmgr", ["ADMIN"])
    make_staff(auth, "labstaff", ["NURSE"])
    with client_for(app) as a, client_for(app) as b:
        login(a, "labmgr")
        login(b, "labstaff")
        ta, tb = csrf(a), csrf(b)
        assert ordered_intake(a, ta).status_code == 303
        [case] = app.state.lab_service.snapshot()["cases"]
        assert lab_result(a, ta, case.id, item_name=[], item_flag=[], item_value=[], no_flagged="1").status_code == 303
        base = f"/lab/cases/{case.id}/"
        data = {"csrf_token": ta, "version": 2}
        for route in ("mark-critical", "report-critical", "check", "bind-order"):
            assert b.post(base + route, data={**data, "csrf_token": tb}).status_code == 403
            assert a.post(base + route, data={**data, "csrf_token": tb}).status_code == 403
        assert a.post(base + "check", data=data).status_code == 400
        assert a.post(base + "mark-critical", data=data).status_code == 422
        assert a.post(base + "mark-critical", data={**data, "no_critical": "1", "marked_by": "FORGED"},
                      follow_redirects=False).status_code == 303
        assert a.post(base + "check", data={**data, "version": 3}, follow_redirects=False).status_code == 303
        saved = LabDashboardService(store=PostgresLabStore(service.engine)).case(case.id)
        assert saved.stage == "DONE" and saved.reviewed_by == "labmgr" and not saved.critical
        assert saved.review_history[0]["items"] == [] and not saved.critical_reported_at


def test_lab_two_connections_review_race(parts, clock, tmp_path):
    app, auth, logger, service = parts
    make_staff(auth, "labone", ["DOCTOR"])
    make_staff(auth, "labtwo", ["ADMIN"])
    other = create_engine(database_url())
    app2 = create_app(ManualDashboardService(clock=clock, store=PostgresStore(other), export_dir=tmp_path),
                      auth=AuthService(other, clock), access_log=AccessLogger(other, clock))
    from threading import Barrier
    barrier = Barrier(2, timeout=10)
    pids = set()

    def before_update(connection, cursor, statement, parameters, context, many):
        if statement.startswith("UPDATE lab_cases"):
            pids.add(connection.connection.driver_connection.info.backend_pid)
            barrier.wait()

    try:
        with client_for(app) as a, client_for(app2) as b:
            login(a, "labone")
            login(b, "labtwo")
            ta, tb = csrf(a), csrf(b)
            assert ordered_intake(a, ta).status_code == 303
            [case] = app.state.lab_service.snapshot()["cases"]
            assert lab_result(a, ta, case.id).status_code == 303
            for engine in (service.engine, other):
                event.listen(engine, "before_cursor_execute", before_update)
            with ThreadPoolExecutor(max_workers=2) as pool:
                path = f"/lab/cases/{case.id}/mark-critical"
                futures = [pool.submit(client.post, path, data={"csrf_token": token, "version": 2, **choice},
                                       follow_redirects=False)
                           for client, token, choice in [(a, ta, {"critical_items": ["AST"]}), (b, tb, {"no_critical": "1"})]]
                assert sorted(f.result(timeout=15).status_code for f in futures) == [303, 409]
            assert len(pids) == 2
            saved = app2.state.lab_service.case(case.id)
            assert saved.version == 3 and len(saved.review_history) == 1 and not saved.checked_at
            assert saved.stage == ("CRITICAL_PENDING" if saved.reviewed_by == "labone" else "CHECK_PENDING")
            assert [r.actor_label for r in logs(other) if r.target_type == "lab_critical_mark"] == [saved.reviewed_by]
            assert logger.verify()["ok"]
    finally:
        for engine in (service.engine, other):
            if event.contains(engine, "before_cursor_execute", before_update):
                event.remove(engine, "before_cursor_execute", before_update)
        other.dispose()


@pytest.mark.parametrize("closed", [False, True])
def test_lab_explicit_hold_before_and_after_check_survives_handover(parts, clock, tmp_path, closed):
    app, auth, logger, service = parts
    for user, role in (("holder", "DOCTOR"), ("nextuser", "ADMIN"), ("reader", "NURSE")):
        make_staff(auth, user, [role])
    with client_for(app) as a, client_for(app) as b, client_for(app) as nurse:
        login(a, "holder")
        login(b, "nextuser")
        login(nurse, "reader")
        path, _, close, _ = ready_for_re_review(a, b, app, service.engine, reported=True)
        if closed:
            assert b.post(path + "check", data=close, follow_redirects=False).status_code == 303
            # 확인이 먼저 확정되면 과거 화면의 보류도 거부한다. 완료 상태를 다시 보고 회신을 등록한다.
            stale = {"version": close["version"], "csrf_token": csrf(a), "confirmed": "1", "reason": "CORRECTION"}
            assert a.post(path + "hold", data=stale).status_code == 409
            assert not any(r.target_type == "lab_hold" for r in logs(service.engine))
        [old] = PostgresLabStore(service.engine).cases()
        form = {"version": old.version, "csrf_token": csrf(a), "confirmed": "1",
                "reason": "LATE_REPLY" if closed else "CORRECTION"}
        # 잘못된 입력이나 선택 해제 시도만으로는 보류를 만들지 않는다.
        assert a.post(path + "mark-critical", data={**form, "no_critical": "1"}).status_code in (400, 409)
        assert PostgresLabStore(service.engine).cases() == [old]
        assert a.post(path + "hold", data={**form, "confirmed": ""}).status_code == 422
        assert a.post(path + "hold", data={**form, "reason": "OTHER"}).status_code == 422
        assert a.post(path + "hold", data={**form, "csrf_token": ""}).status_code == 403
        assert nurse.post(path + "hold", data={**form, "csrf_token": csrf(nurse)}).status_code == 403
        assert a.post(path + "hold", data={**form, "version": 2}).status_code == 409
        assert a.post(path + "hold", data=form, follow_redirects=False).status_code == 303
        assert a.post(path + "hold", data=form).status_code == 409
        assert b.post(path + "check", data=close).status_code == 409
        assert b.post(path + "check", data={**close, "version": old.version + 1}).status_code == 409
        assert "회차 보류" in nurse.get("/").text and path + "hold" not in nurse.get("/lab").text
        make_staff(auth, "holdprivacy", ["PRIVACY_OFFICER"])
        with client_for(app) as privacy:
            login(privacy, "holdprivacy")
            assert "회차 보류" not in privacy.get("/").text
            assert privacy.get("/lab?stage=HELD").status_code == 403
    other = create_engine(database_url())
    try:
        restarted = create_app(ManualDashboardService(clock=clock, store=PostgresStore(other), export_dir=tmp_path),
                               auth=AuthService(other, clock), access_log=AccessLogger(other, clock))
        [held] = PostgresLabStore(other).cases()
        assert held.stage == "HOLD" and held.version == old.version + 1
        assert held.hold.reason == form["reason"] and held.hold.by == "holder"
        assert held.review_history == old.review_history and held.reported and held.record == old.record
        assert (held.checked_at, held.checked_by) == (old.checked_at, old.checked_by)
        with client_for(restarted) as handover:
            login(handover, "nextuser")
            page = handover.get("/lab?stage=HELD").text
            assert "회차 보류" in page and "최종 근거" in page and path + "check" not in page
            assert "회차 보류" in handover.get("/lab/paper").text
            assert "확인된 기록입니다" not in page
            assert handover.post(path + "hold", data={**form, "csrf_token": csrf(handover),
                                 "version": held.version}).status_code == 409
        assert sum(r.target_type == "lab_hold" for r in logs(other)) == 1
        assert sum(r.target_type == "lab_check" for r in logs(other)) == int(closed)
        assert logger.verify()["ok"]
    finally:
        other.dispose()


@pytest.mark.parametrize("label", ["검사일", "접수일", "RECEIVED_DATE", "검체접수일", "수탁기관 접수일", "원내 접수일"])
def test_lab_pdf_date_requires_clinic_source_and_next_day_manual(parts, label):
    from pdf_helpers import TEXT, pdf_bytes
    app, auth, _, service = parts
    make_staff(auth, "dateuser", ["ADMIN"])
    day = date(2026, 11, 4)
    receipt = uuid4()
    source_order(service.engine, receipt, day=day)
    content = (TEXT.split("HBsAg")[0].replace("T-PDF0001", "T-L0101").replace("테스트PDF", "테스트혈액")
               .replace("TEST-PDF-0001", "TEST-LAB-0101").replace("CLINIC_RECEIVED_DATE", "RECEIVED_DATE")
               .replace("RECEIVED_DATE: 2026-11-05", label + "：2026-11-04") + "검체접수일: 2026-11-05\n")
    with client_for(app) as client:
        login(client, "dateuser")
        token = csrf(client)
        assert lab_intake(client, token, intake_id=str(receipt), report_ref="TEST-LAB-0101",
                          received_date=str(day)).status_code == 303
        preview = client.post(f"/lab/pdf/preview/{receipt}", data={"csrf_token": token},
                              files={"file": ("synthetic.pdf", pdf_bytes(content))}, follow_redirects=False)
        location = preview.headers["location"]
        page = client.get(location).text
        saved = client.post(location.replace("/preview/", "/commit/"), data={"csrf_token": token,
                            "acknowledged": "1"}, follow_redirects=False)
        if label == "원내 접수일":
            assert saved.status_code == 303
        else:
            assert saved.status_code == 422 and "/lab/pdf/commit/" not in page
            assert "원내 접수일" in page and "수기" in page
            assert not any(r.target_type == "lab_pdf_commit" for r in logs(service.engine))
            assert lab_result(client, token, receipt).status_code == 422
            assert lab_result(client, token, receipt, received_date=str(day)).status_code == 303
        case = app.state.lab_service.case(receipt)
        assert case.record.received_date == day and case.record.report_date == date(2026, 11, 5)


def test_lab_0006_preserves_unverified_checked_and_critical_rows(parts, clock):
    app, auth, logger, service = parts
    make_staff(auth, "oldlab", ["ADMIN"])
    with client_for(app) as client:
        login(client, "oldlab")
        token = csrf(client)
        # 과거 자료에는 폼 이력이 없다. 현재 폼을 발급해 놓고 근거를 지우지 않는다.
        second = uuid4()
        for case_id, ref in ((uuid4(), "TEST-LAB-0101"), (second, "T-LEGACY-2")):
            source_order(service.engine, case_id, ref)
            app.state.lab_service.register(chart_no="T-L0101", patient_name="테스트혈액",
                                           received_date=date(2026, 11, 5), exam_kinds=["일반검진6종"],
                                           registered_by="oldlab", intake_id=case_id, report_ref=ref)
        first = next(c for c in app.state.lab_service.snapshot()["cases"] if c.record.report_ref == "TEST-LAB-0101")
        assert lab_result(client, token, first.id).status_code == 303
        assert lab_result(client, token, second, report_ref="T-LEGACY-2").status_code == 303
    config = alembic_config()
    before = logger.verify()
    command.downgrade(config, "0006_export_actor")
    try:
        with service.engine.begin() as db:
            db.execute(text("UPDATE lab_cases SET checked_at=now(), checked_by='oldlab' WHERE id=:id"), {"id": first.id})
            db.execute(text("""
                UPDATE lab_cases SET critical_marked_at=now(), critical_marked_by='oldlab',
                    items=jsonb_set(items, '{0,critical}', 'true') WHERE id=:id
            """), {"id": second})
            old = dict(db.exec_driver_sql("SELECT id, to_jsonb(c) FROM lab_cases c").all())
    finally:
        command.upgrade(config, "head")
    with service.engine.connect() as db:
        rows = dict(db.exec_driver_sql("""
            SELECT id, to_jsonb(c) - 'reviewed_at' - 'reviewed_by' - 'review_history' FROM lab_cases c
        """).all())
        assert rows == old and db.exec_driver_sql("SELECT count(*) FROM lab_orders").scalar_one() == 0
    assert logger.verify() == before and before["ok"]
    lab = LabDashboardService(clock=clock, store=PostgresLabStore(service.engine))
    assert lab.case(first.id).stage == "HOLD" and lab.case(first.id).checked_by == "oldlab"
    assert lab.case(first.id).missing_review_basis and lab.case(second).missing_review_basis
    assert lab.case(second).stage == "CRITICAL_PENDING" and not lab.case(second).reviewed
    with client_for(app) as client:
        login(client, "oldlab")
        data = {"csrf_token": csrf(client), "version": 2}
        assert "정정 검토 전까지 보류" in client.get(f"/lab?selected_id={first.id}").text
        assert client.post(f"/lab/cases/{first.id}/check", data=data).status_code == 400
        assert client.post(f"/lab/cases/{second}/report-critical", data={**data, "reported_items": ["AST"]}).status_code == 400
        assert client.post(f"/lab/cases/{second}/mark-critical", data={**data, "critical_items": ["AST"]},
                           follow_redirects=False).status_code == 303
        assert lab.case(second).review_history[0]["action"] == "LEGACY"
        assert lab.case(second).stage == "CRITICAL_PENDING"


@pytest.mark.parametrize("mismatch", [
    {"received_date": "2026-11-04"}, {"exam_kinds": ["일반검진9종"]},
    {"chart_no": "T-OTHER"}, {"patient_name": "테스트다름"},
])
def test_lab_wrong_source_cannot_occupy_intake(parts, mismatch):
    app, auth, logger, service = parts
    make_staff(auth, "sourcelab", ["ADMIN"])
    receipt = uuid4()
    source_order(service.engine, receipt)

    def rows():
        with service.engine.connect() as db:
            return [db.exec_driver_sql(f"SELECT * FROM {table} ORDER BY id").all()
                    for table in ("patients", "lab_cases", "lab_orders")]

    with client_for(app) as client:
        login(client, "sourcelab")
        token = csrf(client)
        before = rows()
        for ref in ("TEST-LAB-0101", ""):
            response = lab_intake(client, token, intake_id=str(receipt), report_ref=ref, **mismatch)
            assert response.status_code == 422 and "원의뢰" in response.text
            assert all(value not in response.text for value in ("T-L0101", "테스트혈액", "TEST-LAB-0101", str(receipt)))
            assert rows() == before
            assert not any(row.target_type == "lab_entry" and row.action == "CREATE" for row in logs(service.engine))
        assert lab_intake(client, token, intake_id=str(receipt)).status_code == 303
        original = app.state.lab_service.case(receipt)
        assert original.stage == "RESULT_PENDING" and original.record.report_ref == ""
        assert lab_result(client, token, receipt).status_code == 422
        assert app.state.lab_service.case(receipt) == original
        assert client.post(f"/lab/cases/{receipt}/bind-order", data={
            "csrf_token": token, "version": 1, "report_ref": "TEST-LAB-0101"}, follow_redirects=False).status_code == 303
        assert lab_result(client, token, receipt, version=2).status_code == 303
        assert app.state.lab_service.case(receipt).stage == "REVIEW_PENDING"
        assert logger.verify()["ok"]


@pytest.mark.parametrize("mismatch", [
    {"day": date(2026, 11, 4)}, {"kinds": ("일반검진9종",)}, {"chart": "T-OTHER"}, {"name": "테스트다름"},
])
def test_lab_wrong_source_cannot_bind_later(parts, mismatch):
    app, auth, _, service = parts
    make_staff(auth, "sourcelab", ["ADMIN"])
    receipt = uuid4()
    with client_for(app) as client:
        login(client, "sourcelab")
        token = csrf(client)
        assert lab_intake(client, token, intake_id=str(receipt)).status_code == 303
        original = app.state.lab_service.case(receipt)
        assert original.stage == "RESULT_PENDING" and original.record.report_ref == ""
        assert lab_result(client, token, receipt).status_code == 422
        source_order(service.engine, receipt, **mismatch)
        assert client.post(f"/lab/cases/{receipt}/bind-order", data={
            "csrf_token": token, "version": 1, "report_ref": "TEST-LAB-0101"}).status_code == 422
        current = app.state.lab_service.case(receipt)
        assert original.order_state == "ABSENT" and current == replace(original, order_state="MISMATCH")
        assert current.stage == "HOLD"
        assert not any(row.target_type == "lab_order" for row in logs(service.engine))


@pytest.mark.parametrize("delimiter, extra, valid", [
    (":", "INTAKE_ID: {wrong}", False),
    (":", "회차：{wrong}", False),
    (":", "검사분류: 일반검진9종", False),
    (":", "회차: {wrong}\n분류: 일반검진9종", False),
    (":", "검사분류： 일반검진9종", False),
    (":", "INTAKE_ID：{wrong}\nEXAM_KINDS：일반검진9종", False),
    (":", "회차: {receipt}\nINTAKE_ID：{wrong}", False),
    (":", "분류： 일반검진9종\nEXAM_KINDS: 일반검진6종", False),
    (":", "회차 {wrong}", False),
    (":", "EXAM_KINDS =", False),
    (":", "회차：", False),
    (":", "INTAKE_ID: {receipt}\n검사분류：일반검진6종", True),
    ("：", "회차：{receipt}\n분류：일반검진6종", True),
])
def test_lab_pdf_explicit_headers_through_worker(parts, delimiter, extra, valid):
    from pdf_helpers import TEXT, pdf_bytes
    app, auth, logger, service = parts
    make_staff(auth, "pdfheader", ["ADMIN"])
    receipt, wrong = uuid4(), uuid4()
    source_order(service.engine, receipt)
    content = (TEXT.split("HBsAg")[0].replace("T-PDF0001", "T-L0101").replace("테스트PDF", "테스트혈액")
               .replace("TEST-PDF-0001", "TEST-LAB-0101").replace(":", delimiter)
               + extra.format(receipt=receipt, wrong=wrong))
    with client_for(app) as client:
        login(client, "pdfheader")
        token = csrf(client)
        assert lab_intake(client, token, intake_id=str(receipt), report_ref="TEST-LAB-0101").status_code == 303
        before = app.state.lab_service.case(receipt)
        response = client.post(f"/lab/pdf/preview/{receipt}", data={"csrf_token": token},
                               files={"file": ("synthetic.pdf", pdf_bytes(content))}, follow_redirects=False)
        path = response.headers["location"]
        page = client.get(path).text
        saved = client.post(path.replace("/preview/", "/commit/"), data={"csrf_token": token, "acknowledged": "1"},
                            follow_redirects=False)
        assert ("/lab/pdf/commit/" in page, saved.status_code) == (valid, 303 if valid else 422)
        assert str(wrong) not in page + saved.text and "일반검진9종" not in page + saved.text
        if valid:
            assert app.state.lab_service.case(receipt).record.received
        else:
            assert app.state.lab_service.case(receipt) == before
        assert sum(r.target_type == "lab_pdf_commit" for r in logs(service.engine)) == int(valid)
        assert logger.verify()["ok"]


@pytest.mark.parametrize("reported", [False, True])
@pytest.mark.parametrize("failure", ["lab_critical_mark", None, "lab_review_start"])
def test_lab_re_review_commit_race(parts, clock, tmp_path, reported, failure):
    app, auth, logger, service = parts
    make_staff(auth, "labfirst", ["DOCTOR"])
    make_staff(auth, "labsecond", ["ADMIN"])
    other = create_engine(database_url())
    app2 = create_app(ManualDashboardService(clock=clock, store=PostgresStore(other), export_dir=tmp_path),
                      auth=AuthService(other, clock), access_log=AccessLogger(other, clock))
    try:
        with TestClient(app, base_url="https://testserver", client=OFFICE_PC, raise_server_exceptions=False) as a, \
                client_for(app2) as b:
            login(a, "labfirst")
            login(b, "labsecond")
            ta, tb = csrf(a), csrf(b)
            assert ordered_intake(a, ta).status_code == 303
            [case] = app.state.lab_service.snapshot()["cases"]
            assert lab_result(a, ta, case.id, item_name=["AST", "Hb"], item_flag=["H", "L"],
                              item_value=["52", "8"]).status_code == 303
            path = f"/lab/cases/{case.id}/"
            choice = {"critical_items": ["AST"]} if reported else {"no_critical": "1"}
            assert a.post(path + "mark-critical", data={"csrf_token": ta, "version": 2, **choice}).status_code == 200
            if reported:
                assert b.post(path + "report-critical", data={"csrf_token": tb, "version": 3,
                              "reported_items": ["AST"]}).status_code == 200
            current = 4 if reported else 3
            old = app2.state.lab_service.case(case.id)
            assert old.stage == "CHECK_PENDING" and old.version == current
            assert path + "check" in b.get(f"/lab?selected_id={case.id}").text
            mark = {"version": current, "critical_items": ["AST", "Hb"], "csrf_token": ta}
            close = {"version": current, "csrf_token": tb}
            assert a.post(path + "mark-critical", data={**mark, "csrf_token": tb}).status_code == 403
            assert a.post(path + "mark-critical", data={**mark, "version": 2}).status_code == 409
            assert a.post(path + "mark-critical", data={**mark, "critical_items": ["Glu"]}).status_code == 422
            make_staff(auth, "labobserver", ["NURSE"])
            with client_for(app2) as observer:
                login(observer, "labobserver")
                assert observer.post(path + "mark-critical", data={**mark, "csrf_token": csrf(observer)}).status_code == 403
            assert app2.state.lab_service.case(case.id) == old
            assert not any(r.target_type == "lab_review_start" for r in logs(other))
            target = failure or "lab_critical_mark"
            fault = "RAISE EXCEPTION 'SYNTHETIC_FAILURE';" if failure else ""
            with service.engine.begin() as db:
                db.exec_driver_sql(f"""
                    CREATE FUNCTION synthetic_delay() RETURNS trigger LANGUAGE plpgsql AS $$
                    BEGIN PERFORM pg_advisory_xact_lock(6149823); {fault} RETURN NEW; END; $$
                """)
                db.exec_driver_sql(f"""
                    CREATE CONSTRAINT TRIGGER synthetic_delay_commit AFTER INSERT ON access_logs
                    DEFERRABLE INITIALLY DEFERRED FOR EACH ROW WHEN (NEW.target_type='{target}')
                    EXECUTE FUNCTION synthetic_delay()
                """)
            try:
                if failure == "lab_review_start":
                    failed = a.post(path + "mark-critical", data=mark, follow_redirects=False)
                    assert failed.status_code == 500 and "재검토 시작" in failed.text
                    # 시작 COMMIT을 PostgreSQL이 거부했다. 결과 불명이 아니라 명시적 취소로 안내한다.
                    assert "미저장으로 단정" not in failed.text
                    for phrase in ("이번 제출은 저장되지 않았습니다", "수기 중지대장", "독립 원본", "자동 재전송", "기존 미결"):
                        assert phrase in failed.text
                    assert app2.state.lab_service.case(case.id) == old
                    assert not any(r.target_type == "lab_review_start" for r in logs(other))
                    assert sum(r.target_type == "lab_critical_mark" for r in logs(other)) == 1
                    assert logger.verify()["ok"]
                    return
                with ThreadPoolExecutor(max_workers=2) as pool:
                    # 독립 연결이 A의 지연 트리거를 붙잡은 동안 B가 구버전 종결을 시도한다.
                    with service.engine.begin() as gate:
                        gate.exec_driver_sql("SELECT pg_advisory_xact_lock(6149823)")
                        first = pool.submit(a.post, path + "mark-critical", data=mark, follow_redirects=False)
                        deadline = time.monotonic() + 10
                        while not gate.exec_driver_sql("""
                            SELECT EXISTS(SELECT 1 FROM pg_locks WHERE locktype='advisory'
                                AND objid=6149823 AND NOT granted)
                        """).scalar_one():
                            assert time.monotonic() < deadline and not first.done()
                            time.sleep(0.01)
                        during = gate.exec_driver_sql("SELECT version, review_history FROM lab_cases").one()
                        second = pool.submit(b.post, path + "check", data=close, follow_redirects=False)
                        # NOWAIT 충돌은 SELECT가 성공하기 전에 끝난다. 잠금을 풀기 전 응답 자체를 확인한다.
                        assert second.result(timeout=3).status_code == 409 and not first.done()
                    result = first.result(timeout=10)
                    assert (result.status_code, second.result(timeout=10).status_code) == (500 if failure else 303, 409)
                assert during.version == current + 1 and during.review_history[-1]["action"] == "REVIEW_STARTED"
            finally:
                with service.engine.begin() as db:
                    db.exec_driver_sql("DROP TRIGGER synthetic_delay_commit ON access_logs")
                    db.exec_driver_sql("DROP FUNCTION synthetic_delay()")
            assert b.post(path + "check", data=close).status_code == 409
            if failure:
                assert "재검토" in result.text
                pending = LabDashboardService(store=PostgresLabStore(other)).case(case.id)
                assert pending.stage == "REVIEW_PENDING" and not pending.reported and not pending.reviewed
                assert pending.review_history[:-1] == old.review_history
                assert pending.pending_items == ("AST", "Hb") and pending.version == current + 1
                assert not pending.checked_at and not pending.critical_reported_at
                assert sum(r.target_type == "lab_critical_mark" for r in logs(other)) == 1
                for url in ("/", "/critical", "/lab?stage=REVIEW_PENDING", f"/lab?selected_id={case.id}"):
                    page = b.get(url).text
                    assert "재검토 미결" in page and path + "check" not in page
                retry = {"csrf_token": tb, "version": pending.version}
                assert b.post(path + "check", data=retry).status_code == 400
                assert b.post(path + "report-critical", data={**retry, "reported_items": ["AST"]}).status_code == 400
                assert b.post(path + "mark-critical", data={**retry, **choice}).status_code == 409
                assert b.post(path + "mark-critical", data={**retry, "critical_items": ["AST", "Hb"]},
                              follow_redirects=False).status_code == 303
            saved = app2.state.lab_service.case(case.id)
            assert saved.version == current + 2 and saved.stage == "CRITICAL_PENDING"
            assert saved.review_history[:len(old.review_history)] == old.review_history
            valid = {"version": saved.version, "csrf_token": tb}
            assert b.post(path + "check", data=valid).status_code == 400
            assert b.post(path + "report-critical", data={**valid, "reported_items": ["AST"]}).status_code == 422
            assert b.post(path + "report-critical", data={**valid, "reported_items": ["AST", "Hb"]},
                          follow_redirects=False).status_code == 303
            assert b.post(path + "check", data={**valid, "version": saved.version + 1},
                          follow_redirects=False).status_code == 303
            assert app.state.lab_service.case(case.id).stage == "DONE"
            audit = [r for r in logs(other) if r.target_type in ("lab_review_start", "lab_critical_mark", "lab_check")]
            assert [(r.target_type, r.detail_count) for r in audit] == [
                ("lab_critical_mark", int(reported)), ("lab_review_start", 2), ("lab_critical_mark", 2), ("lab_check", None)]
            assert logger.verify()["ok"]
    finally:
        other.dispose()


@pytest.mark.parametrize("missed", [1, 2])
def test_lab_unreported_alert_survives_interrupted_review_and_shift(parts, clock, tmp_path, missed):
    app, auth, logger, service = parts
    for user, role in (("firstshift", "DOCTOR"), ("nextshift", "ADMIN"),
                       ("viewshift", "NURSE"), ("privacyshift", "PRIVACY_OFFICER")):
        make_staff(auth, user, [role])
    pages = ("/", "/lab", "/critical", "/dashboard", "/clo", "/fobt", "/tasks")
    # 여러 위급 미보고 건에 일반 미검토·이전 없음·보고 완료·정상 보고 대기 대조군을 섞는다.
    states = ["unreported"] * missed + (["ordinary", "none", "reported", "ready"] if missed > 1 else [])
    receipts = sorted(uuid4() for _ in states)
    with client_for(app) as a:
        login(a, "firstshift")
        token = csrf(a)
        for n, state in enumerate(states):
            receipt, ref = receipts[n], f"TEST-SHIFT-{n}"
            source_order(service.engine, receipt, ref)
            assert lab_intake(a, token, repeat=True, intake_id=str(receipt), report_ref=ref).status_code == 303
            assert lab_result(a, token, receipt, report_ref=ref, item_name=["AST", "Hb"],
                              item_flag=["H", "L"], item_value=["52", "8"]).status_code == 303
            if state == "ordinary":
                continue
            path = f"/lab/cases/{receipt}/"
            choice = {"no_critical": "1"} if state == "none" else {"critical_items": ["AST"]}
            assert a.post(path + "mark-critical", data={"csrf_token": token, "version": 2, **choice},
                          follow_redirects=False).status_code == 303
            if state == "reported":
                assert a.post(path + "report-critical", data={"csrf_token": token, "version": 3,
                              "reported_items": ["AST"]}, follow_redirects=False).status_code == 303
        expected = missed + states.count("ready")
        assert app.state.lab_service.critical_pending_count() == expected
        with service.engine.begin() as db:
            db.exec_driver_sql("""
                CREATE FUNCTION synthetic_shift_failure() RETURNS trigger LANGUAGE plpgsql AS $$
                BEGIN RAISE EXCEPTION 'SYNTHETIC_COMMIT_FAILURE'; END; $$
            """)
            db.exec_driver_sql("""
                CREATE CONSTRAINT TRIGGER synthetic_shift_failure AFTER INSERT ON access_logs
                DEFERRABLE INITIALLY DEFERRED FOR EACH ROW WHEN (NEW.target_type='lab_critical_mark')
                EXECUTE FUNCTION synthetic_shift_failure()
            """)
        try:
            for receipt, state in zip(receipts, states):
                if state in ("ordinary", "ready"):
                    continue
                failed = a.post(f"/lab/cases/{receipt}/mark-critical", data={"csrf_token": token,
                                "version": 4 if state == "reported" else 3, "critical_items": ["AST", "Hb"]})
                assert failed.status_code == 500 and "재검토" in failed.text
        finally:
            with service.engine.begin() as db:
                db.exec_driver_sql("DROP TRIGGER synthetic_shift_failure ON access_logs")
                db.exec_driver_sql("DROP FUNCTION synthetic_shift_failure()")

    other = create_engine(database_url())
    restarted = create_app(ManualDashboardService(clock=clock, store=PostgresStore(other), export_dir=tmp_path),
                           auth=AuthService(other, clock), access_log=AccessLogger(other, clock))
    lab = restarted.state.lab_service

    def check_pages(client, count, reviewing):
        for page in pages:
            response = client.get(page)
            assert response.status_code == 200
            html = response.text
            assert f'aria-label="보고 대기 {count}건"' in html, page
            assert ('class="critical-alert"' in html) == bool(count), page
            if count:
                assert f'원장 보고 대기</span> {count}건' in html, page
            if reviewing:
                assert f"미보고 중 재검토 미결 {reviewing}건" in html, page
            if page not in ("/lab", "/critical"):
                assert all(str(i) not in html for i in receipts) and "TEST-SHIFT-" not in html
                assert "T-L0101" not in html and "테스트혈액" not in html and "firstshift" not in html

    try:
        with client_for(restarted) as b:
            login(b, "nextshift")
            token = csrf(b)
            check_pages(b, expected, missed)
            snapshot = lab.snapshot()
            assert sum(snapshot["counts"].values()) == len(states)
            assert snapshot["counts"]["CRITICAL_PENDING"] == expected
            assert snapshot["counts"]["REVIEW_PENDING"] == len(states) - expected
            if missed > 1:
                general = b.get("/lab?stage=REVIEW_PENDING").text
                assert "이전 위급치 없음" in general and "이전 보고 완료" in general
                assert "위급 여부 미검토" in general and "미보고 중 재검토 미결 2건" in general
                assert "재검토 이어서" in b.get("/lab?stage=REVIEW_PENDING&resume=1").text
            with client_for(restarted) as viewer:
                login(viewer, "viewshift")
                check_pages(viewer, expected, missed)
                assert "/mark-critical" not in viewer.get("/critical").text
                assert viewer.get("/critical?resume=1").status_code == 403
                assert viewer.post(f"/lab/cases/{receipts[0]}/mark-critical", data={"csrf_token": csrf(viewer),
                                   "version": 4, "critical_items": ["AST", "Hb"]}).status_code == 403
            with client_for(restarted) as privacy:
                login(privacy, "privacyshift")
                for page in (*pages, "/privacy/access-logs", "/critical?resume=1"):
                    response = privacy.get(page)
                    assert response.status_code == (200 if page in ("/", "/privacy/access-logs") else 403)
                    assert "재검토 미결" not in response.text and "critical-alert" not in response.text
                    assert 'aria-label="보고 대기' not in response.text
            for n in range(missed):
                receipt = receipts[n]
                path = f"/lab/cases/{receipt}/"
                current = lab.case(receipt)
                assert current.pending_items == ("AST", "Hb") and current.critical_names == ("AST",)
                assert not current.reviewed and not current.reported and current.version == 4
                assert 'href="/critical?resume=1"' in b.get("/tasks").text
                detail = b.get("/critical?resume=1").text
                assert "재검토 이어서" in detail and path + "mark-critical" in detail
                assert path + "report-critical" not in detail and path + "check" not in detail
                form = {"csrf_token": token, "version": 4}
                for names in (["AST"], ["AST", "Hb"]):
                    assert b.post(path + "report-critical", data={**form, "reported_items": names}).status_code == 400
                assert b.post(path + "check", data=form).status_code == 400
                assert b.post(path + "mark-critical", data={**form, "critical_items": ["AST"]}).status_code == 409
                assert lab.case(receipt) == current
                assert b.post(path + "mark-critical", data={**form, "critical_items": ["AST", "Hb"]},
                              follow_redirects=False).status_code == 303
                assert lab.critical_pending_count() == expected - n
                form["version"] = 5
                assert b.post(path + "report-critical", data={**form, "reported_items": ["AST"]}).status_code == 422
                assert b.post(path + "check", data=form).status_code == 400
                assert b.post(path + "report-critical", data={**form, "reported_items": ["AST", "Hb"]},
                              follow_redirects=False).status_code == 303
                check_pages(b, expected - n - 1, missed - n - 1)
                assert lab.case(receipt).stage == "CHECK_PENDING"
            assert logger.verify()["ok"]
            assert [r.detail_count for r in logs(other) if r.target_type == "lab_critical_report"
                    and r.actor_label == "nextshift"] == [2] * missed
    finally:
        other.dispose()


@contextmanager
def delayed_review_rollback(other, target="lab_review_start", rollback=True, *, check_violation=False):
    assert target in {"lab_review_start", "lab_hold", "lab_critical_mark", "correction_correct",
                      "ledger_handoff", "ledger_result", "lab_result", "lab_order", "lab_pdf_commit",
                      "excel_commit", "excel_preview", "ledger_entry"}
    fault = "RAISE EXCEPTION 'SYNTHETIC_START_FAILURE';" if rollback else ""
    if check_violation:
        fault = "RAISE check_violation;"
    with other.begin() as db:
        db.exec_driver_sql(f"""
            CREATE FUNCTION synthetic_start_rollback() RETURNS trigger LANGUAGE plpgsql AS $$
            BEGIN PERFORM pg_advisory_xact_lock(6149824); {fault} RETURN NEW; END; $$
        """)
        db.exec_driver_sql(f"""
            CREATE CONSTRAINT TRIGGER synthetic_start_rollback AFTER INSERT ON access_logs
            DEFERRABLE INITIALLY DEFERRED FOR EACH ROW WHEN (NEW.target_type='{target}')
            EXECUTE FUNCTION synthetic_start_rollback()
        """)
    try:
        yield
    finally:
        with other.begin() as db:
            db.exec_driver_sql("DROP TRIGGER synthetic_start_rollback ON access_logs")
            db.exec_driver_sql("DROP FUNCTION synthetic_start_rollback()")


def wait_for_review_commit(gate, pool, a, path, mark, operation="mark-critical"):
    gate.exec_driver_sql("SELECT pg_advisory_xact_lock(6149824)")
    first = pool.submit(a.post, path + operation, data=mark, follow_redirects=False)
    deadline = time.monotonic() + 10
    while not gate.exec_driver_sql("""
        SELECT EXISTS(SELECT 1 FROM pg_locks WHERE locktype='advisory'
            AND objid=6149824 AND NOT granted)
    """).scalar_one():
        assert time.monotonic() < deadline and not first.done()
        time.sleep(0.01)
    return first


def ready_for_re_review(a, b, app, other, reported):
    ta, tb = csrf(a), csrf(b)
    receipt = uuid4()
    source_order(other, receipt)
    assert lab_intake(a, ta, intake_id=str(receipt), report_ref="TEST-LAB-0101").status_code == 303
    [case] = app.state.lab_service.snapshot()["cases"]
    assert lab_result(a, ta, case.id, item_name=["AST", "Glu"], item_value=["52", "55"],
                      item_flag=["H", "L"]).status_code == 303
    path = f"/lab/cases/{case.id}/"
    choice = {"critical_items": ["AST"]} if reported else {"no_critical": "1"}
    assert a.post(path + "mark-critical", data={"csrf_token": ta, "version": 2, **choice},
                  follow_redirects=False).status_code == 303
    if reported:
        assert a.post(path + "report-critical", data={"csrf_token": ta, "version": 3,
                      "reported_items": ["AST"]}, follow_redirects=False).status_code == 303
    current = 4 if reported else 3
    mark = {"version": current, "critical_items": ["AST", "Glu"], "csrf_token": ta}
    close = {"version": current, "csrf_token": tb}
    assert path + "check" in b.get(f"/lab?selected_id={case.id}").text
    before = PostgresLabStore(other).cases()
    assert before[0].stage == "CHECK_PENDING"
    return path, mark, close, before


def retry_after_rollback(a, b, other, logger, path, mark, close, before):
    current = close["version"]
    assert PostgresLabStore(other).cases() == before
    assert not any(r.target_type in ("lab_review_start", "lab_check") for r in logs(other))
    assert a.post(path + "mark-critical", data=mark, follow_redirects=False).status_code == 303
    assert b.post(path + "check", data=close).status_code == 409
    latest = {**close, "version": current + 2}
    assert b.post(path + "check", data=latest).status_code == 400
    assert b.post(path + "report-critical", data={**latest, "reported_items": ["AST"]}).status_code == 422
    assert b.post(path + "report-critical", data={**latest, "reported_items": ["AST", "Glu"]},
                  follow_redirects=False).status_code == 303
    assert b.post(path + "check", data={**close, "version": current + 3}, follow_redirects=False).status_code == 303
    assert PostgresLabStore(other).cases()[0].stage == "DONE"
    assert [r.target_type for r in logs(other) if r.target_type in ("lab_review_start", "lab_check")] == [
        "lab_review_start", "lab_check"]
    assert logger.verify()["ok"]


@pytest.mark.parametrize("reported", [False, True])
@pytest.mark.parametrize("same_app", [False, True])
def test_lab_check_rejects_inflight_review_before_start_rollback(parts, clock, tmp_path, reported, same_app):
    app, auth, logger, service = parts
    make_staff(auth, "starting", ["DOCTOR"])
    make_staff(auth, "closing", ["ADMIN"])
    other = create_engine(database_url())
    app2 = app if same_app else create_app(
        ManualDashboardService(clock=clock, store=PostgresStore(other), export_dir=tmp_path),
        auth=AuthService(other, clock), access_log=AccessLogger(other, clock))
    try:
        with client_for(app) as a, client_for(app2) as b:
            login(a, "starting")
            login(b, "closing")
            path, mark, close, before = ready_for_re_review(a, b, app, other, reported)
            with delayed_review_rollback(other), ThreadPoolExecutor(max_workers=2) as pool:
                with other.begin() as gate:
                    first = wait_for_review_commit(gate, pool, a, path, mark)
                    second = pool.submit(b.post, path + "check", data=close, follow_redirects=False)
                    returned = Event()
                    second.add_done_callback(lambda _: returned.set())
                    # A가 보유한 행 잠금과 감사 잠금을 해제하기 전에 B가 응답해야 한다.
                    early = returned.wait(3)
                    assert not first.done()
                failure, blocked = first.result(timeout=10), second.result(timeout=10)
                assert (failure.status_code, blocked.status_code, early) == (500, 409, True)
                assert "담당자" in blocked.text and "다시 조회" in blocked.text
            retry_after_rollback(a, b, other, logger, path, mark, close, before)
    finally:
        other.dispose()


def competing_upload(client, mode, receipt, token):
    from pdf_helpers import pdf_bytes
    if mode == "login":
        return login(client, "uploader")
    if mode in ("pdf", "denied_pdf"):
        return client.post(f"/lab/pdf/preview/{receipt}", data={"csrf_token": token},
                           files={"file": ("synthetic.pdf", pdf_bytes())})
    url = "/ledger/reconcile" if mode == "reconcile" else "/ledger/import/preview"
    data = {"ledger": "tissue", "start": "2026-11-01", "end": "2026-11-05", "csrf_token": token}
    if mode != "reconcile":
        data.pop("start")
        data.pop("end")
    row = biopsy_row(date(2026, 11, 3), "TEST-U01", "T-U001", "합성미리보기")
    return client.post(url, data=data, files={"ledger_file": ("synthetic.xlsx", period_book("tissue", [row]))})


@pytest.mark.parametrize("mode", ["pdf", "import"])
def test_preview_audit_commit_failure_preserves_prior_tokens(parts, mode):
    app, auth, logger, service = parts
    make_staff(auth, "previewer", ["ADMIN"])
    with TestClient(app, base_url="https://testserver", client=OFFICE_PC, raise_server_exceptions=False,
                    follow_redirects=False) as client:
        login(client, "previewer")
        token = csrf(client)
        assert ordered_intake(client, token).status_code == 303
        [before] = PostgresLabStore(service.engine).cases()
        first = competing_upload(client, mode, before.id, token)
        assert first.status_code == (303 if mode == "pdf" else 200)
        previews = app.state.pdf_assist._previews.copy()
        excel = service._previews.copy()
        history = logs(service.engine)
        with service.engine.begin() as db:
            db.exec_driver_sql("""
                CREATE FUNCTION synthetic_preview_failure() RETURNS trigger LANGUAGE plpgsql AS $$
                BEGIN RAISE EXCEPTION 'SYNTHETIC_PREVIEW_FAILURE'; END; $$
            """)
            db.exec_driver_sql("""
                CREATE CONSTRAINT TRIGGER synthetic_preview_failure AFTER INSERT ON access_logs
                DEFERRABLE INITIALLY DEFERRED FOR EACH ROW
                WHEN (NEW.target_type IN ('lab_pdf_preview', 'excel_preview'))
                EXECUTE FUNCTION synthetic_preview_failure()
            """)
        try:
            failed = competing_upload(client, mode, before.id, token)
            assert failed.status_code == 500 and "location" not in failed.headers
        finally:
            with service.engine.begin() as db:
                db.exec_driver_sql("DROP TRIGGER synthetic_preview_failure ON access_logs")
                db.exec_driver_sql("DROP FUNCTION synthetic_preview_failure()")
        assert logs(service.engine) == history and logger.verify()["ok"]
        assert PostgresLabStore(service.engine).cases() == [before]
        assert app.state.pdf_assist._previews == previews and service._previews == excel
        if mode == "pdf":
            assert client.get(first.headers["location"]).status_code == 200
        else:
            prior = import_token(first)
            assert import_token(client.post("/ledger/import/review", data={"token": prior, "csrf_token": token})) == prior
        assert competing_upload(client, mode, before.id, token).status_code == first.status_code


@pytest.mark.parametrize("reported", [False, True])
@pytest.mark.parametrize("mode", ["control", "pdf", "import", "reconcile", "denied_pdf", "denied_excel", "login"])
def test_lab_single_uvicorn_during_review_rollback(parts, monkeypatch, reported, mode, loopback_listener):
    from app.kernel.access_log import LOCK_KEY
    from uvicorn_helpers import check_once, loopback_client, loopback_server

    app, auth, logger, service = parts
    engine = service.engine
    make_staff(auth, "starting", ["DOCTOR"])
    make_staff(auth, "closing", ["ADMIN"])
    make_staff(auth, "uploader", ["NURSE" if mode.startswith("denied") else "ADMIN"])
    times = {}

    def login_page(client):
        response = client.get("/login")
        times["login_response"] = time.monotonic_ns()
        return response.status_code

    with (loopback_server(app, times, loopback_listener) as url,
          loopback_client(url, "starting", PASSWORD) as a, loopback_client(url, "closing", PASSWORD) as b,
          loopback_client(url, "uploader", PASSWORD) as c, loopback_client(url) as anonymous):
        path, mark, close, before = ready_for_re_review(a, b, app, engine, reported)
        token = csrf(c)
        prior = len(logs(engine))
        with delayed_review_rollback(engine), ThreadPoolExecutor(max_workers=4) as pool:
            with engine.begin() as gate:
                first = wait_for_review_commit(gate, pool, a, path, mark)
                times["held"] = time.monotonic_ns()
                if mode != "control":
                    # PDF는 서비스 잠금 직전, 다른 요청은 실제 감사 순번 잠금 대기까지 확인한다.
                    subject = app.state.lab_service.subject_of
                    entered = Event()

                    def observe(receipt):
                        entered.set()
                        return subject(receipt)

                    monkeypatch.setattr(app.state.lab_service, "subject_of", observe)
                    upload = pool.submit(competing_upload, c, mode, before[0].id, token)
                    if mode == "pdf":
                        assert entered.wait(10)
                    else:
                        deadline = time.monotonic() + 10
                        while not gate.execute(text("SELECT EXISTS(SELECT 1 FROM pg_locks WHERE locktype='advisory'"
                                                    " AND objid=:key AND NOT granted)"), {"key": LOCK_KEY}).scalar_one():
                            assert not upload.done() and time.monotonic() < deadline
                            time.sleep(0.01)
                    assert not upload.done()
                    times["waiting"] = time.monotonic_ns()
                second = pool.submit(check_once, b, path + "check", close, times)
                probe = pool.submit(login_page, anonymous)
                wait([second, probe], timeout=3)
                assert not first.done()
                times["release"] = time.monotonic_ns()
            failure = first.result(timeout=10)
            status, body = second.result(timeout=10)
            assert probe.result(timeout=10) == 200
            if mode != "control":
                expected = 403 if mode.startswith("denied") else 200 if mode in ("reconcile", "import") else 303
                assert upload.result(timeout=10).status_code == expected
            stage = PostgresLabStore(engine).cases()[0].stage
            count = sum(r.target_type == "lab_check" for r in logs(engine))
            elapsed = {k: (v - times["held"]) // 1000 for k, v in sorted(times.items(), key=lambda e: e[1])}
            print("UVICORN", mode, close["version"], failure.status_code, status, stage, count, elapsed)
            assert (failure.status_code, status, stage, count) == (500, 409, "CHECK_PENDING", 0)
            assert "담당자" in body and "다시 조회" in body
            assert times["held"] <= times["send"] <= times["check_asgi"] < times["check_response"] < times["release"]
            assert times["sent"] < times["release"]
            assert times["held"] < times["login_asgi"] < times["login_response"] < times["release"]
            targets = {"pdf": "lab_pdf_preview", "import": "excel_preview", "reconcile": "excel_reconcile",
                       "denied_pdf": "ledger.result", "denied_excel": "excel.import", "login": "login"}
            assert [r.target_type for r in logs(engine)[prior:]] == ([] if mode == "control" else [targets[mode]])
        retry_after_rollback(a, b, engine, logger, path, mark, close, before)


def test_lab_check_locks_only_the_target_through_audit_and_propagates_other_db_errors(parts, monkeypatch):
    app, auth, logger, service = parts
    make_staff(auth, "rowcheck", ["ADMIN"])
    engine = service.engine
    with TestClient(app, base_url="https://testserver", client=OFFICE_PC, raise_server_exceptions=False) as client:
        login(client, "rowcheck")
        token = csrf(client)
        first, second = uuid4(), uuid4()
        for receipt, ref in ((first, "TEST-LOCK-1"), (second, "TEST-LOCK-2")):
            source_order(engine, receipt, ref)
            assert lab_intake(client, token, repeat=True, intake_id=str(receipt), report_ref=ref).status_code == 303
            assert lab_result(client, token, receipt, report_ref=ref).status_code == 303
            assert client.post(f"/lab/cases/{receipt}/mark-critical", data={"csrf_token": token, "version": 2,
                               "no_critical": "1"}, follow_redirects=False).status_code == 303

        def close(receipt):
            return client.post(f"/lab/cases/{receipt}/check", data={"csrf_token": token, "version": 3},
                               follow_redirects=False)

        def unrelated_error(connection, cursor, statement, parameters, context, many):
            if "FROM lab_cases" in statement and "NOWAIT" in statement:
                cursor.execute("SELECT 1/0")

        event.listen(engine, "before_cursor_execute", unrelated_error)
        try:
            assert close(first).status_code == 500
        finally:
            event.remove(engine, "before_cursor_execute", unrelated_error)
        with engine.begin() as db:
            db.exec_driver_sql("ALTER TABLE lab_cases ADD CONSTRAINT synthetic_check_fault CHECK (checked_at IS NULL)")
        try:
            assert close(first).status_code == 500
        finally:
            with engine.begin() as db:
                db.exec_driver_sql("ALTER TABLE lab_cases DROP CONSTRAINT synthetic_check_fault")
        assert not any(r.target_type == "lab_check" for r in logs(engine))
        # 같은 환자·같은 날짜의 다른 회차가 잠겨 있어도 종결할 수 있다.
        lock = text("SELECT id FROM lab_cases WHERE id=:id FOR UPDATE NOWAIT")
        with engine.begin() as db:
            db.execute(lock, {"id": first}).one()
            assert close(second).status_code == 303

        original = logger.record
        locked = []

        def inspect_audit(**values):
            original(**values)
            if values["target_type"] == "lab_check":
                with engine.connect() as observer:
                    with pytest.raises(DBAPIError) as exc:
                        observer.execute(lock, {"id": first})
                    locked.append(exc.value.orig.sqlstate)

        monkeypatch.setattr(logger, "record", inspect_audit)
        assert close(first).status_code == 303 and locked == ["55P03"]
        assert all(c.stage == "DONE" for c in PostgresLabStore(engine).cases())
        assert sum(r.target_type == "lab_check" for r in logs(engine)) == 2 and logger.verify()["ok"]


def test_lab_committed_review_start_with_lost_response_remains_pending(parts, monkeypatch):
    from app.kernel.database import after_commit

    app, auth, logger, service = parts
    make_staff(auth, "loststart", ["DOCTOR"])
    with client_for(app) as client:
        login(client, "loststart")
        token = csrf(client)
        assert ordered_intake(client, token).status_code == 303
        [case] = PostgresLabStore(service.engine).cases()
        assert lab_result(client, token, case.id).status_code == 303
        path = f"/lab/cases/{case.id}/"
        assert client.post(path + "mark-critical", data={"csrf_token": token, "version": 2, "no_critical": "1"},
                           follow_redirects=False).status_code == 303
        original = logger.record

        def lost():
            raise RuntimeError("SYNTHETIC_LOST_RESPONSE")

        def after_start(**values):
            original(**values)
            if values["target_type"] == "lab_review_start":
                after_commit(service.engine, lost)

        monkeypatch.setattr(logger, "record", after_start)
        data = {"csrf_token": token, "version": 3}
        response = client.post(path + "mark-critical", data={**data, "critical_items": ["AST"]})
        assert response.status_code == 500 and "재검토 시작" in response.text
        [pending] = PostgresLabStore(service.engine).cases()
        assert pending.version == 4 and pending.pending_items == ("AST",) and not pending.checked_at
        assert client.post(path + "check", data=data).status_code == 409
        assert client.post(path + "check", data={**data, "version": 4}).status_code == 400
        assert [r.target_type for r in logs(service.engine) if r.target_type in (
            "lab_critical_mark", "lab_review_start", "lab_check")] == ["lab_critical_mark", "lab_review_start"]
        assert logger.verify()["ok"]


@pytest.mark.parametrize("rollback", [True, False])
def test_lab_hold_commit_race_and_retry(parts, clock, tmp_path, rollback):
    app, auth, logger, service = parts
    make_staff(auth, "holdfirst", ["DOCTOR"])
    make_staff(auth, "holdnext", ["ADMIN"])
    other = create_engine(database_url())
    second = create_app(ManualDashboardService(clock=clock, store=PostgresStore(other), export_dir=tmp_path),
                        auth=AuthService(other, clock), access_log=AccessLogger(other, clock))
    try:
        with client_for(app) as a, client_for(second) as b:
            login(a, "holdfirst")
            login(b, "holdnext")
            path, mark, close, before = ready_for_re_review(a, b, app, other, reported=False)
            form = {"version": 3, "confirmed": "1", "reason": "REVIEW_UNKNOWN", "csrf_token": mark["csrf_token"]}
            assert a.post(path + "hold", data={**form, "reason": "LATE_REPLY"}).status_code == 422
            with delayed_review_rollback(other, "lab_hold", rollback), ThreadPoolExecutor(max_workers=2) as pool:
                with other.begin() as gate:
                    first = wait_for_review_commit(gate, pool, a, path, form, "hold")
                    result = pool.submit(b.post, path + "check", data=close, follow_redirects=False)
                    assert result.result(timeout=3).status_code == 409 and not first.done()
                    assert PostgresLabStore(other).cases() == before
                response = first.result(timeout=10)
            if rollback:
                assert response.status_code == 500 and "이번 제출은 저장되지 않았습니다" in response.text
                assert "중지·보류가 걸리지 않았습니다" in response.text
                assert not any(r.target_type == "lab_hold" for r in logs(other))
                assert PostgresLabStore(other).cases() == before
                assert a.post(path + "hold", data=form, follow_redirects=False).status_code == 303
            else:
                assert response.status_code == 303
            assert b.post(path + "check", data={**close, "version": 4}).status_code == 409
            assert not any(r.target_type == "lab_check" for r in logs(other))
            assert sum(r.target_type == "lab_hold" for r in logs(other)) == 1 and logger.verify()["ok"]
            assert "재검토 시작 저장 여부 불명" in b.get("/lab?stage=HELD").text
            with pytest.raises(DBAPIError, match="FORM_EVENTS_EXIST"):
                command.downgrade(alembic_config(), "0007_lab_safety")
            assert PostgresLabStore(other).cases()[0].hold is not None
    finally:
        other.dispose()


def test_lab_hold_keeps_unreported_review_and_cannot_be_cleared_by_reporting(parts):
    app, auth, logger, service = parts
    make_staff(auth, "reviewer", ["ADMIN"])
    make_staff(auth, "reporter", ["DOCTOR"])
    with client_for(app) as a, client_for(app) as b:
        login(a, "reviewer")
        login(b, "reporter")
        ta, tb = csrf(a), csrf(b)
        assert ordered_intake(a, ta).status_code == 303
        [case] = PostgresLabStore(service.engine).cases()
        assert lab_result(a, ta, case.id, item_name=["AST", "Hb"], item_flag=["H", "L"],
                          item_value=["52", "8"]).status_code == 303
        path = f"/lab/cases/{case.id}/"
        mark = {"csrf_token": ta, "version": 2, "critical_items": ["AST"]}
        assert a.post(path + "mark-critical", data=mark, follow_redirects=False).status_code == 303
        more = {**mark, "version": 3, "critical_items": ["AST", "Hb"]}
        with delayed_review_rollback(service.engine, "lab_critical_mark"):
            failure = a.post(path + "mark-critical", data=more)
            assert failure.status_code == 500 and "기존 미결에서 재개" in failure.text
        [pending] = PostgresLabStore(service.engine).cases()
        form = {"csrf_token": ta, "version": 4, "confirmed": "1", "reason": "CORRECTION"}
        assert a.post(path + "hold", data=form, follow_redirects=False).status_code == 303
        [held] = PostgresLabStore(service.engine).cases()
        assert held.review_in_progress and held.review_history == pending.review_history
        assert held.hold and held.stage == "CRITICAL_PENDING" and held.version == 5
        for page in ("/", "/lab?stage=HELD", "/critical"):
            html = b.get(page).text
            assert "회차 보류 1건" in html and "미보고 중 재검토 미결 1건" in html
        report = {"csrf_token": tb, "version": 5, "reported_items": ["AST"]}
        assert b.post(path + "report-critical", data=report).status_code == 400
        assert a.post(path + "mark-critical", data={**more, "version": 5}, follow_redirects=False).status_code == 303
        assert b.post(path + "report-critical", data={**report, "version": 6}).status_code == 422
        assert b.post(path + "report-critical", data={**report, "version": 6, "reported_items": ["AST", "Hb"]},
                      follow_redirects=False).status_code == 303
        [saved] = PostgresLabStore(service.engine).cases()
        assert saved.reported and saved.hold == held.hold and saved.stage == "HOLD"
        assert b.post(path + "check", data={"csrf_token": tb, "version": 7}).status_code == 409
        assert logger.verify()["ok"]


def assert_lab_return(client, response, engine, receipt, expected_status):
    url = f"/lab?selected_id={receipt}"
    assert response.status_code == expected_status
    assert 'href="/dashboard"' not in response.text
    if expected_status == 500:
        check_recovery(client, response, url)
    else:
        assert f'href="{url}"' in response.text
    assert all(word in response.text for word in ("종결", "중지", "담당자", "대조", "자동 재전송"))
    assert "<form" not in response.text and "example.invalid" not in response.text
    before = PostgresLabStore(engine).cases()
    original = next(c for c in before if c.id == receipt)
    history = logs(engine)
    current = client.get(url, follow_redirects=False)
    assert current.status_code == 200
    html = current.text
    assert html.count("selected-row") == 1
    assert f"회차 {receipt}" in html.split("selected-row", 1)[1].split("</tr>", 1)[0]
    assert f"{receipt} · v{original.version}" in html
    assert PostgresLabStore(engine).cases() == before
    after = logs(engine)
    assert after[:len(history)] == history
    added = after[len(history):]
    assert added and all(r.action in ("LIST", "VIEW") for r in added)
    assert [r.subject_ref for r in added if r.action == "VIEW"] == [original.record.chart_no]
    return html


@pytest.mark.parametrize("operation", ["hold_first", "check_first", "date", "first_review"])
def test_lab_error_return_to_original_receipt(parts, operation):
    app, auth, logger, service = parts
    make_staff(auth, "returna", ["ADMIN"])
    make_staff(auth, "returnb", ["DOCTOR"])
    engine = service.engine
    with TestClient(app, base_url="https://testserver", client=OFFICE_PC, raise_server_exceptions=False) as a, \
            client_for(app) as b:
        login(a, "returna")
        login(b, "returnb")
        ta, tb = csrf(a), csrf(b)
        # 같은 날 다른 회차가 장부 맨 앞에 있다.
        first, receipt = UUID(int=100), UUID(int=200)
        assert lab_intake(a, ta, intake_id=str(first)).status_code == 303
        source_order(engine, receipt)
        assert lab_intake(a, ta, repeat=True, intake_id=str(receipt), report_ref="TEST-LAB-0101").status_code == 303
        path = f"/lab/cases/{receipt}/"
        a.headers["referer"] = f"https://example.invalid/lab?selected_id={first}"
        if operation == "date":
            response = lab_result(a, ta, receipt, received_date="2026-11-04", next="https://example.invalid")
            assert path + "result" in assert_lab_return(a, response, engine, receipt, 422)
        assert lab_result(a, ta, receipt).status_code == 303
        mark = {"csrf_token": ta, "no_critical": "1", "version": 2}
        if operation == "first_review":
            with delayed_review_rollback(engine, "lab_critical_mark"):
                response = a.post(path + "mark-critical", data=mark)
            assert "수기 중지대장" in response.text and "미저장으로 단정" in response.text
            assert "최초 검토" in response.text and "재검토 시작 기록" not in response.text
            assert path + "mark-critical" in assert_lab_return(a, response, engine, receipt, 500)
            assert not any(r.target_type == "lab_critical_mark" for r in logs(engine))
        assert a.post(path + "mark-critical", data=mark, follow_redirects=False).status_code == 303
        hold = {"csrf_token": ta, "version": 3, "reason": "CORRECTION", "confirmed": "1"}
        check = {"csrf_token": tb, "version": 3}
        if operation == "hold_first":
            assert a.post(path + "hold", data=hold, follow_redirects=False).status_code == 303
            response = b.post(path + "check", data=check)
            page = assert_lab_return(b, response, engine, receipt, 409)
            assert "최종 근거" in page and path + "check" not in page
        else:
            assert b.post(path + "check", data=check, follow_redirects=False).status_code == 303
            if operation == "check_first":
                response = a.post(path + "hold?next=https://example.invalid", data=hold)
                assert "확인된 기록" in assert_lab_return(a, response, engine, receipt, 409)
        assert logger.verify()["ok"]


def test_lab_error_return_requires_known_case_and_authorization(parts):
    app, auth, _, service = parts
    make_staff(auth, "labvisitor", ["NURSE"])
    make_staff(auth, "labposter", ["DOCTOR"])
    make_staff(auth, "nologbook", ["PRIVACY_OFFICER"])
    with client_for(app) as actor, client_for(app) as nurse, client_for(app) as anon, client_for(app) as privacy:
        login(actor, "labposter")
        login(nurse, "labvisitor")
        login(privacy, "nologbook")
        token = csrf(actor)
        assert ordered_intake(actor, token).status_code == 303
        [case] = PostgresLabStore(service.engine).cases()
        unknown = uuid4()
        path = f"/lab/cases/{case.id}/check"
        for response, expected in (
            (anon.post(path, data={"csrf_token": token}), 401),
            (nurse.post(path, data={"csrf_token": csrf(nurse)}), 403),
            (actor.post(path, data={"csrf_token": "bad"}), 403),
            (actor.post(f"/lab/cases/{unknown}/check", data={"csrf_token": token}), 404),
            (privacy.get(f"/lab?stage=CRITICAL_PENDING&selected_id={case.id}", follow_redirects=False), 403),
            (actor.get(f"/lab?stage=CRITICAL_PENDING&selected_id={unknown}", follow_redirects=False), 404),
        ):
            assert response.status_code == expected
            assert all(value not in response.text + response.headers.get("location", "")
                       for value in (str(case.id), str(unknown), "/lab?selected_id="))
        general = actor.get("/lab?stage=INVALID")
        assert general.status_code == 422 and 'href="/dashboard"' in general.text


def test_lab_moved_selection_has_no_form_until_same_case_reopened(parts):
    app, auth, _, service = parts
    make_staff(auth, "filtera", ["ADMIN"])
    make_staff(auth, "filterb", ["DOCTOR"])
    with client_for(app) as a, client_for(app) as b:
        login(a, "filtera")
        login(b, "filterb")
        ta, tb = csrf(a), csrf(b)
        for n in (1, 2):
            receipt, ref = UUID(int=n), f"TEST-FILTER-{n}"
            source_order(service.engine, receipt, ref)
            assert lab_intake(a, ta, repeat=n > 1, intake_id=str(receipt), report_ref=ref).status_code == 303
            assert lab_result(a, ta, receipt, report_ref=ref).status_code == 303
        url = f"/lab?stage=REVIEW_PENDING&selected_id={receipt}"
        path = f"/lab/cases/{receipt}/"
        assert path + "mark-critical" in a.get(url).text
        assert b.post(path + "mark-critical", data={"version": 2, "critical_items": ["AST"],
                      "csrf_token": tb}, follow_redirects=False).status_code == 303
        for old in (url, f"/lab?stage=HELD&selected_id={receipt}", f"/lab?stage=DONE&selected_id={receipt}"):
            response = a.get(old, follow_redirects=False)
            assert "목록" in response.text
            assert path + "report-critical" in assert_lab_return(a, response, service.engine, receipt, 422)
        assert b.post(path + "report-critical", data={"version": 3, "reported_items": ["AST"],
                      "csrf_token": tb}, follow_redirects=False).status_code == 303
        response = a.get(f"/critical?selected_id={receipt}")
        assert path + "check" in assert_lab_return(a, response, service.engine, receipt, 422)


@pytest.mark.parametrize("stage", ["CHECK_PENDING", "CRITICAL_PENDING", "DONE"])
def test_lab_one_snapshot_during_hold_commit(parts, stage, clock, tmp_path, monkeypatch):
    app, auth, logger, service = parts
    make_staff(auth, "snapshotview", ["ADMIN"])
    make_staff(auth, "snapshotedit", ["DOCTOR"])
    other = create_engine(database_url())
    app2 = create_app(ManualDashboardService(clock=clock, store=PostgresStore(other), export_dir=tmp_path),
                      auth=AuthService(other, clock), access_log=AccessLogger(other, clock))
    try:
        with client_for(app) as a, client_for(app2) as b:
            login(a, "snapshotview")
            login(b, "snapshotedit")
            ta, tb = csrf(a), csrf(b)
            assert ordered_intake(a, ta).status_code == 303
            [case] = PostgresLabStore(other).cases()
            path = f"/lab/cases/{case.id}/"
            assert lab_result(a, ta, case.id).status_code == 303
            choice = {"critical_items": ["AST"]} if stage == "CRITICAL_PENDING" else {"no_critical": "1"}
            assert a.post(path + "mark-critical", data={"version": 2, "csrf_token": ta, **choice},
                          follow_redirects=False).status_code == 303
            if stage == "DONE":
                assert a.post(path + "check", data={"version": 3, "csrf_token": ta},
                              follow_redirects=False).status_code == 303
            [before] = PostgresLabStore(other).cases()
            assert before.stage == stage
            store = app.state.lab_service._store
            read = store.cases
            seen, resume = Event(), Event()

            def pause():
                rows = read()
                seen.set()
                assert resume.wait(10)
                return rows

            url = f"/critical?selected_id={case.id}" if stage == "CRITICAL_PENDING" else (
                f"/lab?stage={stage}&selected_id={case.id}")
            with monkeypatch.context() as patch, ThreadPoolExecutor(max_workers=1) as pool:
                patch.setattr(store, "cases", pause)
                pending = pool.submit(a.get, url)
                try:
                    assert seen.wait(5)
                    assert b.post(path + "hold", data={"version": before.version, "csrf_token": tb,
                                  "confirmed": "1", "reason": "CORRECTION"}, follow_redirects=False).status_code == 303
                finally:
                    resume.set()
                page = pending.result(timeout=5).text
            assert page.count("selected-row") == 1 and f"{case.id} · v{before.version}" in page
            assert "회차 보류 · 정정 요청" not in page and "혈액 회차 보류 1건" not in page
            if stage == "CHECK_PENDING":
                assert path + "check" in page
                assert a.post(path + "check", data={"version": before.version, "csrf_token": ta}).status_code == 409
            if stage == "CRITICAL_PENDING":
                assert 'aria-label="보고 대기 1건"' in page and path + "report-critical" in page
            if stage == "DONE":
                assert "확인된 기록" in page
            latest = a.get(f"/lab?stage=HELD&selected_id={case.id}").text
            assert latest.count("selected-row") == 1 and f"{case.id} · v{before.version + 1}" in latest
            assert "회차 보류 · 정정 요청" in latest and "혈액 회차 보류 1건" in latest
            assert path + "check" not in latest and logger.verify()["ok"]
    finally:
        other.dispose()


def test_lab_recovery_lookup_failure_and_foreign_preview_hide_target(parts, monkeypatch):
    app, auth, _, service = parts
    make_staff(auth, "returnowner", ["ADMIN"])
    make_staff(auth, "returnpeer", ["DOCTOR"])
    with client_for(app) as owner, client_for(app) as peer:
        login(owner, "returnowner")
        login(peer, "returnpeer")
        ta, tb = csrf(owner), csrf(peer)
        assert ordered_intake(owner, ta).status_code == 303
        [case] = PostgresLabStore(service.engine).cases()
        from pdf_helpers import pdf_bytes
        preview = owner.post(f"/lab/pdf/preview/{case.id}", data={"csrf_token": ta},
                             files={"file": ("synthetic.pdf", pdf_bytes())}, follow_redirects=False)
        foreign = peer.post(preview.headers["location"].replace("/preview/", "/commit/"),
                            data={"csrf_token": tb, "acknowledged": "1"})
        assert foreign.status_code == 404 and str(case.id) not in foreign.text and "/lab?selected_id=" not in foreign.text

        def unavailable(_):
            raise RuntimeError("SYNTHETIC_LOOKUP_FAILURE")

        monkeypatch.setattr(app.state.lab_service, "known_id", unavailable)
        failed = lab_result(owner, ta, case.id, received_date="2026-11-04")
        assert failed.status_code == 422 and "종결을 중지" in failed.text
        assert all(value not in failed.text for value in ("SYNTHETIC_LOOKUP_FAILURE", str(case.id), "/lab?selected_id="))
        assert PostgresLabStore(service.engine).cases() == [case]


def test_lab_first_review_committed_before_response_loss_returns_to_saved_state(parts, monkeypatch):
    from app.kernel.database import after_commit

    app, auth, logger, service = parts
    engine = service.engine
    make_staff(auth, "reviewlost", ["DOCTOR"])
    with client_for(app) as client:
        login(client, "reviewlost")
        token = csrf(client)
        assert ordered_intake(client, token).status_code == 303
        [case] = PostgresLabStore(engine).cases()
        assert lab_result(client, token, case.id).status_code == 303
        original = logger.record

        def lost():
            raise RuntimeError("SYNTHETIC_LOST_CONFIRMATION")

        def interrupt(**values):
            original(**values)
            if values["target_type"] == "lab_critical_mark":
                after_commit(engine, lost)

        monkeypatch.setattr(logger, "record", interrupt)
        path = f"/lab/cases/{case.id}/"
        error = client.post(path + "mark-critical", data={"csrf_token": token, "version": 2,
                            "critical_items": ["AST"]}, follow_redirects=False)
        assert "미저장으로 단정" in error.text and "SYNTHETIC_LOST_CONFIRMATION" not in error.text
        page = assert_lab_return(client, error, engine, case.id, 500)
        assert path + "report-critical" in page and path + "check" not in page
        assert sum(r.target_type == "lab_critical_mark" for r in logs(engine)) == 1
        assert logger.verify()["ok"]
