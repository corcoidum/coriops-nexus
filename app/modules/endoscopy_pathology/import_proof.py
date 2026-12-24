"""새 묶음만 원행 위치와 성공 감사에 명시적으로 연결한다."""

from collections import Counter
import re

from sqlalchemy import select

from app.kernel.database import transaction
from app.kernel.form_requests import FormJournal, digest
from app.kernel.security_db import access_logs, form_events
from app.kernel.web import UserError


def record(service, batch, actor, inserted, drafts):
    rows = [dict(key=str(entry.id), kind=entry.kind, sheet=draft.sheet, row=draft.row, version=entry.version)
            for entry, draft in zip(inserted, drafts, strict=True)]
    FormJournal(service.engine, service.clock).append(batch.id, actor, "IMPORT_ROWS", "DONE",
                                                     digest(rows), rows, batch.id)


def lookup(service, reference):
    if not re.fullmatch("[a-f0-9]{12}", reference):
        raise UserError("대조 번호 12자리를 확인하세요.", 422)
    with transaction(service.engine) as db:
        db.exec_driver_sql("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
        candidates = [b for b in service._store.imports() if b.id.hex.startswith(reference)]
        if len(candidates) != 1:
            return None
        batch, = candidates
        c = form_events.c
        event = db.execute(select(form_events).where(
            c.request_id == batch.id, c.operation == "IMPORT_ROWS", c.phase == "DONE",
            c.result_id == batch.id)).one_or_none()
        if not event or event.fingerprint != digest(event.targets):
            return None
        entries = {str(e.id): e for e in service._store.import_entries() if e.import_batch_id == batch.id}
        if (not entries or len(entries) != batch.accepted or len(event.targets) != batch.accepted
                or {r["key"] for r in event.targets} != set(entries)
                or len({(r["sheet"], r["row"]) for r in event.targets}) != batch.accepted
                or Counter(r["sheet"] for r in event.targets) != Counter(batch.sheet_counts)):
            return None
        rows = []
        for row in event.targets:
            entry = entries[row["key"]]
            if entry.source != "IMPORT" or entry.kind != row["kind"] or entry.site is None:
                return None
            rows.append(dict(row, current=entry.version, pending=entry.correction_pending,
                             path=service._config.ledger_path(entry.kind),
                             label=service._config.kind_ledger(entry.kind)["label"]))
        subjects = sorted({str(e.patient_id) for e in entries.values()})
        a = access_logs.c
        # 묶음 UUID가 같은 모순 기록은 대상 종류가 다르더라도 숨기지 않는다.
        logs = db.execute(select(access_logs).where(a.outcome == f"IMPORTED:{batch.id}")).all()
        if (sorted(r.subject_ref or "" for r in logs) != subjects or any(
                r.actor_id != event.actor_id or r.action != "IMPORT" or r.target_type != "excel_commit"
                or r.detail_count != batch.accepted for r in logs)):
            return None
        return dict(rows=rows, subjects=subjects, count=batch.accepted, at=batch.committed_at,
                    actor_id=event.actor_id, batch_id=batch.id)
