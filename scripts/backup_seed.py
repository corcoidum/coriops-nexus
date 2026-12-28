"""백업 리허설의 새 합성 DB에만 접수·결과·계정·접속기록을 만든다."""

from datetime import date, datetime, timedelta, timezone
import os
from pathlib import Path
from tempfile import TemporaryDirectory

from sqlalchemy import create_engine, text

from app.kernel.access_log import AccessLogger
from app.kernel.auth import AuthService
from app.modules.endoscopy_pathology.ledger_db import PostgresStore
from app.modules.endoscopy_pathology.manual_dashboard import ManualDashboardService
from app.modules.screening_lab.dashboard import LabDashboardService
from app.modules.screening_lab.store import PostgresLabStore


class FixedClock:
    def now(self):
        return datetime(2026, 11, 5, 1, tzinfo=timezone.utc)


def seed_legacy():
    if (os.environ.get("CORIOPS_BACKUP_REHEARSAL"), os.environ.get("PGHOST"),
            os.environ.get("PGDATABASE")) != ("1", "source", "coriops_backup_demo"):
        raise SystemExit("SYNTHETIC_BACKUP_DB_REQUIRED")
    engine = create_engine("postgresql+psycopg://")
    clock = FixedClock()
    staff = AuthService(engine, clock).create_staff("backup-check", "테스트백업직원", ["ADMIN"], os.environ["PGPASSWORD"],
        changed_by=None, reason="합성 백업 리허설", must_change_password=False)
    lab = LabDashboardService(clock=clock, store=PostgresLabStore(engine))
    with lab.transaction():
        case_id = lab.register(chart_no="T-BACKUP0001", patient_name="테스트백업", received_date=date(2026, 11, 5),
                               exam_kinds=["일반검진6종"], registered_by="backup-check")
        lab.enter_result(case_id, report_ref="TEST-BACKUP-0001", report_date=date(2026, 11, 5),
            rows=[("AST", "52", "H")], qualitative={}, no_flagged=False, entered_by="backup-check")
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
                         exam_kinds=["일반검진6종"], registered_by="backup-check")
            AccessLogger(engine, clock).record(actor_id=staff, actor_label="backup-check", client_ip="local",
                action="CREATE", target_type="backup_rehearsal", subjects=["T-1001", "T-1002", "T-2001", "T-2002", "T-3001"])
        service.export(actor_id=staff)
        # 복원본의 점검 이력 보호도 실제 1행을 대상으로 확인한다.
        AccessLogger(engine, clock).add_review(staff, clock.now() - timedelta(days=1), clock.now(), "합성 복원 점검")
        service.tasks.run()
    engine.dispose()
    print("THREE_LEDGERS_OK")


if __name__ == "__main__":
    seed_ledgers()
