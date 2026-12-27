"""격리 복원본의 일회용 복제 DB에서만 보충 거부·롤백·재시도를 확인한다."""

import json
import os
import sys
from unittest.mock import patch

from sqlalchemy import create_engine
from sqlalchemy.exc import IntegrityError
from sqlalchemy.pool import NullPool

from app.kernel.access_log import AccessLogger
from app.kernel.database import transaction
from scripts.audit_checkpoint import compare
from scripts.backup_check import ledger_rows, table_signatures
from scripts.backup_corrections import read_rows, verify_rows
from scripts.backup_lab_check import RECEIPTS, check_lab_app, check_lab_sql, expected, expected_alerts
from scripts.backup_seed import FixedClock, lab_client
from scripts.backup_recovery import rehearse


def signatures(reader):
    # 매번 새 읽기 연결에서 커밋된 모든 업무·규칙·감사 행을 확인한다.
    with reader.connect() as db:
        db.exec_driver_sql("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
        db.exec_driver_sql("SET LOCAL TIME ZONE 'UTC'")
        if db.exec_driver_sql("SELECT session_user").scalar_one() != "nexus_backup":
            raise RuntimeError("READER_REQUIRED")
        return table_signatures(db)


def rejected(app, reader, context, reason, **evidence):
    before = signatures(reader)
    for _ in range(2):
        try:
            rehearse(app, context["anchor"], context["tables"], **evidence)
        except ValueError as error:
            if str(error) != reason:
                raise
        else:
            raise RuntimeError("REJECTION_MISSING")
        if signatures(reader) != before:
            raise RuntimeError("REJECTED_RECOVERY_CHANGED_DATA")


def trials(app, reader, context):
    rejected(app, reader, context, "UNCONFIRMED_SUPPLEMENT", excel=None)
    rejected(app, reader, context, "UNCONFIRMED_SUPPLEMENT", intake=None)
    original = AccessLogger.record

    def wrong_count(logger, **values):
        # 실제 INSERT와 체인 계산은 그대로 두고 합성 감사 건수만 잘못 전달한다.
        values["detail_count"] = 2
        original(logger, **values)

    with patch.object(AccessLogger, "record", wrong_count):
        rejected(app, reader, context, "SUPPLEMENT_AUDIT_MISMATCH")
    rehearse(app, context["anchor"], context["tables"])
    after = signatures(reader)
    if {table for table, value in after.items() if value != context["tables"][table]} != {
            "lab_cases", "patients", "access_logs"}:
        raise RuntimeError("UNEXPECTED_SUPPLEMENT_CHANGES")
    rejected(app, reader, context, "DUPLICATE_SUPPLEMENT")


def reconcile_reviews(app, reader, clock, *, resumed=False, closed=False):
    # 재검토 중단·교대 확정·완전 보고 후에 각각 원접수 SQL과 이력 SQL, 앱을 별도 대조한다.
    with reader.connect() as db:
        check_lab_sql(db, closed, resumed=resumed)
        verify_rows(read_rows(db))
        stages = sorted((r[1], r[3]) for r in ledger_rows(db) if r[1] in RECEIPTS)
        wanted = sorted((chart, expected(chart, closed, resumed=resumed)[0]["stage"]) for chart in RECEIPTS)
        if stages != wanted or sum(s == "CRITICAL_PENDING" for _, s in stages) != expected_alerts(closed, resumed)["critical"]:
            raise RuntimeError("LAB_STAGE_MISMATCH")
    check_lab_app(app, clock, closed, resumed=resumed)


def lab_trials(app, reader, context):
    clock = FixedClock()
    clock.minute = 6
    if compare(AccessLogger(reader), context["anchor"]) != "MATCH":
        raise RuntimeError("LAB_BASELINE_MISMATCH")
    reconcile_reviews(app, reader, clock)

    # 사본 안에서도 각 오류를 savepoint로 되돌린다. 양쪽 대조가 독립적으로 실패해야 한다.
    for ref, change in (("TEST-LAB-01", "items=jsonb_set(items, '{0,critical}', 'false')"),
                        ("TEST-LAB-02", "critical_reported_by='lab-review'"),
                        ("TEST-LAB-03", "review_history='[]'"),
                        ("TEST-LAB-04", "review_history=review_history - 2"),
                        ("TEST-LAB-05", "result_entered_by='lab-report'"),
                        ("TEST-LAB-08", "review_history=jsonb_set(review_history, '{1,items}', '[]')"),
                        ("TEST-LAB-09", "review_history=review_history - 1")):
        with transaction(app) as db:
            rollback = db.begin_nested()
            try:
                if db.exec_driver_sql(f"UPDATE lab_cases SET {change} WHERE report_ref=%s", (ref,)).rowcount != 1:
                    raise RuntimeError("FIXTURE_NOT_APPLIED")
                for check, args in ((check_lab_sql, (db,)), (check_lab_app, (app, clock))):
                    try:
                        check(*args)
                    except ValueError as error:
                        if str(error) != "LAB_REVIEW_MISMATCH":
                            raise
                    else:
                        raise RuntimeError("LAB_CORRUPTION_MISSED")
            finally:
                rollback.rollback()
    # 보류 회차의 기존 확인을 지우는 변조는 이제 대조 전에 DB가 거부한다.
    try:
        with transaction(app) as db:
            db.exec_driver_sql("UPDATE lab_cases SET checked_at=NULL WHERE report_ref='TEST-LAB-05'")
    except IntegrityError as error:
        if error.orig.diag.message_primary != "LAB_CASE_HELD":
            raise
    else:
        raise RuntimeError("HELD_CHECK_ERASED")
    if signatures(reader) != context["tables"]:
        raise RuntimeError("LAB_CONTROL_CHANGED_DATA")

    with lab_client(app, clock, "lab-resume") as post:
        before = signatures(reader)
        for suffix, version in (("3105", 6), ("3106", 8)):
            path = "/lab/cases/00000000-0000-0000-0000-00000000" + suffix
            post(path + "/check", 409, version=version)
            if signatures(reader) != before:
                raise RuntimeError("HELD_CHECK_CHANGED_DATA")
        for suffix, version in (("3101", 3), ("3103", 6)):
            path = "/lab/cases/00000000-0000-0000-0000-00000000" + suffix
            post(path + "/check", 400, version=version)
            if signatures(reader) != before:
                raise RuntimeError("PREMATURE_CHECK_CHANGED_DATA")
            post(path + "/report-critical", 422, version=version, reported_items=["AST"])
            if signatures(reader) != before:
                raise RuntimeError("PARTIAL_REPORT_CHANGED_DATA")
        pending = "/lab/cases/00000000-0000-0000-0000-000000003104"
        post(pending + "/check", 409, version=4)
        post(pending + "/check", 400, version=5)
        post(pending + "/report-critical", 400, version=5, reported_items=["AST"])
        post(pending + "/mark-critical", 409, version=5, critical_items=["AST"])
        if signatures(reader) != before:
            raise RuntimeError("INTERRUPTED_REVIEW_CHANGED_DATA")
        interrupted = [
            ("/lab/cases/00000000-0000-0000-0000-000000003107", 6, ["AST", "Hb"]),
            ("/lab/cases/00000000-0000-0000-0000-000000003108", 8, ["AST", "Hb", "GGT"]),
            ("/lab/cases/00000000-0000-0000-0000-000000003109", 7, ["AST", "Hb", "GGT"]),
        ]
        for path, version, items in interrupted:
            post(path + "/check", 409, version=version)
            post(path + "/report-critical", 400, version=version, reported_items=["Hb"])
        if signatures(reader) != before:
            raise RuntimeError("INTERRUPTED_HOLD_CHANGED_DATA")
        for path, version, items in interrupted:
            post(path + "/mark-critical", version=version, critical_items=items)
        reconcile_reviews(app, reader, clock, resumed=True)
        confirmed = signatures(reader)
        for path, version, items in interrupted:
            post(path + "/check", 409, version=version + 1)
            post(path + "/report-critical", 422, version=version + 1, reported_items=items[:-1])
        if signatures(reader) != confirmed:
            raise RuntimeError("PARTIAL_HELD_REPORT_CHANGED_DATA")
        for path, version, items in interrupted:
            post(path + "/report-critical", version=version + 1, reported_items=items)
            full = signatures(reader)
            post(path + "/check", 409, version=version + 2)
            if signatures(reader) != full:
                raise RuntimeError("REPORTED_REVIEW_CHANGED_DATA")
        post(pending + "/mark-critical", version=5, critical_items=["AST", "Hb"])
        held = "/lab/cases/00000000-0000-0000-0000-000000003106"
        post(held + "/report-critical", version=8, reported_items=["AST", "Hb"])
        reported = signatures(reader)
        post(held + "/check", 409, version=9)
        if signatures(reader) != reported:
            raise RuntimeError("REPORTED_HOLD_CHANGED_DATA")
        for suffix, version in (("3101", 3), ("3102", 4), ("3103", 6), ("3104", 6)):
            path = "/lab/cases/00000000-0000-0000-0000-00000000" + suffix
            if suffix != "3102":
                post(path + "/report-critical", version=version, reported_items=["AST", "Hb"])
                version += 1
            post(path + "/check", version=version)
    reconcile_reviews(app, reader, clock, closed=True)
    after = signatures(reader)
    if ({name for name in before if before[name] != after[name]} != {"lab_cases", "access_logs"}
            or after["access_logs"][0] != before["access_logs"][0] + 9 + 2 * len(interrupted)
            or compare(AccessLogger(reader), context["anchor"]) != "APPENDED"):
        raise RuntimeError("LAB_RECOVERY_CHAIN_MISMATCH")


def main():
    if (os.environ.get("CORIOPS_BACKUP_REHEARSAL"), os.environ.get("PGHOST"),
            os.environ.get("PGDATABASE")) != ("1", "restore", "coriops_restore_test"):
        raise SystemExit("SYNTHETIC_RESTORE_DB_REQUIRED")
    if os.environ.get("PGUSER") != "nexus_app":
        raise SystemExit("SYNTHETIC_RESTORE_APP_REQUIRED")
    context = json.load(sys.stdin)
    fixtures = {
        "date": ("UPDATE lab_cases SET received_date='2026-11-04' WHERE report_ref='TEST-BACKUP-0001'",
                 "UNRESOLVED_COMMIT"),
        "duplicate": ("UPDATE lab_cases SET report_ref='TEST-RECOVERY-02' WHERE report_ref=''",
                      "DUPLICATE_SUPPLEMENT"),
        "reference": ("UPDATE lab_cases SET report_ref='TEST-UNEXPECTED' WHERE report_ref=''", "INTAKE_MISMATCH"),
        "bottles": ("UPDATE specimens SET specimen_count=3 WHERE specimen_count=2", "HANDOFF_TOTAL_MISMATCH"),
    }
    for name in (*fixtures, "retry", "lab"):
        database = f"trial_{name}_restore_test"
        app = create_engine("postgresql+psycopg://", connect_args={"dbname": database}, poolclass=NullPool)
        reader = create_engine("postgresql+psycopg://", poolclass=NullPool, connect_args={
            "dbname": database, "user": "nexus_backup", "password": os.environ["CORIOPS_BACKUP_PASSWORD"]})
        if signatures(reader) != context["tables"]:
            raise RuntimeError("CLONE_MISMATCH")
        with app.connect() as db:
            if db.exec_driver_sql("SELECT current_database(), session_user").one() != (database, "nexus_app"):
                raise RuntimeError("CLONE_REQUIRED")
        if name == "lab":
            lab_trials(app, reader, context)
            continue
        if name == "retry":
            trials(app, reader, context)
            continue
        statement, reason = fixtures[name]
        with app.begin() as db:
            if db.exec_driver_sql("SELECT current_database()").scalar_one() != database:
                raise RuntimeError("CLONE_REQUIRED")
            if db.exec_driver_sql(statement).rowcount != 1:
                raise RuntimeError("FIXTURE_NOT_APPLIED")
        rejected(app, reader, context, reason)
    print("RECOVERY_TRIALS_OK")


if __name__ == "__main__":
    main()
