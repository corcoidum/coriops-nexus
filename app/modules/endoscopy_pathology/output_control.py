"""발급 당시의 회차와 출력 이력을 다시 확인한다. 인쇄·수령 상태는 기록하지 않는다."""

from hashlib import file_digest, sha256
import os
import re
import stat
from uuid import uuid4

from sqlalchemy import select
from sqlalchemy.exc import DBAPIError

from app.kernel.auth import AuthPolicy
from app.kernel.database import connection
from app.kernel.form_requests import FormJournal, digest
from app.kernel.security_db import access_logs, form_events, staff, staff_roles
from app.kernel.web import UserError
from app.modules.corrections.closing import exam_flags


REASONS = {"CHECK": "원장부 재대조", "HANDOVER": "교대 대조", "UPDATED": "변경본 대조"}


def stop():
    return UserError("출력 보류 · 발급 당시 회차·버전, 이전 요청과 감사, 폴더의 실제 파일을 대조하세요. "
                     "무응답 시 재전송하지 마세요.", 409)


def versions(entries):
    return sorted([str(e.id), e.version, exam_flags(e)] for e in entries)


def family(scope):
    return re.sub(r"_[0-9]{8}-[0-9]{8}$", "", scope)


def relevant(scope, history):
    for row in history:
        if family(row.scope) != family(scope):
            continue
        if scope != family(scope) and row.scope != family(scope):
            left, right = scope.rsplit("_", 1)[1].split("-")
            start, end = row.scope.rsplit("_", 1)[1].split("-")
            if right < start or end < left:
                continue
        yield row


def binding(scope, entries, history, filters):
    return dict(scope=scope, versions=versions(entries), filters=digest(filters),
                previous=sorted(str(row.id) for row in relevant(scope, history)))


def issue(service, actor, scope, entries, history, filters=None):
    if not service.persistent:
        return uuid4(), None, False
    data = binding(scope, entries, history, filters)
    previous = list(relevant(scope, history))
    blocked = any(flags for _, _, flags in data["versions"]) or any(
        row.publication != "PUBLISHED" for row in previous)
    key = FormJournal(service.engine, service.clock).issue(actor, "OUTPUT", data)
    return key, previous[-1] if previous and not blocked else None, blocked


def file_matches(path, expected):
    # 대조 중 교체되거나 다른 파일로 연결된 링크는 원본으로 인정하지 않는다.
    try:
        if not stat.S_ISREG(path.lstat().st_mode):
            return False
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as source:
            info = os.fstat(fd)
            return (stat.S_ISREG(info.st_mode) and info.st_nlink == 1
                    and file_digest(source, "sha256").hexdigest() == expected
                    and os.path.samestat(info, path.lstat()))
    except OSError:
        return False


def check_actor(db, actor, audit):
    roles = set(db.scalars(select(staff_roles.c.role).join(staff).where(
        staff.c.id == actor, staff.c.active, ~staff.c.must_change_password)))
    policy = AuthPolicy.load()
    if (not all(roles & policy.permissions[p] for p in ("excel.export", "ledger.view"))
            or (audit.authorized and not audit.authorized())):
        raise UserError("출력 권한을 확인할 수 없습니다. 재전송하지 마세요.", 403)


def verify_locations(data):
    # 구버전의 정렬된 집합으로 실제 시트 순서를 추정하지 않는다.
    try:
        locations = data["locations"]
        positions = {(p["sheet"], p["row"], p["slot"]) for p in locations}
        linked = sorted([key, version, []] for p in locations for key, version, kind in p["sources"])
        if (not locations or len(positions) != len(locations) or len(locations) != data["count"]
                or linked != data["printed"] or len({row[0] for row in linked}) != len(linked)
                or any(not p["sources"] or not p["sheet"] or p["row"] < 2
                       or p["slot"] not in ("", "왼쪽", "오른쪽") for p in locations)):
            raise stop()
    except (KeyError, ValueError, TypeError):
        raise stop() from None


def proof(db, record, folder, *, prepared=False, inspecting=False):
    c = form_events.c
    events = db.execute(select(form_events).where(c.request_id == record.id, c.operation == "OUTPUT",
                                                   c.actor_id == record.actor_id)).all()
    phases = {row.phase: row for row in events}
    if set(phases) != {"ISSUED", "DONE"}:
        raise stop()
    done = phases["DONE"]
    data = done.targets
    verify_locations(data)
    if (done.result_id != record.id or data["binding"] != phases["ISSUED"].targets
            or data["binding"]["scope"] != record.scope or data["name"] != record.file_name
            or data["count"] != record.row_count or done.fingerprint != digest(data)):
        raise stop()
    a = access_logs.c
    rows = db.execute(select(access_logs).where(a.action == "EXPORT",
                                                 a.outcome == f"PREPARED:{record.id}")).all()
    if (not rows or sorted(row.subject_ref or "" for row in rows) != data["subjects"]
            or any(row.actor_id != record.actor_id or row.target_type != data["target"]
                   or row.detail_count != record.row_count for row in rows)):
        raise stop()
    if prepared:
        if db.scalar(select(a.id).where(a.action == "EXPORT_FILE", a.target_type == str(record.id))):
            raise stop()
    elif not inspecting and (record.publication != "PUBLISHED" or not file_matches(folder / record.file_name, data["file"])):
        raise stop()
    return data


def inspect_request(service, request_id):
    """교대자도 출력 권한 안에서 원회차와 실제 파일을 조회한다. 상태 변경은 없다."""
    with connection(service.engine) as db:
        records = service._store.exports(request_id)
        if not records:
            return None
        record, = records
        try:
            folder = service._export_folder()
            data = proof(db, record, folder, inspecting=True)
            matches = file_matches(folder / record.file_name, data["file"])
            entries = {str(e.id): e for e in service._store.import_entries()}
            rows = []
            subjects = set()
            for position in data["locations"]:
                for key, version, kind in position["sources"]:
                    entry = entries.get(key)
                    if entry is None or entry.kind != kind or entry.version < version:
                        return None
                    subjects.add(str(entry.patient_id))
                    rows.append(dict(sheet=position["sheet"], row=position["row"], slot=position["slot"],
                                     kind=service._config.kind_ledger(kind)["label"], key=key, version=version,
                                     current=entry.version, flags=exam_flags(entry),
                                     path=service._config.ledger_path(kind)))
            if sorted(subjects) != data["subjects"]:
                return None
            return dict(record=record, matches=matches, prior=data["prior"], reason=REASONS.get(data["reason"]),
                        rows=rows, subjects=data["subjects"])
        except (UserError, OSError, ValueError, KeyError, TypeError):
            return None


def _bounded_statement(db, statement, wait_ms):
    # 여러 표를 포함해 한 문장만 제한한다. 기존의 더 짧은 제한은 유지하고 성공 즉시 원복한다.
    if type(wait_ms) is not int or wait_ms <= 0:
        raise stop()
    previous = int(db.exec_driver_sql(
        "SELECT setting FROM pg_settings WHERE name='statement_timeout'").scalar_one())
    limit = min(previous or wait_ms, wait_ms)
    db.exec_driver_sql("SELECT set_config('statement_timeout', %s, true)", (f"{limit}ms",))
    db.exec_driver_sql(statement)
    db.exec_driver_sql("SELECT set_config('statement_timeout', %s, true)", (f"{previous}ms",))


def lock_sources(db, *, publication_wait_ms=None):
    # 준비 시 원장부 SHARE는 즉시 거부한다. 게시 직전은 준비가 이미 확정돼 짧은 경합만 기다린다.
    try:
        statement = "LOCK TABLE exams, specimens, exam_results, doctor_reviews, followups IN SHARE MODE"
        if publication_wait_ms is None:
            db.exec_driver_sql(statement + " NOWAIT")
        else:
            _bounded_statement(db, statement, publication_wait_ms)
    except DBAPIError as error:
        if getattr(error.orig, "sqlstate", None) in ("55P03", "57014"):
            if publication_wait_ms is not None:
                raise UserError("게시 잠금 대기 시간 초과 · 게시 중지. 재전송하지 말고 준비·실패 기록과 폴더를 대조하세요.", 409) from None
            raise stop() from None
        raise


def prepare(service, record, audit, folder, content, target, subjects, entries, printed, filters, select_entries, locations):
    with connection(service.engine) as db:
        try:
            _bounded_statement(db, "SELECT pg_advisory_xact_lock(7340014)", service._config.export["preparation_wait_ms"])
        except DBAPIError as error:
            if getattr(error.orig, "sqlstate", None) in ("55P03", "57014") and not error.connection_invalidated:
                raise UserError("출력 준비 잠금 대기가 중단되어 이번 요청을 취소했습니다.", 409) from None
            raise
        lock_sources(db)
        check_actor(db, record.actor_id, audit)
        history = service._store.exports()
        state = binding(record.scope, entries, history, filters)
        if (any(flags for _, _, flags in state["versions"])
                or state["versions"] != versions(select_entries()) or any(row.id == record.id for row in history)):
            raise stop()
        forms = FormJournal(service.engine, service.clock)
        if audit.request_id is None:
            # DB 관리용 서비스 호출도 최초 출력만 가능하다.
            forms.append(record.id, record.actor_id, "OUTPUT", "ISSUED", targets=state)
        c = form_events.c
        issued = db.scalar(select(c.targets).where(c.operation == "OUTPUT", c.phase == "ISSUED",
                                                   c.request_id == record.id, c.actor_id == record.actor_id))
        if issued != state:
            raise stop()
        check_history(db, history, record, folder, audit)
        data = dict(binding=state, name=record.file_name, target=target, count=record.row_count,
                    locations=locations, printed=versions(printed), subjects=sorted(set(subjects)), file=sha256(content).hexdigest(),
                    reason=audit.reason, prior=str(audit.reviewed_id) if audit.reviewed_id else None)
        forms.append(record.id, record.actor_id, "OUTPUT", "DONE", digest(data), data, record.id)
        return data


def check_history(db, history, record, folder, audit):
    prior = list(relevant(record.scope, history))
    if prior:
        if audit.reviewed_id != prior[-1].id or audit.reason not in REASONS:
            raise stop()
        for row in prior:
            proof(db, row, folder)
    elif audit.reviewed_id or audit.reason:
        raise stop()
    # 복원점 이후 생성된 앱 파일은 DB에 없을 수 있다. 폴더를 청소하거나 덮어쓰지 않는다.
    known = {row.file_name for row in history}
    prefix = family(record.scope) + "_"
    if any(p.name.startswith(prefix) and p.name.endswith(".xlsx") and p.name not in known for p in folder.iterdir()):
        raise stop()
