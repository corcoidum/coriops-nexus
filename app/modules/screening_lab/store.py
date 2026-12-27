"""혈액 장부 저장소. 환자 식별은 공통 테이블, 결과·처리는 별도 테이블에 둔다."""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import asdict, fields, replace
from datetime import datetime
from threading import RLock
from uuid import UUID

from sqlalchemy import Boolean, CheckConstraint, Column, Date, DateTime, ForeignKey, Index, Integer, MetaData, Table, Text, insert, select, text, update
from sqlalchemy.dialects.postgresql import JSONB, UUID as PgUUID
from sqlalchemy.engine import Engine
from sqlalchemy.exc import DBAPIError, IntegrityError

from app.kernel.database import connection, transaction
from app.kernel.patients import PatientConflict, ensure_patient, patients
from app.kernel.security_db import access_logs
from app.kernel.web import UserError

from .ledger import LabItem, LabRecord
from .model import LabCase, LabHold, LabOrder


metadata = MetaData()
lab_orders = Table(
    "lab_orders", metadata,
    Column("id", PgUUID(as_uuid=True), primary_key=True),
    Column("chart_no", Text, nullable=False), Column("patient_name", Text, nullable=False),
    Column("received_date", Date, nullable=False), Column("exam_kinds", JSONB, nullable=False),
    Column("report_ref", Text, nullable=False, unique=True),
    Column("created_at", DateTime(timezone=True), nullable=False),
    Column("updated_at", DateTime(timezone=True), nullable=False),
    CheckConstraint("report_ref <> '' AND report_ref = btrim(report_ref)", name="ck_lab_order_ref"),
)
lab_cases = Table(
    "lab_cases", metadata,
    Column("id", PgUUID(as_uuid=True), primary_key=True),
    Column("patient_id", PgUUID(as_uuid=True), ForeignKey(patients.c.id), nullable=False),
    Column("received_date", Date, nullable=False), Column("report_ref", Text, nullable=False),
    Column("sex", Text), Column("age", Text), Column("exam_kinds", JSONB, nullable=False),
    Column("entrusted_date", Date), Column("report_date", Date), Column("items", JSONB, nullable=False),
    Column("reviewed_at", DateTime(timezone=True)), Column("reviewed_by", Text),
    Column("review_history", JSONB, nullable=False, server_default="[]"),
    Column("result_received", Boolean, nullable=False), Column("followup_note", Text),
    *[Column(name, DateTime(timezone=True)) for name in
      ("critical_marked_at", "critical_reported_at", "result_entered_at", "checked_at")],
    *[Column(name, Text, nullable=False) for name in
      ("critical_marked_by", "critical_reported_by", "result_entered_by", "checked_by", "registered_by")],
    Column("created_at", DateTime(timezone=True), nullable=False),
    Column("updated_at", DateTime(timezone=True), nullable=False), Column("version", Integer, nullable=False),
)
Index("uq_lab_report_ref", lab_cases.c.report_ref, unique=True, postgresql_where=text("report_ref <> ''"))
Index("ix_lab_received_date", lab_cases.c.received_date)


lab_holds = Table(
    "lab_holds", metadata,
    Column("id", PgUUID(as_uuid=True), primary_key=True),
    Column("case_id", PgUUID(as_uuid=True), ForeignKey(lab_cases.c.id), nullable=False, unique=True),
    Column("case_version", Integer, nullable=False),
    Column("reason", Text, nullable=False), Column("held_by", Text, nullable=False),
    Column("created_at", DateTime(timezone=True), nullable=False),
    Column("updated_at", DateTime(timezone=True), nullable=False),
    CheckConstraint("reason IN ('REVIEW_UNKNOWN','CORRECTION','LATE_REPLY')", name="ck_lab_hold_reason"),
)


class MemoryLabStore:
    persistent = False

    def __init__(self, orders: tuple[LabOrder, ...] = ()):
        self._orders = orders
        self._cases: dict[UUID, LabCase] = {}
        self._lock = RLock()

    def order(self, case_id: UUID, ref: str | None = None) -> LabOrder | None:
        matches = [o for o in self._orders if o.id == case_id or o.report_ref == ref]
        if ref is None:
            if len(matches) > 1:
                raise UserError("원의뢰 회차를 확인해 주세요.", 422)
            return matches[0] if matches else None
        return matches[0] if len(matches) == 1 and matches[0].report_ref == ref else None

    @contextmanager
    def transaction(self):
        with self._lock:
            before = self._cases.copy()
            try:
                yield
            except BaseException:
                self._cases = before
                raise

    def known_id(self, case_id: UUID) -> UUID | None:
        with self._lock:
            case = self._cases.get(case_id)
            return case.id if case else None

    def cases(self) -> list[LabCase]:
        with self._lock:
            return list(self._cases.values())

    def write(self, case: LabCase, now: datetime, expected: int | None = None) -> None:
        with self._lock:
            old = self._cases.get(case.id)
            if (expected is None and old) or (expected is not None and (not old or old.version != expected)):
                raise UserError("다른 화면에서 먼저 처리했습니다. 다시 조회해 주세요.", 409)
            for other in self._cases.values():
                if other.record.chart_no == case.record.chart_no and other.record.patient_name != case.record.patient_name:
                    raise UserError("같은 차트번호의 이름이 다릅니다. 원본을 대조해 주세요.", 409)
                if other.id != case.id and case.record.report_ref and other.record.report_ref == case.record.report_ref:
                    raise UserError("이미 사용한 접수번호입니다. 원본을 대조해 주세요.", 409)
            self._cases[case.id] = replace(case, version=(expected or 0) + 1,
                                          created_at=case.created_at or now, updated_at=now)

    def place_hold(self, case: LabCase, hold: LabHold, key: UUID) -> None:
        self.write(replace(case, hold=hold), hold.at, case.version)

    def confirm_hold(self, case: LabCase, hold: LabHold, key: UUID) -> None:
        pass  # 메모리 시연에는 접속기록이 없다.

    def reset(self, cases: dict[UUID, LabCase]) -> None:
        with self._lock:
            self._cases = cases


DERIVED_FIELDS = {"record", "hold", "order_state", "correction_pending"}


def _from_row(row) -> LabCase:
    values = row._mapping
    record = LabRecord(**{f.name: values[f.name] for f in fields(LabRecord) if f.name != "items"},
                       items=tuple(LabItem(**item) for item in values["items"]))
    record = replace(record, exam_kinds=tuple(record.exam_kinds))
    hold = LabHold(row.reason, row.held_by, row.held_at, row.case_version) if row.reason else None
    order = LabOrder(row.order_id, row.order_chart, row.order_name, row.order_date,
                     tuple(row.order_kinds), row.order_ref) if row.order_id else None
    state = "MISMATCH" if row.number_conflict else "ABSENT"
    if order and not row.number_conflict:
        matches = order.matches(row.id, record) and (not record.report_ref or record.report_ref == order.report_ref)
        state = "MATCH" if matches else "MISMATCH"
    return LabCase(record=record, hold=hold, review_history=tuple(values["review_history"]),
                   order_state=state, correction_pending=row.correction_pending,
                   **{f.name: values[f.name] for f in fields(LabCase) if f.name not in DERIVED_FIELDS | {"review_history"}})


class PostgresLabStore:
    persistent = True

    def __init__(self, engine: Engine):
        self.engine = engine

    def order(self, case_id: UUID, ref: str | None = None) -> LabOrder | None:
        # 번호 없는 접수도 이미 발급된 원의뢰 회차와 대조한다. 앱은 조회만 한다.
        query = select(lab_orders).where(lab_orders.c.id == case_id)
        if ref is not None:
            query = query.where(lab_orders.c.report_ref == ref)
        with connection(self.engine) as connected:
            row = connected.execute(query).one_or_none()
            if row:
                return LabOrder(row.id, row.chart_no, row.patient_name, row.received_date,
                                tuple(row.exam_kinds), row.report_ref)
        return None

    def transaction(self):
        return transaction(self.engine)

    @staticmethod
    def _case_query():
        from app.modules.corrections.log import events

        o = lab_orders.c
        # 0006의 고정 번호가 다른 회차에 있으면 미도착으로 분류하지 않는다. 상대 정보는 읽지 않는다.
        other = lab_orders.alias()
        conflict = select(other.c.id).where(lab_cases.c.report_ref != "",
                                             other.c.report_ref == lab_cases.c.report_ref,
                                             other.c.id != lab_cases.c.id).exists()
        # 역방향도 대조한다. 이 회차의 원의뢰 번호를 다른 기존 접수가 점유한 경우다.
        occupied = lab_cases.alias()
        conflict = conflict | select(occupied.c.id).where(
            occupied.c.report_ref == o.report_ref, occupied.c.id != lab_cases.c.id).correlate(
                lab_cases, lab_orders).exists()
        pending = select(events.c.id).where(events.c.lab_id == lab_cases.c.id).exists()
        return (select(lab_cases, pending.label("correction_pending"), o.id.label("order_id"),
                       conflict.label("number_conflict"),
                       o.chart_no.label("order_chart"), o.patient_name.label("order_name"),
                       o.received_date.label("order_date"), o.exam_kinds.label("order_kinds"),
                       o.report_ref.label("order_ref"), patients.c.chart_no, patients.c.name.label("patient_name"),
                       lab_holds.c.reason, lab_holds.c.held_by, lab_holds.c.created_at.label("held_at"),
                       lab_holds.c.case_version)
                .join(patients, lab_cases.c.patient_id == patients.c.id)
                .outerjoin(lab_orders, o.id == lab_cases.c.id)
                .outerjoin(lab_holds, lab_holds.c.case_id == lab_cases.c.id))

    def place_hold(self, case: LabCase, hold: LabHold, key: UUID) -> None:
        # 결과·이력·기존 확인은 건드리지 않고 버전으로 종결·중복 보류와 경합을 판별한다.
        with transaction(self.engine) as db:
            changed = db.execute(update(lab_cases).where(
                lab_cases.c.id == case.id, lab_cases.c.version == case.version
            ).values(version=hold.version, updated_at=hold.at))
            if changed.rowcount != 1:
                raise UserError("회차가 변경됐습니다. 종결을 중지하고 최신 회차와 보류 여부를 다시 확인하세요.", 409)
            db.execute(insert(lab_holds).values(id=key, case_id=case.id, case_version=hold.version,
                       reason=hold.reason, held_by=hold.by, created_at=hold.at, updated_at=hold.at))

    def confirm_hold(self, case: LabCase, hold: LabHold, key: UUID) -> None:
        """같은 트랜잭션에서 회차·보류·성공 감사가 한 행씩인지 다시 읽는다. 오류 없는 생략이나 중복도 전부 취소한다."""
        h, log = lab_holds.c, access_logs.c
        prefix = f"OK:{case.id}:"
        with connection(self.engine) as db:
            saved = db.execute(select(h.id, h.case_version, h.reason, h.held_by, lab_cases.c.version).join(
                lab_cases, lab_cases.c.id == h.case_id).where(h.case_id == case.id)).tuples().all()
            audited = db.execute(select(log.id, log.outcome, log.action, log.actor_label).where(
                log.subject_ref == case.record.chart_no, log.target_type == "lab_hold",
                log.outcome.startswith(prefix, autoescape=True))).tuples().all()
        if saved != [(key, hold.version, hold.reason, hold.by, hold.version)]:
            raise RuntimeError("LAB_HOLD_MISSING")
        if audited != [(key, hold.outcome(case.id), "CREATE", hold.by[:40])]:
            raise RuntimeError("LAB_HOLD_AUDIT_MISMATCH")

    def known_id(self, case_id: UUID) -> UUID | None:
        # 오류 트랜잭션이 끝난 뒤에만 사용한다. 경합 중인 행을 잠그거나 감사 순번을 기다리지 않는다.
        with connection(self.engine) as db:
            return db.scalar(select(lab_cases.c.id).where(lab_cases.c.id == case_id))

    def lock_for_check(self, case_id: UUID) -> LabCase:
        # 환자 행이나 다른 회차를 잠그지 않는다. 시도 중인 검토가 롤백돼도 이 요청을 이어서 종결하지 않는다.
        query = select(lab_cases.c.id).where(lab_cases.c.id == case_id).with_for_update(of=lab_cases, nowait=True)
        with connection(self.engine) as connected:
            try:
                row = connected.execute(query).one_or_none()
            except DBAPIError as error:
                if getattr(error.orig, "sqlstate", None) != "55P03":  # lock_not_available
                    raise
                raise UserError("다른 작업이 진행 중입니다. 종결을 멈추고 다시 조회한 뒤 담당자와 확인해 주세요.", 409) from None
            if row is None:
                raise UserError("접수 항목을 찾을 수 없습니다.", 404)
            # 행 잠금을 얻은 뒤의 새 스냅샷에서 별도 표의 보류까지 읽는다.
            return _from_row(connected.execute(self._case_query().where(lab_cases.c.id == case_id)).one())

    def cases(self) -> list[LabCase]:
        query = self._case_query().order_by(lab_cases.c.created_at, lab_cases.c.id)
        with connection(self.engine) as connected:
            return [_from_row(row) for row in connected.execute(query)]

    def write(self, case: LabCase, now: datetime, expected: int | None = None) -> None:
        try:
            with transaction(self.engine) as connected:
                patient_id = ensure_patient(connected, case.record.chart_no, case.record.patient_name, now)
                values = {f.name: getattr(case, f.name) for f in fields(LabCase) if f.name not in DERIVED_FIELDS}
                record = asdict(case.record)
                record.pop("chart_no")
                record.pop("patient_name")
                values.update(record, patient_id=patient_id, created_at=case.created_at or now,
                              updated_at=now, version=(expected or 0) + 1)
                if expected is None:
                    connected.execute(insert(lab_cases).values(**values))
                else:
                    changed = connected.execute(update(lab_cases).where(
                        lab_cases.c.id == case.id, lab_cases.c.version == expected).values(**values))
                    if changed.rowcount != 1:
                        raise UserError("다른 화면에서 먼저 처리했습니다. 다시 조회해 주세요.", 409)
        except PatientConflict:
            raise UserError("같은 차트번호의 이름이 다릅니다. 원본을 대조해 주세요.", 409) from None
        except IntegrityError as error:
            if getattr(error.orig, "sqlstate", None) != "23505":  # 중복 키 외의 제약 오류는 그대로 전파한다.
                raise
            raise UserError("접수번호 또는 접수 요청이 겹칩니다. 기존 기록을 확인해 주세요.", 409) from None
