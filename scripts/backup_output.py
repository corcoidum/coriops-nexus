"""기준 복원본을 바꾸지 않고 전용 합성 사본에서 발급·준비·게시·실파일 귀속을 대조한다."""

from base64 import b64decode
from hashlib import sha256
import json
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from uuid import UUID

from openpyxl import load_workbook
from sqlalchemy import create_engine

from app.kernel.access_log import AccessLogger
from app.kernel.web import UserError
from app.modules.endoscopy_pathology.ledger_db import PostgresStore
from app.modules.endoscopy_pathology.manual_dashboard import ExportAudit, ManualDashboardService
from scripts.backup_seed import FixedClock


def verify(db, folder, key, actor, charts, prior=None):
    # 출력 순서를 원접수 고정값과 먼저 맞추고 원회차·정보주체는 별도 읽기 연결로 구한다.
    record = db.exec_driver_sql("""
        SELECT x.file_name, x.actor_id, x.row_count, d.targets, i.targets AS issued
        FROM ledger_exports x JOIN form_events d ON d.request_id=x.id AND d.phase='DONE'
        JOIN form_events i ON i.request_id=x.id AND i.phase='ISSUED'
        WHERE x.id=%s AND d.result_id=x.id AND i.actor_id=x.actor_id AND d.actor_id=x.actor_id
          AND i.operation='OUTPUT' AND d.operation='OUTPUT'
    """, (key,)).one()
    data = record.targets
    file = folder / record.file_name
    digest = sha256(file.read_bytes()).hexdigest()
    if (record.actor_id != actor or record.row_count != len(charts) or data["file"] != digest
            or record.issued != data["binding"] or data["prior"] != (str(prior) if prior else None)
            or data["reason"] != ("CHECK" if prior else "") or len(data["locations"]) != len(charts)):
        raise RuntimeError("OUTPUT_BINDING_MISMATCH")
    sheet = load_workbook(file).active
    refs = []
    for index, (chart, item) in enumerate(zip(charts, data["locations"], strict=True), 2):
        entry = db.exec_driver_sql("""
            SELECT e.id::text, e.version, e.kind, p.id::text AS subject
            FROM exams e JOIN patients p ON p.id=e.patient_id WHERE p.chart_no=%s
        """, (chart,)).one()
        refs.append(entry.subject)
        if (item != dict(sheet=sheet.title, row=index, slot="", sources=[list(entry[:3])])
                or sheet.cell(index, 2 if entry.kind == "CLO" else 3).value != chart):
            raise RuntimeError("OUTPUT_POSITION_MISMATCH")
    rows = db.exec_driver_sql("""
        SELECT actor_id, subject_ref, detail_count, action, outcome, target_type FROM access_logs
        WHERE outcome='PREPARED:'||%s OR target_type=%s ORDER BY sequence_no
    """, (str(key), str(key))).all()
    if (sorted(row.subject_ref for row in rows[:-1]) != sorted(refs)
            or any(r.actor_id != actor or r.detail_count != len(charts) for r in rows)
            or any(r.action != "EXPORT" or r.target_type != "excel_export" for r in rows[:-1])
            or rows[-1][1:] != (None, len(charts), "EXPORT_FILE", "PUBLISHED", str(key))):
        raise RuntimeError("OUTPUT_PUBLICATION_MISMATCH")


def run(app, reader, folder, payload):
    clock = FixedClock()
    service = ManualDashboardService(clock=clock, store=PostgresStore(app), export_dir=folder)
    logger = AccessLogger(app, clock)
    original = UUID(payload["original"])
    first, copy = (UUID(payload["unsubmitted"][k]) for k in ("clo", "tissue"))
    legacy, = [row for row in service._store.exports() if not row.actor_id]
    record, = service._store.exports(original)
    actor = record.actor_id
    if service.output_lookup(legacy.id) is not None or service.output_lookup(record.id)["matches"]:
        raise RuntimeError("PAST_FILE_UNPROVEN")
    with reader.connect() as db:
        db.exec_driver_sql("SET TRANSACTION READ ONLY")
        for key in (first, copy):
            if (db.exec_driver_sql("SELECT phase FROM form_events WHERE request_id=%s AND actor_id=%s",
                                   (key, actor)).scalars().all() != ["ISSUED"] or service.output_lookup(key)):
                raise RuntimeError("ISSUED_NOT_PREPARED")

    def submit(ledger, key, prior=None, *, held=False):
        source = ExportAudit(logger, "backup-check", "local", key, prior, "CHECK" if prior else "")
        try:
            service.export(ledger, actor_id=actor, source=source)
        except UserError as error:
            if not held or error.status_code != 409:
                raise
        else:
            if held:
                raise RuntimeError("UNPROVEN_OUTPUT_ACCEPTED")

    # 각 경우 별도 폴더를 써서 기존 파일을 지우거나 교체하지 않는다.
    submit("tissue", copy, original, held=True)
    with TemporaryDirectory() as other:
        path = Path(other) / record.file_name
        path.write_bytes(b"SYNTHETIC_DIFFERENT")
        service = ManualDashboardService(clock=clock, store=PostgresStore(app), export_dir=other)
        if service.output_lookup(original)["matches"]:
            raise RuntimeError("DIFFERENT_FILE_ACCEPTED")
        submit("tissue", copy, original, held=True)
        orphan = Path(other) / (service.export_scopes()["clo"] + "_20261105_120000.xlsx")
        orphan.write_bytes(b"SYNTHETIC_ORPHAN")
        submit("clo", first, held=True)
        if (path.read_bytes() != b"SYNTHETIC_DIFFERENT" or orphan.read_bytes() != b"SYNTHETIC_ORPHAN"
                or len(list(Path(other).iterdir())) != 2):
            raise RuntimeError("EXISTING_FILE_CHANGED")
    service = ManualDashboardService(clock=clock, store=PostgresStore(app), export_dir=folder)
    if len(service._store.exports()) != 2 or any(folder.iterdir()):
        raise RuntimeError("UNEXPECTED_RESTORE_PUBLICATION")
    (folder / record.file_name).write_bytes(b64decode(payload["workbook"], validate=True))
    if not service.output_lookup(original)["matches"]:
        raise RuntimeError("ORIGINAL_FILE_MISMATCH")
    clock.minute = 1
    submit("clo", first)
    submit("clo", first, held=True)
    submit("tissue", copy, held=True)
    submit("tissue", copy, original)
    submit("tissue", copy, original, held=True)
    with reader.connect() as db:
        db.exec_driver_sql("SET TRANSACTION READ ONLY")
        verify(db, folder, original, actor, ["T-1001", "T-1002"])
        verify(db, folder, first, actor, ["T-2001", "T-2002"])
        verify(db, folder, copy, actor, ["T-1001", "T-1002"], original)
        if db.exec_driver_sql("SELECT count(*) FROM ledger_exports").scalar_one() != 4 or len(list(folder.iterdir())) != 3:
            raise RuntimeError("UNEXPECTED_OUTPUT_COUNT")


def main():
    target = "trial_output_restore_test"
    if (os.environ.get("CORIOPS_BACKUP_REHEARSAL"), os.environ.get("PGHOST"), os.environ.get("PGDATABASE"),
            os.environ.get("PGUSER")) != ("1", "restore", target, "nexus_app"):
        raise SystemExit("SYNTHETIC_OUTPUT_COPY_REQUIRED")
    app = create_engine("postgresql+psycopg://")
    reader = create_engine("postgresql+psycopg://", connect_args={
        "user": "nexus_backup", "password": os.environ["CORIOPS_BACKUP_PASSWORD"]})
    for engine, role in ((app, "nexus_app"), (reader, "nexus_backup")):
        with engine.connect() as db:
            if db.exec_driver_sql("SELECT current_database(), session_user").one() != (target, role):
                raise SystemExit("SYNTHETIC_OUTPUT_ROLE_REQUIRED")
    with TemporaryDirectory() as directory:
        run(app, reader, Path(directory), json.load(sys.stdin))
    print("OUTPUT_TRIAL_OK")


if __name__ == "__main__":
    main()
