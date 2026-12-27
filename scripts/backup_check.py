"""별도 읽기 연결의 DB 기준표와 앱 조회를 독립된 합성 원접수 목록에 대조한다."""

from collections import Counter
from hashlib import sha256
import json
import os
import sys
from tempfile import TemporaryDirectory

from sqlalchemy import create_engine

from app.kernel.web import UserError
from app.modules.endoscopy_pathology.ledger_db import PostgresStore
from app.modules.endoscopy_pathology.output_control import proof
from app.modules.endoscopy_pathology.manual_dashboard import ManualDashboardService
from app.modules.screening_lab.dashboard import LabDashboardService
from app.modules.screening_lab.store import PostgresLabStore
from app.schema_check import guard_fault, version_fault
from scripts.backup_corrections import negative_controls, read_rows, verify_rows
from scripts.backup_lab_check import RECEIPTS, REVIEW_STAGE_SQL, check_lab_app, check_lab_sql
from scripts.backup_seed import FixedClock
from scripts.prepare_db import GUARDS, TABLES


PROTECTED_TABLES = ("access_logs", "access_log_reviews", "permission_history", "ledger_exports", "lab_orders", "lab_holds", "form_events", "correction_events")


# 접수 순서와 이월·회신을 먼저 정한 대조용 원본. seed·DB·출력 파일로부터 만들지 않는다.
# 장부, 합성 차트, 원검사/접수일, 단계, 위탁일, 회신일, 조직검체 병 수, 혈액 접수번호
ORIGINAL = (
    ("BIOPSY", "T-1001", "2026-10-31", "RESULT_PENDING", "2026-11-05", None, 2, None),
    ("BIOPSY", "T-1002", "2026-11-05", "HANDOFF_PENDING", None, None, 1, None),
    ("CLO", "T-2001", "2026-10-31", "RESULT_PENDING", None, None, None, None),
    ("CLO", "T-2002", "2026-11-05", "CLOSED", None, "2026-11-05", None, None),
    ("LAB", "T-3001", "2026-10-31", "HOLD", None, None, None, ""),
    ("LAB", "T-BACKUP0001", "2026-11-05", "REVIEW_PENDING", None, "2026-11-05", None, "TEST-BACKUP-0001"),
    ("LAB", "T-3101", "2026-11-05", "CRITICAL_PENDING", None, "2026-11-05", None, "TEST-LAB-01"),
    ("LAB", "T-3102", "2026-11-05", "CHECK_PENDING", None, "2026-11-05", None, "TEST-LAB-02"),
    ("LAB", "T-3103", "2026-11-05", "CRITICAL_PENDING", None, "2026-11-05", None, "TEST-LAB-03"),
    ("LAB", "T-3104", "2026-11-05", "REVIEW_PENDING", None, "2026-11-05", None, "TEST-LAB-04"),
    ("LAB", "T-3105", "2026-11-05", "HOLD", None, "2026-11-05", None, "TEST-LAB-05"),
    ("LAB", "T-3106", "2026-11-05", "CRITICAL_PENDING", None, "2026-11-05", None, "TEST-LAB-06"),
    ("LAB", "T-3107", "2026-11-05", "CRITICAL_PENDING", None, "2026-11-05", None, "TEST-LAB-07"),
    ("LAB", "T-3108", "2026-11-05", "REVIEW_PENDING", None, "2026-11-05", None, "TEST-LAB-08"),
    ("LAB", "T-3109", "2026-11-05", "CRITICAL_PENDING", None, "2026-11-05", None, "TEST-LAB-09"),
)


def check_rows(rows, expected=ORIGINAL):
    if Counter(rows) != Counter(expected):
        raise ValueError("INTAKE_MISMATCH")


def check_handoffs(rows):
    # 원인계표에 1건·2병. 대기 1병은 제외하고 인계표와 연결된 검체의 합계도 따로 맞춘다.
    if list(rows) != [(1, 2, 1, 2)]:
        raise ValueError("HANDOFF_TOTAL_MISMATCH")


def check_corrections(rows):
    if list(rows) != [(1, 1, "CANCEL", "REGISTER", "lab-review"),
                      (2, 2, "TAKEOVER", "STOP", "lab-report"),
                      (3, 3, "RECHECK", "ORDER", "lab-report")]:
        raise ValueError("CORRECTION_HISTORY_MISMATCH")


def database_rows(db):
    check_lab_sql(db)
    verify_rows(read_rows(db))
    check_corrections(db.exec_driver_sql("""
        SELECT e.step, e.source_version, e.action, e.evidence, s.username
        FROM correction_events e JOIN staff s ON s.id=e.actor_id AND e.actor_label=s.username
        JOIN lab_cases l ON l.id=e.lab_id AND l.version=4 AND NOT l.result_received AND l.items='[]'
        JOIN patients p ON p.id=l.patient_id AND p.chart_no='T-3001'
        WHERE e.reason='DUPLICATE' ORDER BY e.step
    """))
    check_handoffs(db.exec_driver_sql("""
        SELECT h.case_count, h.specimen_count, count(s.exam_id), sum(s.specimen_count)
        FROM ledger_handoffs h LEFT JOIN specimens s ON s.handoff_id=h.id GROUP BY h.id
    """))
    return ledger_rows(db)


def ledger_rows(db):
    # 합성 사례의 단계 근거를 원표에서 직접 읽는다. 앱의 단계 함수와 공유하지 않는다.
    return db.exec_driver_sql(f"""
        SELECT e.kind, p.chart_no, e.exam_date::text,
          CASE WHEN e.kind='BIOPSY' AND s.entrusted_on IS NULL THEN 'HANDOFF_PENDING'
               WHEN r.id IS NULL THEN 'RESULT_PENDING'
               WHEN e.kind='CLO' AND r.result_code='+' THEN 'CLOSED' END,
          s.entrusted_on::text, r.reported_on::text, CASE WHEN e.kind='BIOPSY' THEN s.specimen_count END, NULL
        FROM exams e LEFT JOIN patients p ON e.patient_id=p.id LEFT JOIN specimens s ON s.exam_id=e.id
        LEFT JOIN exam_results r ON r.exam_id=e.id
        UNION ALL
        SELECT 'LAB', p.chart_no, l.received_date::text,
          CASE {REVIEW_STAGE_SQL}
               WHEN l.reviewed_at IS NOT NULL AND l.critical_marked_at IS NOT NULL
                    AND l.critical_reported_at IS NULL THEN 'CRITICAL_PENDING'
               WHEN EXISTS(SELECT FROM correction_events WHERE lab_id=l.id) THEN 'HOLD'
               WHEN EXISTS(SELECT FROM lab_holds WHERE case_id=l.id) THEN 'HOLD'
               WHEN NOT l.result_received AND l.items='[]' THEN 'RESULT_PENDING'
               WHEN l.checked_at IS NOT NULL THEN 'DONE'
               WHEN l.checked_at IS NULL AND l.reviewed_at IS NOT NULL AND l.critical_marked_at IS NOT NULL
                 THEN CASE WHEN l.critical_reported_at IS NULL THEN 'CRITICAL_PENDING' ELSE 'CHECK_PENDING' END
               WHEN l.checked_at IS NULL AND l.reviewed_at IS NULL AND l.reviewed_by IS NULL
                 AND l.review_history='[]' AND l.result_entered_by='backup-check'
                 AND ((l.items->0->>'value'='52' AND l.report_ref='TEST-BACKUP-0001') OR
                      (l.result_received AND l.items='[]' AND l.report_ref='TEST-RECOVERY-02')) THEN 'REVIEW_PENDING' END,
          l.entrusted_date::text, l.report_date::text, NULL, l.report_ref
        FROM lab_cases l LEFT JOIN patients p ON l.patient_id=p.id
    """).tuples().all()


def app_rows(engine, clock=None):
    check_lab_app(engine, clock or FixedClock())
    store = PostgresStore(engine)
    service = ManualDashboardService(clock=clock or FixedClock(), store=store)
    lab = LabDashboardService(clock=clock or FixedClock(), store=PostgresLabStore(engine))
    rows = []
    # 대시보드 snapshot은 규칙을 갱신할 수 있다. 복구 조회는 저장소와 읽기 전용 단계 조회만 쓴다.
    for item in store.entries():
        rows.append((item.kind, item.chart_no, str(item.exam_date), service.stage_of(item.id),
                     item.entrusted_on and str(item.entrusted_on), item.reported_on and str(item.reported_on),
                     item.specimen_count if item.kind == "BIOPSY" else None, None))
    for case in lab.snapshot()["cases"]:
        item = case.record
        rows.append(("LAB", item.chart_no, str(item.received_date), case.stage,
                     item.entrusted_date and str(item.entrusted_date), item.report_date and str(item.report_date),
                     None, item.report_ref))
        if item.chart_no == "T-BACKUP0001" and (case.result_entered_by != "backup-check" or item.items[0].value != "52"):
            raise ValueError("LAB_RESULT_CHANGED")
    if Counter(row.publication for row in store.exports()) != Counter([None, "PUBLISHED"]):
        raise ValueError("PUBLICATION_MISMATCH")
    return rows


def check_owners(rows):
    """원본·복원본이 같은 잘못된 소유자를 가져도 실패한다."""
    inventory = [tuple(row) for row in rows]
    expected_tables = set(TABLES.split(", ")) | {"future_table"}
    if (any(owner != "nexus_migrator" for _, _, owner in inventory)
            or {name for kind, name, _ in inventory if kind == "r"} != expected_tables
            or not any(kind == "i" for kind, _, _ in inventory)
            or {name for kind, name, _ in inventory if kind == "S"} != {"future_table_id_seq"}
            or {name for kind, name, _ in inventory if kind == "function"}
            != {*(name + "()" for name in GUARDS), "future_function()"}):
        raise ValueError("PUBLIC_OBJECT_OWNER_MISMATCH")
    return inventory


def check_triggers(rows):
    # PostgreSQL 16 tgtype 플래그. BEFORE(2), ROW(1), DELETE(8), UPDATE(16), TRUNCATE(32).
    expected = {(table, f"{table}_{suffix}", flags, "O", True, True)
                for table in PROTECTED_TABLES
                for suffix, flags in (("no_update", 2 | 1 | 8 | 16), ("no_truncate", 2 | 32))}
    # 보류 회차의 종결 차단. INSERT(4). 함수와 조건은 schema_check가 정의 전체로 대조한다.
    expected |= {("lab_cases", "lab_cases_held_no_close", 2 | 1 | 16, "O", False, False),
                 ("lab_holds", "lab_holds_lock_case", 2 | 1 | 4, "O", False, True)}
    if {tuple(row) for row in rows} != expected:
        raise ValueError("APPEND_ONLY_TRIGGER_MISMATCH")


def verify_protection(db):
    # 조건·대상 열·인수가 없는 일반 트리거만 허용한다. 같은 이름의 다른 함수는 거부한다.
    check_triggers(db.exec_driver_sql("""
        SELECT c.relname, t.tgname, t.tgtype, t.tgenabled,
               t.tgfoid='public.coriops_append_only()'::regprocedure,
               t.tgqual IS NULL AND t.tgattr=''::int2vector AND t.tgnargs=0 AND t.tgconstraint=0
        FROM pg_trigger t JOIN pg_class c ON c.oid=t.tgrelid
        WHERE c.relnamespace='public'::regnamespace AND NOT t.tgisinternal
    """))
    body = db.exec_driver_sql("""
        SELECT p.prosrc FROM pg_proc p JOIN pg_language l ON l.oid=p.prolang
        WHERE p.oid='public.coriops_append_only()'::regprocedure AND p.prorettype='trigger'::regtype
          AND l.lanname='plpgsql' AND NOT p.prosecdef
    """).scalar_one()
    if " ".join(body.split()) != ("BEGIN RAISE EXCEPTION 'APPEND_ONLY_TABLE: %', TG_TABLE_NAME "
                                  "USING ERRCODE = 'insufficient_privilege'; END;"):
        raise ValueError("APPEND_ONLY_FUNCTION_MISMATCH")
    if version_fault(db) or guard_fault(db):
        raise ValueError("SCHEMA_GUARD_MISMATCH")


def table_signatures(db, *, include_future=True):
    # UUID·연결·버전·결과·규칙·감사 이력 전체를 비교하되 원문은 컨테이너 밖으로 보내지 않는다.
    names = TABLES.split(", ")
    if include_future:
        names.append("future_table")
    tables = {}
    for table in names:
        records = db.exec_driver_sql(
            f'SELECT to_jsonb(t)::text COLLATE "C" FROM {table} t ORDER BY 1').scalars().all()
        tables[table] = [len(records), sha256(json.dumps(records).encode()).hexdigest()]
    return tables


def snapshot(db):
    db.exec_driver_sql("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
    db.exec_driver_sql("SET LOCAL TIME ZONE 'UTC'")
    if db.exec_driver_sql("SELECT session_user").scalar_one() != "nexus_backup":
        raise ValueError("BACKUP_READER_REQUIRED")
    rows = database_rows(db)
    check_rows(rows)
    verify_protection(db)
    owners = check_owners(db.exec_driver_sql("""
        SELECT relkind::text, relname::text, pg_get_userbyid(relowner)
        FROM pg_class WHERE relnamespace='public'::regnamespace AND relkind IN ('r','p','i','I','S')
        UNION ALL
        SELECT 'function', proname || '(' || pg_get_function_identity_arguments(oid) || ')', pg_get_userbyid(proowner)
        FROM pg_proc WHERE pronamespace='public'::regnamespace AND prokind='f'
        ORDER BY 1,2
    """))
    functions = db.exec_driver_sql("""
        SELECT proname, has_function_privilege('nexus_app', oid, 'EXECUTE'),
               has_function_privilege('nexus_backup', oid, 'EXECUTE')
        FROM pg_proc WHERE pronamespace='public'::regnamespace ORDER BY proname
    """).all()
    if functions != [(name, False, False) for name in sorted({*GUARDS, "future_function"})]:
        raise ValueError("FUNCTION_EXECUTE_MISMATCH")
    # 복원 때 FK 생성·검증이 끝나야 한다. 정의도 전후 비교해 제약 자체가 사라진 경우를 잡는다.
    foreign_keys = db.exec_driver_sql("""
        SELECT conrelid::regclass::text, conname, pg_get_constraintdef(oid), convalidated
        FROM pg_constraint WHERE connamespace='public'::regnamespace AND contype='f' ORDER BY 1,2
    """).all()
    if (not foreign_keys or not all(row.convalidated for row in foreign_keys)
            or db.exec_driver_sql("SELECT count(*) FROM specimens").scalar_one() != 4):
        raise ValueError("UNVERIFIED_FOREIGN_KEYS")
    exports = db.exec_driver_sql("""
        SELECT x.actor_id, x.row_count,
          ARRAY(SELECT a.subject_ref FROM access_logs a WHERE a.action='EXPORT'
                AND a.outcome='PREPARED:'||x.id AND a.actor_id=x.actor_id AND a.detail_count=x.row_count
                ORDER BY a.subject_ref) AS prepared,
          (SELECT count(*) FROM access_logs a WHERE a.action='EXPORT_FILE' AND a.target_type=x.id::text
             AND a.actor_id=x.actor_id AND a.detail_count=x.row_count AND a.outcome='PUBLISHED') AS published
        FROM ledger_exports x ORDER BY x.actor_id NULLS FIRST
    """).all()
    subjects = db.exec_driver_sql("SELECT patient_id::text FROM exams WHERE kind='BIOPSY' ORDER BY 1").scalars().all()
    if (len(exports) != 2 or exports[0].actor_id is not None or exports[1].actor_id is None
            or exports[1].row_count != 2 or exports[1].prepared != subjects or exports[1].published != 1):
        raise ValueError("EXPORT_AUDIT_MISMATCH")
    tables = table_signatures(db)
    # 시험용 미래 표의 기본 거부 시험이 끝난 시점의 최종 권한도 원본과 같아야 한다.
    grants = db.exec_driver_sql("""
        SELECT table_name, grantee, privilege_type, is_grantable
        FROM information_schema.table_privileges
        WHERE table_schema='public' AND grantee IN ('nexus_backup','PUBLIC')
        ORDER BY 1,2,3
    """).all()
    if set(grants) != {(table, "nexus_backup", "SELECT", "NO") for table in tables}:
        raise ValueError("BACKUP_GRANT_MISMATCH")
    evidence = read_rows(db)
    return {"correction_events_verified": verify_rows(evidence), "correction_negative_controls": negative_controls(evidence),
            "lab_receipts_verified": sum(row[0] == "LAB" and row[1] in RECEIPTS for row in rows),
            "critical_pending": sum(row[3] == "CRITICAL_PENDING" for row in rows),
            "counts": dict(Counter(row[0] for row in rows)), "tables": tables, "owners": owners,
            "fk": [tuple(row) for row in foreign_keys]}


def main():
    mode, = sys.argv[1:]
    target = (os.environ.get("PGHOST"), os.environ.get("PGDATABASE"))
    if (os.environ.get("CORIOPS_BACKUP_REHEARSAL") != "1"
            or target not in {("source", "coriops_backup_demo"), ("restore", "coriops_restore_test")}):
        raise SystemExit("SYNTHETIC_DB_REQUIRED")
    engine = create_engine("postgresql+psycopg://", hide_parameters=True)
    if mode == "snapshot":
        with engine.connect() as db:
            print(json.dumps(snapshot(db)))
    elif mode == "app" and os.environ.get("PGUSER") == "nexus_app":
        check_rows(app_rows(engine))
        # DB 백업에는 실제 게시 파일이 없다. 과거 성공 이력만으로 사본을 다시 만들지 않는다.
        with TemporaryDirectory() as folder:
            service = ManualDashboardService(clock=FixedClock(), store=PostgresStore(engine), export_dir=folder)
            record, = [item for item in service._store.exports() if item.publication == "PUBLISHED"]
            evidence = service.output_lookup(record.id)
            if not evidence or evidence["matches"] or len(evidence["rows"]) != 2:
                raise ValueError("RESTORED_OUTPUT_EVIDENCE_MISMATCH")
            with engine.connect() as db:
                try:
                    proof(db, record, service._export_folder())
                except UserError as error:
                    if error.status_code != 409:
                        raise
                else:
                    raise ValueError("MISSING_OUTPUT_NOT_HELD")
        print("APP_CHECK_OK")
    else:
        raise SystemExit("SYNTHETIC_RESTORE_APP_REQUIRED")


if __name__ == "__main__":
    main()
