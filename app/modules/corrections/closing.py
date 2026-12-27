"""기간 마감의 대조 근거만 남긴다. 승인·해제나 업무 변경은 하지 않는다."""

from uuid import uuid4

from sqlalchemy import select

from app.kernel.database import transaction
from app.kernel.security_db import access_logs, form_events
from app.kernel.web import UserError
from .service import KINDS, PATHS, REASONS, exam_target, lab_target


def exam_flags(entry):
    flags = list(exam_target(entry).basis["flags"])
    if entry.needs_review:
        flags.append("RESULT")
    if entry.correction_pending:
        flags.append("CORRECTION")
    return flags


def lab_flags(case):
    flags = list(lab_target(case).basis["flags"])
    if case.correction_pending:
        flags.append("CORRECTION")
    if case.review_in_progress:
        flags.append("REVIEW")
    if case.stage == "CRITICAL_PENDING":
        flags.append("CRITICAL")
    return flags


LABELS = dict(REASONS, INCOMPLETE="검체 근거 누락", RESULT="결과 표기 대조", CORRECTION="정정·취소 미결",
              REVIEW="재검토 미결", CRITICAL="위급 미보고")


def snapshot(service, actor, start, end, audit, prior=None):
    # 서로 다른 장부·이력도 한 시점으로 읽는다. 조회 중 바뀐 내용은 다음 조회에서 비교한다.
    with transaction(service.engine) as db:
        db.exec_driver_sql("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
        before = None
        if prior:
            before = db.execute(select(form_events).where(
                form_events.c.request_id == prior, form_events.c.operation == "CLOSE_CHECK",
                form_events.c.phase == "SNAPSHOT")).one_or_none()
            if not before:
                raise UserError("이전 기간 대조 근거를 확인할 수 없습니다.", 409)
            start, end = before.targets["period"]
        if not start or not end or start > end:
            raise UserError("마감 대조 기간을 확인하세요.", 422)
        rows, subjects = [], []

        def add(target, flags):
            if start <= target.day.isoformat() <= end:
                rows.append(dict(kind=target.kind, day=target.day.isoformat(), key=str(target.id),
                                 version=target.version, flags=flags))
                subjects.append(target.chart)

        for entry in service.ledger.import_entries():
            add(exam_target(entry), exam_flags(entry))
        for case in service.lab.cases():
            add(lab_target(case), lab_flags(case))
        rows.sort(key=lambda row: (row["day"], row["kind"], row["key"]))
    # 대기 중 다른 직원이 커밋한 감사 순번을 보려면 이전 읽기 시점을 벗어나야 한다.
    # 원장부를 다시 읽지 않고 위에서 확정한 목록과 그 정보주체 감사만 함께 기록한다.
    with transaction(service.engine) as db:
        db.exec_driver_sql("SET TRANSACTION ISOLATION LEVEL READ COMMITTED")
        key = uuid4()
        item = service.forms.append(key, actor.staff_id, "CLOSE_CHECK", "SNAPSHOT",
                                    targets=dict(period=[start, end], rows=rows))
        audit(subjects, str(key))
        # 트리거 등으로 일부 INSERT가 생략돼도 근거와 감사 중 한쪽만 확정하지 않는다.
        c = form_events.c
        saved = db.scalars(select(c.targets).where(c.request_id == key, c.operation == "CLOSE_CHECK",
                                                   c.phase == "SNAPSHOT", c.actor_id == actor.staff_id)).all()
        if saved != [item["targets"]]:
            raise RuntimeError("CLOSING_EVIDENCE_MISMATCH")
        log = access_logs.c
        recorded = db.scalars(select(log.subject_ref).where(
            log.action == "LIST", log.target_type == "closing", log.outcome == str(key), log.actor_id == actor.staff_id
        )).all()
        expected = set(subjects) or {None}
        if len(recorded) != len(expected) or set(recorded) != expected:
            raise RuntimeError("CLOSING_AUDIT_MISMATCH")
    return dict(start=start, end=end, rows=rows, before=before, key=key, checked=item["created_at"],
                held=sum(bool(row["flags"]) for row in rows), labels=LABELS, kinds=KINDS, paths=PATHS)
