"""복원 후의 수기 대조 모의 연습. 운영 입력·자동 동기화·재개 기능이 아니다."""

from datetime import date, datetime, timezone
from io import BytesIO
import os

from openpyxl import Workbook
from sqlalchemy import create_engine, text

from app.kernel.access_log import AccessLogger
from app.modules.endoscopy_pathology.ledger_db import PostgresStore
from app.modules.endoscopy_pathology.manual_dashboard import ManualDashboardService
from app.modules.screening_lab.dashboard import LabDashboardService
from app.modules.screening_lab.store import PostgresLabStore
from scripts.backup_check import ORIGINAL, app_rows, check_rows, database_rows


class RecoveryClock:
    def now(self):
        return datetime(2026, 11, 7, 1, tzinfo=timezone.utc)


def can_resume(*, unresolved, operator, reviewer, rechecked, approved):
    """리허설의 수동 확인표. 서명·결재를 대신하지 않는다."""
    return (unresolved == [] and bool(operator and reviewer and operator != reviewer)
            and rechecked is True and approved is True)


def confirm_supplement(cases, *, intake_verified, excel_verified):
    """합성 혈액 보충 1건의 수동 확인 조건. 조회 결과가 비었다는 이유만으로 쓰지 않는다."""
    if not (intake_verified and excel_verified):
        raise ValueError("UNCONFIRMED_SUPPLEMENT")
    if any(c.record.chart_no == "T-3002" or c.record.report_ref == "TEST-RECOVERY-02" for c in cases):
        raise ValueError("DUPLICATE_SUPPLEMENT")


def review_clo(service):
    # 기존 엑셀의 원본·정정본과 제외 행. 취소로 빠진 당월 건은 DB에서 지우지 않는다.
    book = Workbook()
    sheet = book.active
    sheet.append(["검사일", "차트번호", "수진자명", "성별", "CLO결과"])
    october, november = date(2026, 10, 31), date(2026, 11, 5)
    sheet.append([october, "T-2001", "합성씨엘오가", "F", ""])
    sheet.append([october, "T-2001", "합성씨엘오가", "F", "-"])
    sheet.append([november, "T-2003", "합성수식", "M", "=1+1"])
    sheet.append([november, None, "합성필수누락", "F", ""])
    data = BytesIO()
    book.save(data)
    result = service.reconcile(data.getvalue(), "clo", october, november)
    issues = [(i.row, i.code) for i in result["issues"]]
    if (not result["incomplete"] or result["new_total"] or result["pending_total"] != 1
            or [m["entry"].chart_no for m in result["missing"]] != ["T-2002"]
            or issues != [(2, "DUPLICATE_REVIEW"), (3, "DUPLICATE_REVIEW"),
                          (4, "UNREADABLE_CELL"), (5, "REQUIRED_MISSING")]):
        raise ValueError("MANUAL_REVIEW_REQUIRED")
    return issues


def rehearse(engine):
    clock = RecoveryClock()
    service = ManualDashboardService(clock=clock, store=PostgresStore(engine))
    lab = LabDashboardService(clock=clock, store=PostgresLabStore(engine))
    # 응답이 유실된 건은 원접수·접수번호·결과지로 재조회한다. 이미 있으면 다시 쓰지 않는다.
    existing = [c for c in lab.snapshot()["cases"] if c.record.report_ref == "TEST-BACKUP-0001"]
    if len(existing) != 1 or existing[0].record.chart_no != "T-BACKUP0001":
        raise ValueError("UNRESOLVED_COMMIT")
    holds = review_clo(service)
    # T-1002의 원 인계 기록은 11/5, 복귀일은 11/7이다. 전체 당일 인계를 호출하면 안 된다.
    pending = service.snapshot(stage="HANDOFF_PENDING")["cases"]
    if [e.chart_no for e in pending] != ["T-1002"]:
        raise ValueError("HANDOFF_HOLD_REQUIRED")
    holds.extend(["취소 근거 확인", "과거 인계일 보존 불가"])
    # 독립 수기 대장과 원접수에서 누락 확정된 혈액 1건만 원일자로 보충한다.
    with engine.connect() as db:
        staff = db.execute(text("SELECT id FROM staff WHERE username='backup-check'")).scalar_one()
    with lab.transaction():
        confirm_supplement(lab.snapshot()["cases"], intake_verified=True, excel_verified=True)
        case = lab.register(chart_no="T-3002", patient_name="합성보충", received_date=date(2026, 11, 5),
                            exam_kinds=["일반검진6종"], registered_by="backup-check")
        lab.enter_result(case, report_ref="TEST-RECOVERY-02", report_date=date(2026, 11, 6),
                         rows=[], qualitative={}, no_flagged=True, entered_by="backup-check")
        AccessLogger(engine, clock).record(actor_id=staff, actor_label="backup-check", client_ip="local",
            action="CREATE", target_type="synthetic_supplement", subjects=["T-3002"])
    check_rows(app_rows(engine, clock), RECOVERED)
    if can_resume(unresolved=holds, operator="합성입력", reviewer="합성검토", rechecked=True, approved=True):
        raise ValueError("UNRESOLVED_RECOVERY")


RECOVERED = (*ORIGINAL, ("LAB", "T-3002", "2026-11-05", "CHECK_PENDING", None, "2026-11-06"))


def recheck(db):
    db.exec_driver_sql("SET TRANSACTION READ ONLY")
    check_rows(database_rows(db), RECOVERED)
    if db.exec_driver_sql("SELECT count(*) FROM ledger_handoffs").scalar_one() != 1:
        raise ValueError("PAST_HANDOFF_CHANGED")


def main():
    if (os.environ.get("CORIOPS_BACKUP_REHEARSAL"), os.environ.get("PGHOST"),
            os.environ.get("PGDATABASE")) != ("1", "restore", "coriops_restore_test"):
        raise SystemExit("SYNTHETIC_RESTORE_DB_REQUIRED")
    engine = create_engine("postgresql+psycopg://", hide_parameters=True)
    with engine.connect() as db:
        role = db.exec_driver_sql("SELECT session_user").scalar_one()
    if role == "nexus_app":
        rehearse(engine)
        print("SUPPLEMENTED")
    elif role == "nexus_backup":
        with engine.connect() as db:
            recheck(db)
        print("HOLD_EXCEL")
    else:
        raise SystemExit("REHEARSAL_ROLE_REQUIRED")


if __name__ == "__main__":
    main()
