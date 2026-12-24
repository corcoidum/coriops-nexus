"""백업 리허설의 새 합성 DB에만 접수·결과·계정·접속기록을 만든다."""

from base64 import b64encode
from contextlib import contextmanager
import json
from datetime import date, datetime, timedelta, timezone
import os
import secrets
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from uuid import UUID, uuid4

from sqlalchemy import create_engine, text

from app.kernel.access_log import AccessLogger
from app.kernel.auth import AuthService
from app.modules.endoscopy_pathology.ledger_db import PostgresStore
from app.modules.endoscopy_pathology.manual_dashboard import ManualDashboardService
from app.modules.screening_lab.dashboard import LabDashboardService
from app.modules.screening_lab.store import PostgresLabStore


REVIEW_NUMBERS = (1, 2, 3, 4, 5, 6, 7, 8, 9)


class FixedClock:
    minute = 0

    def now(self):
        return datetime(2026, 11, 5, 1, self.minute, tzinfo=timezone.utc)


@contextmanager
def lab_client(engine, clock, username):
    """합성 원본 또는 혈액 전용 사본에서만 임시 계정으로 실제 로그인·CSRF·감사를 거친다."""
    with engine.connect() as db:
        database, role = db.exec_driver_sql("SELECT current_database(), session_user").one()
    if (os.environ.get("CORIOPS_BACKUP_REHEARSAL") != "1" or role != "nexus_app"
            or (os.environ.get("PGHOST"), database) not in {
                ("source", "coriops_backup_demo"), ("restore", "trial_lab_restore_test")}):
        raise RuntimeError("SYNTHETIC_LAB_DB_REQUIRED")

    from fastapi.testclient import TestClient
    from app.main import create_app

    auth = AuthService(engine, clock)
    password = secrets.token_hex(24)
    auth.create_staff(username, "합성혈액직원", ["ADMIN"], password, changed_by=None,
                      reason="합성 복원 검증", must_change_password=False)
    app = create_app(ManualDashboardService(clock=clock, store=PostgresStore(engine)),
                     auth=auth, access_log=AccessLogger(engine, clock))
    with TestClient(app, base_url="https://testserver", client=("127.0.0.1", 50000),
                    follow_redirects=False) as client:
        if client.post("/login", data={"username": username, "password": password}).status_code != 303:
            raise RuntimeError("LAB_LOGIN_FAILED")
        token = client.get("/account/password").text.split('name="csrf_token" value="')[1].split('"')[0]

        # 원의뢰 회차마다 폼을 먼저 연다. 이후 생성한 회차별 감사와 발급 시 전체 목록 조회를 구별한다.
        requests = [client.get("/lab?new=1").text.split('name="request_id" value="')[1].split('"')[0]
                    for _ in REVIEW_NUMBERS] if username == "lab-review" else []

        def post(path, expected=303, *, request_key=None, **fields):
            if path.startswith("/corrections/"):
                # 독립 대장의 합성 발급 번호만 고정한다. 저장·감사·검증은 실제 앱을 거친다.
                with patch("app.kernel.form_requests.uuid4", side_effect=[UUID(request_key), uuid4()]):
                    page = client.get(path).text
                fields["request_id"] = page.split('name="request_id" value="')[1].split('"')[0]
                if fields["request_id"] != request_key:
                    raise RuntimeError("REQUEST_KEY_MISMATCH")
            if path == "/lab/cases":
                fields["request_id"] = requests.pop()
            if client.post(path, data={"csrf_token": token, **fields}).status_code != expected:
                raise RuntimeError("LAB_REQUEST_FAILED")

        yield post


def seed_reviews(engine, clock):
    # 두 합성 직원이 남긴 검토·보고 시각과 버전이 서로 구별되도록 순서대로 실행한다.
    with lab_client(engine, clock, "lab-review") as review, lab_client(engine, clock, "lab-report") as report:
        paths = {}
        for n in REVIEW_NUMBERS:
            receipt = f"00000000-0000-0000-0000-00000000310{n}"
            paths[n] = f"/lab/cases/{receipt}"
            review("/lab/cases", chart_no=f"T-310{n}", patient_name=f"합성혈액{n}", intake_id=receipt,
                   received_date="2026-11-05", exam_kinds=["일반검진6종"], report_ref=f"TEST-LAB-0{n}")
        clock.minute = 1
        for n, path in paths.items():
            extra = n in (8, 9)
            review(path + "/result", version=1, received_date="2026-11-05", exam_kinds=["일반검진6종"],
                   report_ref=f"TEST-LAB-0{n}", report_date="2026-11-05", item_name=["AST", "Hb", "GGT"] if extra else ["AST", "Hb"],
                   item_value=["52", "8", "28"] if extra else ["52", "8"],
                   item_flag=["H", "L", "H"] if extra else ["H", "L"])
        clock.minute = 2
        review(paths[1] + "/mark-critical", version=2, critical_items=["AST", "Hb"])
        review(paths[2] + "/mark-critical", version=2, critical_items=["Hb"])
        review(paths[3] + "/mark-critical", version=2, critical_items=["AST"])
        review(paths[4] + "/mark-critical", version=2, critical_items=["AST"])
        for n in (5, 6, 7, 8, 9):
            review(paths[n] + "/mark-critical", version=2, critical_items=["Hb"])
        clock.minute = 3
        report(paths[2] + "/report-critical", version=3, reported_items=["Hb"])
        report(paths[3] + "/report-critical", version=3, reported_items=["AST"])
        report(paths[4] + "/report-critical", version=3, reported_items=["AST"])
        for n in (5, 6, 8):
            report(paths[n] + "/report-critical", version=3, reported_items=["Hb"])
        clock.minute = 4
        report(paths[5] + "/check", version=4)
        review(paths[5] + "/hold", version=5, reason="LATE_REPLY", confirmed="1")
        for n in (6, 7, 8, 9):
            review(paths[n] + "/hold", version=4 if n in (6, 8) else 3, reason="CORRECTION", confirmed="1")
        review(paths[6] + "/mark-critical", version=5, critical_items=["AST", "Hb"])
        review(paths[3] + "/mark-critical", version=4, critical_items=["AST", "Hb"])
        # 네 번째는 시작 커밋 뒤 확정 진입 시점의 중단만 모의한다. 시작과 감사는 실제 DB에 남는다.
        with patch.object(LabDashboardService, "mark_critical", side_effect=RuntimeError("SYNTHETIC_STOP")) as stop:
            review(paths[4] + "/mark-critical", 500, version=4, critical_items=["AST", "Hb"])
            stop.assert_called_once()
        with engine.connect() as db:
            key = db.exec_driver_sql("""
                SELECT l.id FROM lab_cases l JOIN patients p ON p.id=l.patient_id WHERE chart_no='T-3001'
            """).scalar_one()
        path = f"/corrections/lab/{key}"
        clock.minute = 5
        review(path, request_key="00000000-0000-4000-8000-000000000001",
               version=1, action="CANCEL", reason="DUPLICATE", evidence="REGISTER", confirmed="1")
        report(path, request_key="00000000-0000-4000-8000-000000000002",
               version=2, action="TAKEOVER", reason="DUPLICATE", evidence="STOP", confirmed="1")
        report(path, request_key="00000000-0000-4000-8000-000000000003",
               version=3, action="RECHECK", reason="DUPLICATE", evidence="ORDER", confirmed="1")
        review("/corrections/lab/00000000-0000-0000-0000-000000003106",
               request_key="00000000-0000-4000-8000-000000000004",
               version=7, action="CORRECT", reason="HOLD", evidence="REPORT", confirmed="1")

        for n in (7, 8, 9):
            review(paths[n].replace("/lab/cases", "/corrections/lab"),
                   request_key=f"00000000-0000-4000-8000-00000000000{n - 2}",
                   version=5 if n == 8 else 4, action="CORRECT", reason="HOLD", evidence="REPORT", confirmed="1")
        # 시작은 실제로 커밋한다. 확정 행과 성공 감사를 쓴 직후 오류를 내서 둘 다 롤백한다.
        original = AccessLogger.record

        def interrupt(logger, **values):
            original(logger, **values)
            if values["target_type"] == "lab_critical_mark":
                raise RuntimeError("SYNTHETIC_CONFIRMATION_FAILURE")

        with patch.object(AccessLogger, "record", interrupt):
            for n in (7, 8, 9):
                version = 6 if n == 8 else 5
                review(paths[n] + "/mark-critical", 500, version=version, critical_items=["AST", "Hb"])
                if n != 7:
                    review(paths[n] + "/mark-critical", 500, version=version + 1, critical_items=["AST", "Hb", "GGT"])


def seed_legacy():
    if (os.environ.get("CORIOPS_BACKUP_REHEARSAL"), os.environ.get("PGHOST"),
            os.environ.get("PGDATABASE")) != ("1", "source", "coriops_backup_demo"):
        raise SystemExit("SYNTHETIC_BACKUP_DB_REQUIRED")
    engine = create_engine("postgresql+psycopg://")
    clock = FixedClock()
    staff = AuthService(engine, clock).create_staff("backup-check", "테스트백업직원", ["ADMIN"], os.environ["PGPASSWORD"],
        changed_by=None, reason="합성 백업 리허설", must_change_password=False)
    # 최신 ORM에는 0005에 없는 검토 열이 있다. 구버전 원행을 그대로 만든다.
    from app.kernel.database import transaction
    with transaction(engine) as db:
        db.exec_driver_sql("""
            INSERT INTO patients (id, chart_no, name, created_at, updated_at)
            VALUES (gen_random_uuid(), 'T-BACKUP0001', '테스트백업', now(), now())
        """)
        db.exec_driver_sql("""
            INSERT INTO lab_cases (id, patient_id, received_date, exam_kinds, report_ref, report_date,
                items, result_received, result_entered_at, result_entered_by, registered_by,
                critical_marked_by, critical_reported_by, checked_by, created_at, updated_at, version)
            SELECT gen_random_uuid(), id, '2026-11-05', '["일반검진6종"]', 'TEST-BACKUP-0001', '2026-11-05',
                '[{"name":"AST","value":"52","flag":"H","critical":false}]', true, now(), 'backup-check',
                'backup-check', '', '', '', now(), now(), 2 FROM patients WHERE chart_no='T-BACKUP0001'
        """)
        AccessLogger(engine, clock).record(actor_id=staff, actor_label="backup-check", client_ip="127.0.0.1",
            action="CREATE", target_type="backup_rehearsal", subjects=["T-BACKUP0001"])
    engine.dispose()
    print("SYNTHETIC_SEED_OK")


def seed_ledgers():
    """0005 호환 시험을 마친 후 앱 계정으로 전월 미결과 당월 접수를 추가한다."""
    if (os.environ.get("CORIOPS_BACKUP_REHEARSAL"), os.environ.get("PGHOST"), os.environ.get("PGDATABASE"),
            os.environ.get("PGUSER")) != ("1", "source", "coriops_backup_demo", "nexus_app"):
        raise SystemExit("SYNTHETIC_APP_REQUIRED")
    engine = create_engine("postgresql+psycopg://")
    clock = FixedClock()
    october, november = date(2026, 10, 31), date(2026, 11, 5)
    with engine.connect() as db:
        staff = db.execute(text("SELECT id FROM staff WHERE username='backup-check'")).scalar_one()
    with TemporaryDirectory() as folder:
        service = ManualDashboardService(clock=clock, store=PostgresStore(engine), export_dir=Path(folder))
        with service.transaction():
            service.register("BIOPSY", "T-1001", "합성조직가", october, procedure_type="stomach", specimen_count="2")
            service.handoff("합성접수", "합성인계", "합성수령", 2)
            service.register("BIOPSY", "T-1002", "합성조직나", november, procedure_type="colon", specimen_count="1")
            service.register("CLO", "T-2001", "합성씨엘오가", october, sex="F")
            clo = service.register("CLO", "T-2002", "합성씨엘오나", november, sex="M")
            service.receive(clo, "", "+", "")
            lab = LabDashboardService(clock=clock, store=PostgresLabStore(engine))
            lab.register(chart_no="T-3001", patient_name="합성혈액가", received_date=october,
                         exam_kinds=["일반검진6종"], registered_by="backup-check",
                         intake_id=UUID("00000000-0000-0000-0000-000000003001"))
            AccessLogger(engine, clock).record(actor_id=staff, actor_label="backup-check", client_ip="local",
                action="CREATE", target_type="backup_rehearsal", subjects=["T-1001", "T-1002", "T-2001", "T-2002", "T-3001"])
        original = service.export(actor_id=staff)
        # 백업점에는 조직 사본 한 건과 미제출 CLO 최초 폼, 미제출 조직 재출력 폼이 있다.
        context = service.excel_context()
        unsubmitted = {kind: str(service.issue_output(staff, prefix, context)[0])
                       for kind, prefix in service.export_scopes().items()}
        payload = dict(unsubmitted=unsubmitted, original=str(original.id),
                       workbook=b64encode((Path(folder) / original.file_name).read_bytes()).decode("ascii"))
        # 복원본의 점검 이력 보호도 실제 1행을 대상으로 확인한다.
        AccessLogger(engine, clock).add_review(staff, clock.now() - timedelta(days=1), clock.now(), "합성 복원 점검")
        service.tasks.run()
    seed_reviews(engine, clock)
    engine.dispose()
    # 합성 원본 파일은 검증 부모의 메모리에서 복원 사본으로만 전달한다.
    print(json.dumps(payload))


if __name__ == "__main__":
    seed_ledgers()
