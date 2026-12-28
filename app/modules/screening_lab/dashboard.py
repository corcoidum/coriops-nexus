"""혈액검체 접수·결과·확인 서비스. 메모리 시연과 PostgreSQL 저장소를 같은 흐름으로 사용한다.

결과 해석·위급치 판정은 하지 않는다. 직원은 씨젠 결과지(PDF)에서 H/L로 표시된 항목과
정성 검사 Neg/Pos만 옮겨 적고(B14·B16), 위급치는 관리자가 확인한 뒤 표기한다(B15).
"""

from __future__ import annotations

from collections.abc import Callable
from contextlib import ExitStack, contextmanager
from dataclasses import replace
from datetime import date
from threading import RLock
from pathlib import Path
from uuid import UUID, uuid4
from zoneinfo import ZoneInfo

import yaml

from app.kernel.clock import Clock, SystemClock
from app.kernel.form_requests import Submission
from app.kernel.wait_limits import NotStarted, limit
from app.kernel.web import UserError

from .ledger import NOTE_MAX, LabItem, LabLedgerPolicy, LabRecord, load_policy
from .ledger_demo import synthetic_records
from .model import LabCase, LabHold, LabOrder
from .store import MemoryLabStore, PostgresLabStore


STAGE_LABELS = {
    "RESULT_PENDING": "결과 미수신",
    "REVIEW_PENDING": "위급 여부 검토 대기",
    "CRITICAL_PENDING": "원장 보고 대기",
    "CHECK_PENDING": "확인 대기",
    "HOLD": "종결 보류",
    "DONE": "확인 완료",
}
STAGE_ACTIONS = {
    "RESULT_PENDING": "결과 입력",
    "REVIEW_PENDING": "위급 여부 검토",
    "CRITICAL_PENDING": "원장 보고 기록",
    "CHECK_PENDING": "확인 기록",
    "HOLD": "보류 확인",
    "DONE": "기록 보기",
}
HOLD_REASONS = {
    "REVIEW_UNKNOWN": "재검토 시작 저장 여부 불명",
    "CORRECTION": "정정 요청",
    "LATE_REPLY": "완료 후 추가·정정 회신",
}
KST = ZoneInfo("Asia/Seoul")
NAME_MAX = 20
REF_MAX = 30
VALUE_MAX = 20


class LabDashboardService:
    def __init__(self, clock: Clock | None = None, policy: LabLedgerPolicy | None = None,
                 store: MemoryLabStore | PostgresLabStore | None = None):
        self._clock = clock or SystemClock()
        self._policy = policy or load_policy()
        self._lock = RLock()
        self._store = store or MemoryLabStore(orders=(
            LabOrder(UUID(int=6), "00009006", "테스트수진자6", date(2026, 10, 19),
                     ("간검진(AFP)", "추가b형간염"), "TEST-L00006"),
        ))
        path = Path(__file__).resolve().parents[3] / "config" / "lab_workflow.yaml"
        config = yaml.safe_load(path.read_text(encoding="utf-8"))
        self._registration = config["registration"]
        self.wait_ms = config["synthetic_wait_ms"]
        if any(type(self.wait_ms[k]) is not int or self.wait_ms[k] <= 0 for k in ("request", "lock")):
            raise ValueError("INVALID_WAIT_LIMIT")
        if not self.persistent:
            self.reset()

    @property
    def persistent(self) -> bool:
        return self._store.persistent

    @contextmanager
    def transaction(self):
        # 조회와 같은 순서로 서비스 잠금을 먼저 잡고, 접속기록과 저장이 확정될 때까지 유지한다.
        active = limit.get()
        try:
            timeout = min(active.lock_ms, active.remaining_ms()) / 1000 if active else -1
            if not self._lock.acquire(timeout=timeout):
                raise TimeoutError("SERVICE_BUSY")
        except TimeoutError as error:
            raise NotStarted from error
        try:
            with self._store.transaction():
                yield
        finally:
            self._lock.release()

    @contextmanager
    def result_transaction(self, case_id: UUID):
        """번호 연결·수기·PDF 결과도 1A 종결처럼 원행을 먼저 선점한다."""
        with ExitStack() as locks, self._store.transaction() if self.persistent else self.transaction():
            if self.persistent:
                case = self._store.lock_for_check(case_id)
                if case.record.received:
                    raise UserError("이미 결과가 입력됐습니다. 다시 조회해 주세요.", 409)
                locks.enter_context(self._lock)  # 원회차 선점 후 기존 감사·커밋까지의 직렬화도 유지한다.
            yield

    def now(self):
        return self._clock.now()

    def case(self, case_id: UUID) -> LabCase:
        return self._get(case_id)

    def known_id(self, case_id: UUID) -> UUID | None:
        return self._store.known_id(case_id)

    def required_qualitative(self, exam_kinds: tuple[str, ...]) -> tuple[str, ...]:
        return self._policy.qualitative_for(exam_kinds)

    def register(self, *, chart_no: str, patient_name: str, received_date: date | None,
                 exam_kinds: list[str], registered_by: str, sex: str = "", age: str = "",
                 intake_id: UUID | None = None, report_ref: str = "",
                 submission: Submission | None = None) -> UUID | None:
        chart_no, patient_name, sex, age = (v.strip() for v in (chart_no, patient_name, sex, age))
        if not chart_no or len(chart_no) > self._registration["chart_max_length"]:
            raise UserError("차트번호 길이를 확인해 주세요.", 422)
        if not patient_name or len(patient_name) > self._registration["patient_name_max_length"]:
            raise UserError("성명을 확인해 주세요.", 422)
        now = self._clock.now()
        if received_date is None or received_date > now.astimezone(KST).date():
            raise UserError("접수일을 오늘 이전 날짜로 선택해 주세요.", 422)
        if not exam_kinds or not set(exam_kinds) <= set(self._policy.exam_kinds):
            raise UserError("검사 분류를 선택해 주세요.", 422)
        if sex and sex not in self._registration["sexes"]:
            raise UserError("성별을 목록에서 선택해 주세요.", 422)
        if age and (not age.isascii() or not age.isdigit() or int(age) > self._registration["maximum_age"]):
            raise UserError("나이를 확인해 주세요.", 422)
        record = LabRecord(report_ref.strip(), chart_no, patient_name, received_date=received_date, sex=sex or None,
                           age=age or None, exam_kinds=tuple(dict.fromkeys(exam_kinds)))
        case_id = intake_id or uuid4()
        with self._lock:
            cases = self._store.cases()
            existing = next((case for case in cases if case.id == case_id), None)
            if existing is not None:
                # 외부 폼이 없는 격리 복원 보충의 동일 입력 재시도만 기존 규칙을 따른다.
                old = existing.record
                if (submission is None and existing.registered_by == registered_by
                        and (old.chart_no, old.patient_name, old.received_date, old.exam_kinds, old.sex, old.age,
                             old.report_ref) == (record.chart_no, record.patient_name, record.received_date,
                                                 record.exam_kinds, record.sex, record.age, record.report_ref)):
                    return case_id
                raise UserError("이미 사용한 원의뢰 회차입니다. 기존 기록을 확인해 주세요.", 409)
            self._match_order(case_id, record, record.report_ref or None)
            if submission and submission.needs_confirmation([
                    str(c.id) for c in cases if c.record.chart_no == chart_no and c.record.received_date == received_date]):
                return None
            self._store.write(LabCase(case_id, record, registered_by=self._name(registered_by, "접수 직원")), now)
        return case_id

    def _save(self, previous: LabCase, changed: LabCase) -> None:
        self._store.write(changed, self._clock.now(), previous.version)

    def _get(self, case_id: UUID) -> LabCase:
        case = next((case for case in self._store.cases() if case.id == case_id), None)
        if case is None:
            raise UserError("접수 항목을 찾을 수 없습니다.", 404)
        return case

    def result_text(self, case: LabCase) -> str:
        return self._policy.result_text(case.record) or ""

    def paper_snapshot(self, start: date | None = None, end: date | None = None) -> dict:
        with self._lock:
            today = self._clock.now().astimezone(KST).date()
            end = end or today
            start = start or end.replace(day=1)
            if start > end:
                raise UserError("종료일은 시작일 이후로 선택해 주세요.", 422)
            cases = [case for case in self._store.cases()
                     if case.record.received_date and start <= case.record.received_date <= end]
            cases.sort(key=lambda case: (case.record.received_date, case.record.chart_no, str(case.id)))
            rows = [{"id": case.id, "held": case.stopped, "values": self._policy.row_values(
                replace(case.record, patient_name=case.display_name))} for case in cases]
            return {"today": today, "start": start, "end": end, "rows": rows, "cases": cases,
                    "headers": self._policy.headers, "paper_title": self._policy.title, "lab_persistent": self.persistent}

    def snapshot(self, stage: str = "ALL", selected_id: UUID | None = None) -> dict:
        with self._lock:
            if stage not in ("ALL", "HELD") and stage not in STAGE_LABELS:
                raise UserError("알 수 없는 업무 분류입니다.", 422)
            all_cases = self._store.cases()
            counts = {key: sum(case.stage == key for case in all_cases) for key in STAGE_LABELS}
            cases = [case for case in all_cases if stage == "ALL" or case.stage == stage
                     or (stage == "HELD" and case.hold)]
            # 목록과 상세 사이에 다른 연결의 보류·검토가 커밋돼도 한 조회의 버전만 사용한다.
            if selected_id is None:
                selected = cases[0] if cases else None
            else:
                selected = next((case for case in cases if case.id == selected_id), None)
                if selected is None and not any(case.id == selected_id for case in all_cases):
                    raise UserError("접수 항목을 찾을 수 없습니다.", 404)
            return {
                "cases": cases,
                "counts": counts,
                "lab_alerts": self._alert_counts(all_cases),
                "selected": selected,
                "results": {case.id: self.result_text(case) for case in all_cases},
                "today": self._clock.now().astimezone(KST).date(),
                "stage": stage,
                "stage_labels": STAGE_LABELS,
                "stage_actions": STAGE_ACTIONS, "hold_reasons": HOLD_REASONS,
                "total": len(all_cases),
                "kst": KST,
                "item_names": self._policy.item_names,
                "result_flags": self._policy.result_flags,
                "qualitative_values": self._policy.qualitative_values,
                "qualitative_for": self._policy.qualitative_for,
                "qualitative_items": self._policy.qualitative_for(self._policy.exam_kinds),
                "lab_persistent": self.persistent, "exam_kinds": self._policy.exam_kinds,
                "intake_id": uuid4(), "registration": self._registration,
            }

    def _name(self, value: str, label: str) -> str:
        clean = value.strip()
        maximum = self._registration["staff_identity_max_length"] if self.persistent else NAME_MAX
        if not clean or len(clean) > maximum:
            raise UserError(f"{label}을(를) 1~{maximum}자로 입력해 주세요.", 422)
        return clean

    @staticmethod
    def _version(case: LabCase, expected: int | None) -> None:
        if expected != case.version:
            raise UserError("접수 버전이 바뀌었거나 누락됐습니다. 다시 조회해 주세요.", 409)

    def _match_order(self, case_id: UUID, record: LabRecord, ref: str | None) -> None:
        # None은 번호를 비운 신규 접수에서만 사용한다. 기존 원의뢰 번호를 자동 고정하지 않는다.
        if ref is not None and (not ref or len(ref) > REF_MAX):
            raise UserError(f"씨젠 접수번호를 1~{REF_MAX}자로 입력해 주세요.", 422)
        order = self._store.order(case_id, ref)
        if ref is None and order is None:
            return
        if not order or not order.matches(case_id, record):
            raise UserError("원의뢰와 일치하지 않습니다. 장부에서 접수일·분류·회차·번호를 다시 선택해 주세요.", 422)

    def bind_order(self, case_id: UUID, ref: str, version: int | None) -> None:
        with self._lock:
            case = self._get(case_id)
            self._version(case, version)
            self._check_intake_stop(case)
            if case.record.report_ref or case.stage != "RESULT_PENDING":
                raise UserError("이미 대조했거나 결과가 있는 접수입니다. 다시 조회해 주세요.", 409)
            self._match_order(case_id, case.record, ref.strip())
            self._save(case, replace(case, record=replace(case.record, report_ref=ref.strip())))

    @staticmethod
    def _check_intake_stop(case: LabCase) -> None:
        if case.correction_pending:
            raise UserError("정정·취소 미결입니다. 번호 연결과 결과 입력을 중지하세요.", 409)
        if case.order_state == "MISMATCH":
            raise UserError("원의뢰와 일치하지 않습니다. 양쪽 회차의 입력을 중지하고 담당자와 원본을 각각 대조하세요. 번호를 옮기지 마세요.", 422)

    def validate_result(self, case: LabCase, ref: str, reported: date | None) -> None:
        self._check_intake_stop(case)
        if case.stage != "RESULT_PENDING":
            raise UserError("이미 결과가 입력됐습니다. 새로 고친 뒤 확인해 주세요.", 409)
        if ref and ref != case.record.report_ref and any(c.record.report_ref == ref for c in self._store.cases()):
            raise UserError("다른 접수 회차의 번호입니다. 양쪽 원의뢰와 원접수를 각각 대조하세요. 번호를 옮기지 마세요.", 409)
        if not case.record.report_ref or ref != case.record.report_ref:
            raise UserError("원의뢰 접수번호를 대조하고 올바른 회차를 선택해 주세요.", 422)
        self._match_order(case.id, case.record, ref)
        if not reported or not case.record.received_date <= reported <= self.now().astimezone(KST).date():
            raise UserError("결과보고일은 접수일부터 오늘 사이여야 합니다.", 422)

    def enter_result(self, case_id: UUID, *, report_ref: str, report_date: date | None,
                     rows: list[tuple[str, str, str]], qualitative: dict[str, str], no_flagged: bool,
                     entered_by: str, version: int | None, extra_confirmed: bool = False) -> None:
        """결과지에서 H/L 항목과 정성 검사만 옮겨 적는다. 값을 판정하거나 계산하지 않는다."""
        with self._lock:
            case = self._get(case_id)
            self._version(case, version)
            ref = report_ref.strip()
            self.validate_result(case, ref, report_date)
            name = self._name(entered_by, "입력한 직원")
            items: list[LabItem] = []
            for item_name, value, flag in rows:
                item_name, value, flag = item_name.strip(), value.strip(), flag.strip()
                if not (item_name or value or flag):
                    continue
                if item_name not in self._policy.item_names:
                    raise UserError("항목을 목록에서 골라 주세요.", 422)
                if not value or len(value) > VALUE_MAX:
                    raise UserError(f"{item_name} 결과값을 1~{VALUE_MAX}자로 입력해 주세요.", 422)
                if flag not in self._policy.result_flags:
                    raise UserError(f"{item_name}의 판정(H/L)을 골라 주세요.", 422)
                if any(existing.name == item_name for existing in items):
                    raise UserError(f"{item_name}을(를) 두 번 입력했습니다.", 422)
                items.append(LabItem(item_name, value, flag))
            # H/L 항목을 하나도 적지 않은 채 저장되는 실수를 막으려고 '없음'을 직접 확인받는다.
            if items and no_flagged:
                raise UserError("H/L 항목을 입력했다면 'H/L 표시 없음'을 해제해 주세요.", 422)
            if not items and not no_flagged:
                raise UserError("H/L 항목을 입력하거나 'H/L 표시 없음'을 체크해 주세요.", 422)
            required_qualitative = self._policy.qualitative_for(case.record.exam_kinds)
            supplied = {key for key, value in qualitative.items() if value}
            if not supplied <= self._policy.qualitative_names:
                raise UserError("등록된 간염 항목만 입력해 주세요.", 422)
            if supplied - set(required_qualitative) and not extra_confirmed:
                raise UserError("접수 분류 외 추가 간염 검사는 원의뢰와 직접 대조해 주세요.", 422)
            for qualitative_name in self._policy.qualitative_for(self._policy.exam_kinds):
                value = qualitative.get(qualitative_name, "")
                if not value and qualitative_name not in required_qualitative:
                    continue
                if value not in self._policy.qualitative_values:
                    raise UserError(f"{qualitative_name}의 Neg/Pos를 골라 주세요.", 422)
                items.append(LabItem(qualitative_name, value))
            now = self._clock.now()
            record = replace(case.record, report_ref=ref, report_date=report_date, items=tuple(items),
                             result_received=True)
            self._save(case, replace(case, record=record, result_entered_at=now, result_entered_by=name))

    def _review_input(self, case_id: UUID, item_names: list[str], marked_by: str,
                      version: int | None, none: bool) -> tuple[LabCase, str, set[str]]:
        case = self._get(case_id)
        self._version(case, version)
        if not case.record.received or case.checked_at:
            raise UserError("결과 입력 후 종결 전의 기록만 검토할 수 있습니다.")
        name = self._name(marked_by, "확인한 관리자")
        flagged = {item.name for item in case.record.items if item.flag}
        chosen = set(item_names)
        if (not chosen and not none) or (chosen and none) or not chosen <= flagged or len(chosen) != len(item_names):
            raise UserError("H/L 항목 중 위급치를 선택하거나 위급치 없음을 명시해 주세요.", 422)
        if not set(case.critical_names) <= chosen:
            raise UserError("이전 선택을 해제할 수 없습니다. 기존 보고를 보존하고 정정 검토를 요청하세요.", 409)
        if case.reviewed and set(case.critical_names) == chosen:
            raise UserError("이미 검토한 내용입니다. 다시 조회해 주세요.", 409)
        if not set(case.pending_items) <= chosen:
            raise UserError("재검토 미결 항목을 해제할 수 없습니다. 선택 전체를 다시 대조해 주세요.", 409)
        return case, name, chosen

    def start_re_review(self, case_id: UUID, item_names: list[str], marked_by: str, *,
                        version: int | None, none: bool = False) -> int | None:
        """최초 검토는 이미 미결이다. 기존 검토에 추가할 때만 선택 의도를 먼저 영속화한다."""
        with self._lock:
            case, name, chosen = self._review_input(case_id, item_names, marked_by, version, none)
            if not case.reviewed and (not case.review_in_progress or set(case.pending_items) == chosen):
                # 기존 미결 재개는 같은 버전으로 확정하고, 최초 검토는 시작 이력이 없다.
                return case.version if case.review_in_progress else None
            revision = case.version + 1
            event = {"action": "REVIEW_STARTED", "items": [i.name for i in case.record.items if i.name in chosen],
                     "by": name, "at": self.now().isoformat(), "version": revision}
            self._save(case, replace(case, review_history=(*case.review_history, event),
                                     reviewed_at=None, reviewed_by=None,
                                     critical_reported_at=None, critical_reported_by=""))
            return revision

    def mark_critical(self, case_id: UUID, item_names: list[str], marked_by: str, *,
                      version: int | None, none: bool = False) -> None:
        """결과별로 명시적 없음 또는 선택을 기록한다. 추가 표기하면 전체를 다시 보고한다."""
        with self._lock:
            case, name, chosen = self._review_input(case_id, item_names, marked_by, version, none)
            if case.reviewed or (case.review_in_progress and set(case.pending_items) != chosen):
                raise UserError("추가 항목의 재검토를 먼저 시작해 주세요.", 409)
            now = self.now()
            items = tuple(replace(item, critical=item.name in chosen) for item in case.record.items)
            history = case.review_history
            if not case.review_in_progress and not case.reviewed and case.critical:
                # 구버전의 표기·보고는 승인으로 간주하지 않고 원래 근거를 보존한다.
                history += ({"action": "LEGACY", "items": list(case.critical_names), "version": case.version,
                             "by": case.critical_marked_by, "reported_by": case.critical_reported_by,
                             "at": case.critical_marked_at and case.critical_marked_at.isoformat(),
                             "reported_at": case.critical_reported_at and case.critical_reported_at.isoformat()},)
            history += ({"action": "REVIEW", "items": [item.name for item in items if item.critical],
                         "by": name, "at": now.isoformat(), "version": case.version + 1},)
            self._save(case, replace(case, record=replace(case.record, items=items),
                                     reviewed_at=now, reviewed_by=name, review_history=history,
                                     critical_marked_at=now if chosen else None, critical_marked_by=name if chosen else "",
                                     critical_reported_at=None, critical_reported_by=""))

    def report_critical(self, case_id: UUID, reported_by: str, *, version: int | None, item_names: list[str]) -> None:
        with self._lock:
            case = self._get(case_id)
            self._version(case, version)
            if case.stage != "CRITICAL_PENDING" or not case.reviewed or case.checked_at:
                raise UserError("위급 여부 검토를 확정한 뒤 원장 보고를 기록해 주세요.")
            if sorted(item_names) != sorted(case.critical_names):
                raise UserError("선택된 위급 항목 전체를 대조하고 보고해 주세요.", 422)
            name = self._name(reported_by, "보고한 직원")
            now = self.now()
            event = {"action": "REPORT", "items": list(case.critical_names), "by": name,
                     "at": now.isoformat(), "version": case.version + 1}
            self._save(case, replace(case, critical_reported_at=now, critical_reported_by=name,
                                     review_history=(*case.review_history, event)))

    def place_hold(self, case_id: UUID, reason: str, actor: str, *, version: int | None, confirmed: bool,
                   on_saved: Callable[[str, UUID, str], None]) -> None:
        with self._lock:
            case = self._get(case_id)
            self._version(case, version)
            if case.hold:
                raise UserError("이미 보류된 회차입니다. 최신 기록을 확인하세요.", 409)
            if not confirmed or reason not in HOLD_REASONS or not case.record.received:
                raise UserError("결과가 있는 회차와 실제 보류 사유를 확인하세요.", 422)
            if reason == "LATE_REPLY" and not case.checked_at:
                raise UserError("완료 후 회신은 확인이 끝난 회차에만 등록하세요.", 422)
            hold = LabHold(reason, self._name(actor, "보류 등록자"), self.now(), case.version + 1)
            key = uuid4()
            self._store.place_hold(case, hold, key)
            # 같은 차트의 다른 회차와 섞이지 않게 회차 UUID와 보류 버전을 감사에 남기고, 실제 저장을 다시 대조한다.
            on_saved(case.record.chart_no, key, hold.outcome(case.id))
            self._store.confirm_hold(case, hold, key)

    def check(self, case_id: UUID, checked_by: str, followup_note: str = "", *, version: int | None,
              on_checked: Callable[[str], None] | None = None) -> None:
        # DB 모드에서는 서비스 공용 잠금이나 목록 조회로 기다리지 않고 회차부터 선점한다.
        # 감사도 이 트랜잭션에 참여하므로 COMMIT까지 행 잠금이 유지된다.
        with self._store.transaction() if self.persistent else self.transaction():
            case = self._store.lock_for_check(case_id) if self.persistent else self._get(case_id)
            self._version(case, version)
            if case.hold or case.correction_pending or case.order_state == "MISMATCH":
                raise UserError("회차 보류 중입니다. 종결하지 말고 담당자와 원본을 대조하세요.", 409)
            if case.stage != "CHECK_PENDING":
                raise UserError("위급 여부 검토와 필요한 원장 보고를 마친 확인 대기 항목만 종결할 수 있습니다.")
            name = self._name(checked_by, "확인한 직원")
            note = followup_note.strip()
            if len(note) > NOTE_MAX:
                raise UserError(f"비고란은 {NOTE_MAX}자 이내 메모로 적어 주세요.", 422)
            record = replace(case.record, followup_note=note or None)
            self._save(case, replace(case, record=record, checked_at=self._clock.now(), checked_by=name))
            if on_checked is not None:
                on_checked(record.chart_no)

    @staticmethod
    def _alert_counts(cases: list[LabCase]) -> dict[str, int]:
        # 위급 미보고 중 재검토는 위급치 건수의 부분집합이다. 일반 검토와 합산하지 않는다.
        critical = [case for case in cases if case.stage == "CRITICAL_PENDING"]
        return {"critical": len(critical), "holds": sum(case.hold is not None for case in cases),
                "unreported_reviews": sum(case.review_in_progress for case in critical),
                "other_reviews": sum(case.review_in_progress and case.stage == "REVIEW_PENDING" for case in cases)}

    def alert_counts(self) -> dict[str, int]:
        """다른 장부에도 노출되는 경고에는 회차·항목·담당자 없이 건수만 전달한다."""
        with self._lock:
            return self._alert_counts(self._store.cases())

    def critical_pending_count(self) -> int:
        return self.alert_counts()["critical"]

    def subject_of(self, case_id: UUID) -> str:
        with self._lock:
            return self._get(case_id).record.chart_no

    def reset(self) -> None:
        """메모리 시연만 초기화한다. DB 저장 자료는 초기화하지 않는다."""
        if self.persistent:
            raise UserError("DB 저장 모드에서는 시연 초기화를 사용할 수 없습니다.", 403)
        with self._lock:
            now = self._clock.now()
            cases = {}
            for number, record in enumerate(synthetic_records(), 1):
                case = LabCase(UUID(int=number), record)
                if record.received:
                    case = replace(case, reviewed_at=now, reviewed_by="테스트관리자",
                                   review_history=({"action": "REVIEW", "items": list(case.critical_names),
                                                    "by": "테스트관리자", "at": now.isoformat(), "version": 0},))
                if any(item.critical for item in record.items):
                    # 시연 자료의 위급치는 관리자가 이미 표기한 상태로 둔다.
                    case = replace(case, critical_marked_at=now, critical_marked_by="테스트관리자")
                cases[case.id] = case
            self._store.reset(cases)
