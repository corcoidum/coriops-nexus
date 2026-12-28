"""격리 복원본의 일회용 복제 DB에서만 보충 거부·롤백·재시도를 확인한다."""

import json
import os
import sys
from unittest.mock import patch

from sqlalchemy import create_engine
from sqlalchemy.pool import NullPool

from app.kernel.access_log import AccessLogger
from scripts.backup_check import table_signatures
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
    for name in (*fixtures, "retry"):
        database = f"trial_{name}_restore_test"
        app = create_engine("postgresql+psycopg://", connect_args={"dbname": database}, poolclass=NullPool)
        reader = create_engine("postgresql+psycopg://", poolclass=NullPool, connect_args={
            "dbname": database, "user": "nexus_backup", "password": os.environ["CORIOPS_BACKUP_PASSWORD"]})
        if signatures(reader) != context["tables"]:
            raise RuntimeError("CLONE_MISMATCH")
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
