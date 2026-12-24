"""원자료에서 대조 대상을 찾고, 승인 없이 중지 이력만 추가한다."""

from dataclasses import dataclass
from datetime import date
from uuid import UUID

from sqlalchemy import Text, cast, func, select, update
from sqlalchemy.exc import DBAPIError

from app.kernel.auth import Actor
from app.kernel.database import connection, transaction
from app.kernel.form_requests import FormJournal, conflict
from app.kernel.security_db import access_logs, form_events
from app.kernel.web import UserError
from app.modules.endoscopy_pathology.ledger_db import PostgresStore, exams
from app.modules.screening_lab.store import PostgresLabStore, lab_cases

from .log import events


ACTIONS = {"CORRECT": "정정 요청", "CANCEL": "취소 요청", "TAKEOVER": "교대 인수", "RECHECK": "재확인 기록"}
REASONS = {"INTAKE": "접수 오류", "DUPLICATE": "중복 의심", "ORDER": "원의뢰 불일치",
           "INCOMPLETE": "검체 근거 누락", "BOTTLES": "병 수 미상", "HANDOFF": "인계 오류", "LEGACY": "이전 검토 근거 미확인",
           "HOLD": "기존 회차 보류", "REPLY": "결과 회신 대조", "UNKNOWN": "저장 여부 불명"}
EVIDENCE = {"REGISTER": "원접수 대장", "ORDER": "독립 원의뢰", "HANDOFF": "인계표·실물",
            "REPORT": "원결과지", "STOP": "수기 중지대장"}
KINDS = {"lab": "혈액", "BIOPSY": "조직검체", "CLO": "CLO", "STOOL": "분변잠혈"}
PATHS = {"lab": "/lab", "BIOPSY": "/dashboard", "CLO": "/clo", "STOOL": "/fobt"}


@dataclass(frozen=True)
class Target:
    kind: str
    id: UUID
    version: int
    day: date
    chart: str
    basis: dict
    pending: bool

    @property
    def domain(self):
        return "lab" if self.kind == "lab" else "exam"

    @property
    def path(self):
        return f"/corrections/{self.domain}/{self.id}"

    @property
    def original(self):
        return f"{PATHS[self.kind]}?selected_id={self.id}"

    @property
    def reasons(self):
        codes = ["INTAKE", "DUPLICATE", "UNKNOWN", *self.basis["flags"]]
        if self.basis["received"]:
            codes.append("REPLY")
        if self.kind == "BIOPSY" and (self.basis["handoff"] or self.basis["entrusted_on"]):
            codes.append("HANDOFF")
        return list(dict.fromkeys(codes))

    @property
    def sources(self):
        codes = ["REGISTER", "STOP"]
        if self.kind == "lab":
            codes.append("ORDER")
        if self.kind == "BIOPSY":
            codes.append("HANDOFF")
        if self.basis["received"]:
            codes.append("REPORT")
        return codes


def lab_target(case):
    flags = []
    if case.order_state == "MISMATCH":
        flags.append("ORDER")
    if case.missing_review_basis:
        flags.append("LEGACY")
    if case.hold:
        flags.append("HOLD")
    basis = dict(flags=flags, order=case.order_state, received=case.record.received,
                 checked=bool(case.checked_at), hold=case.hold.version if case.hold else None,
                 review_count=len(case.review_history))
    return Target("lab", case.id, case.version, case.record.received_date, case.record.chart_no,
                  basis, case.correction_pending)


def exam_target(entry):
    flags = ["BOTTLES"] if entry.kind == "BIOPSY" and entry.specimen_count is None else []
    if entry.site is None:
        flags.append("INCOMPLETE")
    basis = dict(flags=flags, received=bool(entry.reported_on), bottles=entry.specimen_count,
                 handoff=str(entry.handoff_id) if entry.handoff_id else None)
    if entry.kind == "BIOPSY":
        basis.update(source=entry.source, entrusted_on=entry.entrusted_on and entry.entrusted_on.isoformat())
    return Target(entry.kind, entry.id, entry.version, entry.exam_date, entry.chart_no,
                  basis, entry.correction_pending)


def actions(history, actor):
    if not history:
        return ["CORRECT", "CANCEL"]
    last = history[-1]
    if last.action == "TAKEOVER":
        return ["RECHECK"] if last.actor_id == actor.staff_id else ["TAKEOVER"]
    return ["TAKEOVER"] if last.actor_id != actor.staff_id else []


class CorrectionService:
    def __init__(self, forms: FormJournal):
        self.forms = forms
        self.engine = forms.engine
        self.lab = PostgresLabStore(self.engine)
        self.ledger = PostgresStore(self.engine)

    def _targets(self, domain):
        if domain == "lab":
            return [lab_target(c) for c in self.lab.cases()]
        return [exam_target(e) for e in self.ledger.import_entries()]

    def queue(self):
        # 요청 생성이 실패해도 원자료의 불일치·미상·이전 보류는 별도로 검출한다.
        with transaction(self.engine) as db:
            db.exec_driver_sql("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
            c = events.c
            latest = {(r.lab_id is not None, r.lab_id or r.exam_id): r
                      for r in db.execute(select(c.lab_id, c.exam_id, c.action, c.reason).order_by(c.step))}
            rows = [(t, latest.get((domain == "lab", t.id))) for domain in ("lab", "exam")
                    for t in self._targets(domain) if t.pending or t.basis["flags"]]
        return sorted(rows, key=lambda pair: (pair[0].day, str(pair[0].id)))

    def _load(self, db, domain, key):
        target = next((t for t in self._targets(domain) if t.id == key), None)
        if not target:
            raise UserError("원접수를 찾을 수 없습니다.", 404)
        column = events.c.lab_id if domain == "lab" else events.c.exam_id
        history = db.execute(self._history(target.chart).where(column == key).order_by(events.c.step)).all()
        return target, history

    @staticmethod
    def _history(chart):
        # 이전 버전은 계정·차트·시각이 같아도 연결 여부를 추정하지 않는다.
        a, e = access_logs.c, events.c
        linked = select(a.id).where(a.id == e.id, a.outcome == "OK:" + cast(e.id, Text),
                                    a.actor_id == e.actor_id, a.subject_ref == chart, a.action == "CREATE",
                                    a.target_type == "correction_" + func.lower(e.action)).exists()
        return select(events, linked.label("audit_linked"))

    def read(self, domain, key):
        with transaction(self.engine) as db:
            db.exec_driver_sql("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
            return self._load(db, domain, key)

    def recovery_version(self, actor, domain, key, request_id):
        # 다른 실제 UUID로 경로만 바꾼 제출은 잘못된 회차로 복귀시키지 않는다.
        table = lab_cases if domain == "lab" else exams
        c = form_events.c
        issued = select(c.targets[1]).where(c.request_id == request_id, c.phase == "ISSUED",
                                           c.actor_id == actor.staff_id, c.operation == "STOP_" + domain,
                                           c.targets[0].astext == str(key),
                                           select(table.c.id).where(table.c.id == key).exists())
        with connection(self.engine) as db:
            return db.scalar(issued)

    @staticmethod
    def _binding(target, history):
        return [str(target.id), target.version, len(history), target.basis]

    def issue(self, actor, target, history):
        return self.forms.issue(actor.staff_id, "STOP_" + target.domain, self._binding(target, history))

    def submit(self, actor: Actor, domain: str, key: UUID, fields: dict, on_saved):
        with transaction(self.engine) as db:
            form = self.forms.begin(actor.staff_id, "STOP_" + domain, fields, per_request=True)
            if form.targets[0] != str(key):
                raise conflict()
            if form.result_id:
                return
            table = lab_cases if domain == "lab" else exams
            try:
                db.execute(select(table.c.id).where(table.c.id == key).with_for_update(nowait=True))
            except DBAPIError as error:
                if getattr(error.orig, "sqlstate", None) == "55P03":
                    raise conflict() from None
                raise
            target, history = self._load(db, domain, key)
            if ("INCOMPLETE" in target.basis["flags"] or form.targets != self._binding(target, history)
                    or fields.get("version") != [str(target.version)]):
                raise conflict()
            if (set(fields) != {"request_id", "version", "action", "reason", "evidence", "confirmed"}
                    or fields["confirmed"] != ["1"]):
                raise UserError("원접수와 근거를 확인해 주세요.", 422)
            action, reason, evidence = (fields[k][0] for k in ("action", "reason", "evidence"))
            if action not in actions(history, actor):
                raise conflict()
            reasons = [history[0].reason] if history else target.reasons
            if reason not in reasons or evidence not in target.sources:
                raise UserError("사유와 대조 근거를 확인해 주세요.", 422)
            now = self.forms.clock.now()
            # 업무 원문은 쓰지 않는다. 버전으로 동시 결과·인계·종결을 거부한다.
            changed = db.execute(update(table).where(table.c.id == key, table.c.version == target.version)
                                 .values(version=target.version + 1, updated_at=now))
            if changed.rowcount != 1:
                raise conflict()
            db.execute(events.insert().values(
                id=form.key, lab_id=key if domain == "lab" else None, exam_id=key if domain == "exam" else None,
                source_version=target.version, step=len(history) + 1, action=action, reason=reason,
                evidence=evidence, basis=target.basis, actor_id=actor.staff_id, actor_label=actor.label,
                created_at=now, updated_at=now))
            form.complete(key)
            on_saved(target.chart, action, form.key)
            if not db.execute(self._history(target.chart).where(events.c.id == form.key)).one().audit_linked:
                raise RuntimeError("CORRECTION_AUDIT_MISSING")
