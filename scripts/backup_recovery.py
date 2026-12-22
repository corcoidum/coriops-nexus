"""복원 후의 수기 대조 모의 연습. 운영 입력·자동 동기화·재개 기능이 아니다."""

from datetime import date, datetime, timezone
from io import BytesIO
import os
import sys

from openpyxl import Workbook
from sqlalchemy import create_engine, text

from app.kernel.access_log import AccessLogger
from app.modules.endoscopy_pathology.ledger_db import PostgresStore
from app.modules.endoscopy_pathology.manual_dashboard import ManualDashboardService
from app.modules.screening_lab.dashboard import LabDashboardService
from app.modules.screening_lab.store import PostgresLabStore
from scripts.audit_checkpoint import parse
from scripts.backup_check import ORIGINAL, app_rows, check_rows, database_rows


class RecoveryClock:
    def now(self):
        return datetime(2026, 11, 7, 1, tzinfo=timezone.utc)


def coverage_holds(events, before, after, *, restored_at, confirmed_at, outage_at, final_sequence):
    """합성 원기록과 두 구간의 대조 완료 목록을 비교한다. 순번은 이 모의 대장에서 1부터 시작한다."""
    start = min(restored_at, confirmed_at)
    if (not events or [row[0] for row in events] != list(range(1, final_sequence + 1))
            or start > outage_at):
        return ["전환 마감 순번 또는 구간 미확인"]
    holds = []
    if before != [row for row in events if start <= row[1] < outage_at]:
        holds.append("장애 전 대조 미완료")
    if after != [row for row in events if outage_at <= row[1]]:
        holds.append("장애 후 대조 미완료")
    return holds


def can_resume(*, unresolved, operator, reviewer, rechecked, approved):
    """리허설의 수동 확인표. 서명·결재를 대신하지 않는다."""
    return (unresolved == [] and bool(operator and reviewer and operator != reviewer)
            and rechecked is True and approved is True)


def rehearse_cutover():
    """실제 DB 보충과 별개로, 수기 마감 중 추가 기록이 있는 날을 모의한다."""
    def at(hour, minute=0):
        return datetime(2026, 11, 5, hour, minute)

    bounds = dict(restored_at=at(10), confirmed_at=at(10, 30), outage_at=at(11), final_sequence=10)
    # 원접수·회신 및 변경 근거에서 별도 작성한 순번, 시각, 유형, 합성 키
    events = [
        (1, at(10, 10), "접수", "T-4001"),  # 백업 후 정상 저장, 마지막 확인점보다 이르다.
        (2, at(10, 30), "회신", "T-4001"),
        (3, at(10, 40), "정정", "T-4001"),
        (4, at(10, 50), "취소", "T-4002"),
        (5, at(10, 59), "미확정", "T-4003"),
        (6, at(11), "접수", "T-4004"),
        (7, at(11, 5), "회신", "T-4004"),
        (8, at(11, 10), "정정", "T-4004"),
        (9, at(11, 15), "미확정", "T-4005"),
        (10, at(11, 20), "취소", "T-4004"),
    ]
    sheet = Workbook().active
    for event in events[:-1]:
        sheet.append(event)
    before, after = list(sheet.values)[:5], list(sheet.values)[5:]
    sheet.append(events[-1])  # 대조 중 엑셀에 10번이 추가됐다. 9번에서 마감하면 안 된다.
    final = list(sheet.values)[5:]
    for early, late in ((before[1:], final), (before, after)):
        holds = coverage_holds(events, early, late, **bounds)
        if can_resume(unresolved=holds, operator="합성입력", reviewer="합성검토", rechecked=True, approved=True):
            raise ValueError("INCOMPLETE_CUTOVER_ACCEPTED")
    if coverage_holds(events, before, final, **bounds):
        raise ValueError("COMPLETE_CUTOVER_REJECTED")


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
    rehearse_cutover()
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
            action="CREATE", target_type="synthetic_supplement", subjects=["T-3002"], detail_count=1)
    check_rows(app_rows(engine, clock), RECOVERED)
    if can_resume(unresolved=holds, operator="합성입력", reviewer="합성검토", rechecked=True, approved=True):
        raise ValueError("UNRESOLVED_RECOVERY")


RECOVERED = (*ORIGINAL, ("LAB", "T-3002", "2026-11-05", "CHECK_PENDING", None, "2026-11-06", None,
                         "TEST-RECOVERY-02"))


def check_supplement_audit(rows, baseline_count, staff_id):
    expected = (baseline_count + 1, "synthetic_supplement", "T-3002", "CREATE", staff_id, "backup-check", 1, "OK")
    if list(rows) != [expected]:
        raise ValueError("SUPPLEMENT_AUDIT_MISMATCH")


def recheck(db, baseline_count):
    db.exec_driver_sql("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
    check_rows(database_rows(db), RECOVERED)
    staff_id = db.execute(text("SELECT id FROM staff WHERE username='backup-check'")).scalar_one()
    # 외부 기준 뒤의 전체 행을 읽어 무관한 정상 접속이나 추가 중복도 거부한다.
    rows = db.execute(text("""
        SELECT sequence_no, target_type, subject_ref, action, actor_id, actor_label, detail_count, outcome
        FROM access_logs WHERE sequence_no > :baseline ORDER BY sequence_no
    """), {"baseline": baseline_count})
    check_supplement_audit(rows, baseline_count, staff_id)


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
            recheck(db, parse(sys.stdin.read())["count"])
        print("HOLD_EXCEL")
    else:
        raise SystemExit("REHEARSAL_ROLE_REQUIRED")


if __name__ == "__main__":
    main()
