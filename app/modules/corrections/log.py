"""원접수별 추가 전용 중지·인수·재확인 이력. id는 발급된 요청 UUID다."""

from sqlalchemy import CheckConstraint, Column, DateTime, ForeignKey, Integer, MetaData, Table, Text, UniqueConstraint
from sqlalchemy.dialects.postgresql import JSONB, UUID

from app.kernel.security_db import staff
from app.modules.endoscopy_pathology.ledger_db import exams
from app.modules.screening_lab.store import lab_cases


metadata = MetaData()
events = Table(
    "correction_events", metadata,
    Column("id", UUID(as_uuid=True), primary_key=True),
    Column("lab_id", UUID(as_uuid=True), ForeignKey(lab_cases.c.id)),
    Column("exam_id", UUID(as_uuid=True), ForeignKey(exams.c.id)),
    Column("source_version", Integer, nullable=False),
    Column("step", Integer, nullable=False),
    Column("action", Text, nullable=False),
    Column("reason", Text, nullable=False),
    Column("evidence", Text, nullable=False),
    Column("basis", JSONB, nullable=False),
    Column("actor_id", UUID(as_uuid=True), ForeignKey(staff.c.id), nullable=False),
    Column("actor_label", Text, nullable=False),
    Column("created_at", DateTime(timezone=True), nullable=False),
    Column("updated_at", DateTime(timezone=True), nullable=False),
    CheckConstraint("num_nonnulls(lab_id, exam_id) = 1 AND source_version >= 0 AND step > 0"),
    CheckConstraint("action IN ('CORRECT','CANCEL','TAKEOVER','RECHECK')"),
    UniqueConstraint("lab_id", "step"), UniqueConstraint("exam_id", "step"),
)
