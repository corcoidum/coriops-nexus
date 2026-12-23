"""혈액 접수와 직원 처리 사실. 임상 판정 규칙은 포함하지 않는다."""

from dataclasses import dataclass
from datetime import date, datetime
from uuid import UUID

from .ledger import LabRecord


@dataclass(frozen=True, repr=False)
class LabOrder:
    id: UUID
    chart_no: str
    patient_name: str
    received_date: date
    exam_kinds: tuple[str, ...]
    report_ref: str

    def matches(self, case_id: UUID, record: LabRecord) -> bool:
        return (self.id == case_id and self.chart_no == record.chart_no and self.patient_name == record.patient_name
                and self.received_date == record.received_date and sorted(self.exam_kinds) == sorted(record.exam_kinds))


@dataclass(frozen=True, repr=False)
class LabHold:
    reason: str
    by: str
    at: datetime
    version: int


@dataclass(frozen=True, repr=False)
class LabCase:
    id: UUID
    record: LabRecord
    critical_marked_at: datetime | None = None
    critical_marked_by: str = ""
    critical_reported_at: datetime | None = None
    critical_reported_by: str = ""
    result_entered_at: datetime | None = None
    result_entered_by: str = ""
    checked_at: datetime | None = None
    checked_by: str = ""
    registered_by: str = ""
    created_at: datetime | None = None
    updated_at: datetime | None = None
    version: int = 0
    reviewed_at: datetime | None = None
    reviewed_by: str | None = None
    review_history: tuple[dict, ...] = ()
    hold: LabHold | None = None

    @property
    def critical_names(self) -> tuple[str, ...]:
        return tuple(item.name for item in self.record.items if item.critical)

    @property
    def critical(self) -> bool:
        return any(item.critical for item in self.record.items)

    @property
    def abnormal(self) -> bool:
        return any(item.flag for item in self.record.items)

    @property
    def review_in_progress(self) -> bool:
        return bool(self.review_history and self.review_history[-1].get("action") == "REVIEW_STARTED")

    @property
    def reported_before_review(self) -> bool:
        # 시작 시 현재 보고 근거는 비워진다. 연속 추가 선택을 건너뛰고 직전 확정 상태만 본다.
        # 이전 보고는 알림 구분에만 쓰며 이번 검토의 보고·종결 근거가 될 수 없다.
        if not self.review_in_progress:
            return False
        previous = next((e for e in reversed(self.review_history) if e.get("action") != "REVIEW_STARTED"), None)
        return (previous is not None and previous.get("action") == "REPORT"
                and previous.get("items") == list(self.critical_names))

    @property
    def pending_items(self) -> tuple[str, ...]:
        return tuple(self.review_history[-1]["items"]) if self.review_in_progress else ()

    @property
    def reviewed(self) -> bool:
        if self.review_in_progress or not self.reviewed_at or not self.reviewed_by:
            return False
        review = next((e for e in reversed(self.review_history) if e.get("action") == "REVIEW"), None)
        return (review is not None and review.get("by") == self.reviewed_by
                and review.get("items") == list(self.critical_names))

    @property
    def reported(self) -> bool:
        # 같은 시각이어도 이번 검토 뒤의 동일 항목 전체 보고만 인정한다.
        if not self.critical_reported_at or not self.critical_reported_by or not self.review_history:
            return False
        last = self.review_history[-1]
        return (last.get("action") == "REPORT" and last.get("items") == list(self.critical_names)
                and last.get("by") == self.critical_reported_by)

    @property
    def stage(self) -> str:
        if not self.record.received:
            return "RESULT_PENDING"
        if self.review_in_progress:
            if self.critical and not self.reported_before_review:
                return "CRITICAL_PENDING"
            return "REVIEW_PENDING"
        if not self.reviewed:
            # 이전 미보고 알림을 이관 때문에 숨기지 않는다.
            if self.critical and not self.critical_reported_at:
                return "CRITICAL_PENDING"
            return "REVIEW_PENDING"
        if self.critical and not self.reported:
            return "CRITICAL_PENDING"
        # 보류는 기존 재검토·미보고 경고와 공존한다. 최종 확인 근거로는 쓸 수 없다.
        if self.hold:
            return "HOLD"
        return "CHECK_PENDING" if self.checked_at is None else "DONE"

    @property
    def display_name(self) -> str:
        return f"가림 · {self.record.chart_no[-2:]}"
