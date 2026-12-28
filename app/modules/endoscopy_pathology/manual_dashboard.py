"""조직검체·CLO·Stool 장부 업무 서비스. 라우트는 이 서비스만 호출한다.

흐름: 접수 → 인계 대기 → 결과 대기 → 원장 지시 대기 → 재검 예정 → 종결.
CLO는 원내 판정이라 인계가 없고, 결과를 기록하면 종결한다(A27).
결과 설명·환자 안내는 EMR에서 관리하므로 기록하지 않는다(A12).
저장소: 시연은 MemoryStore(합성 seed), 실사용은 PostgresStore(Alembic 스키마).
"""

from __future__ import annotations

from collections import Counter, defaultdict
from collections.abc import Callable
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta
from hashlib import blake2s, sha256
import json
import os
from pathlib import Path
import re
import secrets
from threading import BoundedSemaphore, RLock
import unicodedata
from uuid import UUID, uuid4

from openpyxl import Workbook
from sqlalchemy.exc import DBAPIError, TimeoutError as PoolTimeout
import yaml

from app.kernel.access_log import AccessLogger
from app.kernel.calendar import ClinicCalendar
from app.kernel.clock import Clock, SystemClock
from app.kernel.database import after_commit, in_transaction, on_rollback, transaction as database_transaction
from app.kernel.export_path import local_directory
from app.kernel.form_requests import FormJournal, Submission, conflict
from app.kernel.tasks import MemoryTaskStore, PostgresTaskStore, RuleBook, TaskEngine, TaskStore
from app.kernel.recall import RecallItem
from app.kernel.web import UserError

from . import import_proof, output_control as output
from .excel_io import (
    EXPORT_COLUMNS, PAPER_FORMS, Issue, LedgerAppConfig, LedgerReader, ParsedWorkbook, RowDraft, WorkbookError,
    build_followup_workbook, build_paper_workbook, build_workbook, format_sex_age,
)
from .ledger import PublicationUnknown, publish_workbook, workbook_bytes
from .ledger_db import ConcurrentUpdate, LedgerStore, MemoryStore, replace_entry
from .ledger_model import (
    KINDS, KST, PROCEDURE_LABELS, STAGE_ACTIONS, STAGE_LABELS, ExportRecord, Handoff, ImportBatch, LedgerEntry,
)
from .result_notation import NotationError, ResultCodeBook
from .rules import ledger_candidates


CONFIG_DIR = Path(__file__).resolve().parents[3] / "config"
STAGE_ORDER = {key: index for index, key in enumerate(STAGE_LABELS)}
REPORT_REF = re.compile(r"^[0-9A-Za-z-]{4,20}$")
CHART_NO = re.compile(r"^[0-9A-Za-z-]{1,20}$")
ISO_DATE = re.compile(r"\d{4}-\d{2}-\d{2}")
SEARCH_MAX = 30
PAGE_SIZE = 50
BULK_MAX = 200
PREVIEW_LIST_MAX = 200
# 재검 대상 기간 필터. 'due'는 재검일이 오늘이거나 지난 사람(도래)이다.
DUE_FILTERS = {"": "전체", "due": "재검 도래", "week": "이번 주", "month": "이번 달", "30d": "30일 이내",
               "range": "기간 지정"}
DUE_RANGE_MAX_DAYS = 732
# 종이 대장의 성별/나이 칸 표기(A15): M/65, F/56. 한쪽만 적어도 받는다.
SEX_AGE = re.compile(r"^\s*([MFmf남여])?\s*/?\s*(\d{1,3})?\s*$")



class DashboardError(UserError):
    """장부 업무 오류. 화면 처리는 커널 UserError와 같다."""


class ConfirmationLimit(DashboardError):
    """본인 폼을 예약하기 전 동시 한도에서만 거부됐다."""


@dataclass(frozen=True)
class DashboardPolicy:
    result_delay_business_days: int
    followup_window_days: int
    handoff_defaults: dict[str, str]
    staff_name_max_length: int
    rut_result_delay_business_days: int = 1

    @classmethod
    def load(cls, path: Path | None = None) -> DashboardPolicy:
        with open(path or CONFIG_DIR / "manual_dashboard.yaml", encoding="utf-8") as source:
            raw = yaml.safe_load(source)
        return cls(int(raw["result_delay_business_days"]), int(raw["followup_window_days"]),
                   dict(raw["handoff_defaults"]), int(raw["staff_name_max_length"]),
                   int(raw["rut_result_delay_business_days"]))


@dataclass(frozen=True)
class SecurityPolicy:
    """config/security.yaml에서 이 화면이 쓰는 값만 읽는다. 보관기간 값은 바꾸지 않고 표시만 한다."""

    retention_years: int
    retention_status: str
    max_upload_bytes: int
    preview_ttl_minutes: int
    maximum_previews: int
    forbidden_path_components: tuple[str, ...]

    @classmethod
    def load(cls, path: Path | None = None) -> SecurityPolicy:
        with open(path or CONFIG_DIR / "security.yaml", encoding="utf-8") as source:
            raw = yaml.safe_load(source)
        return cls(int(raw["retention"]["closed_business_years"]), raw["retention"]["approval_status"],
                   int(raw["import_limits"]["maximum_upload_bytes"]),
                   int(raw["import_limits"]["preview_ttl_minutes"]),
                   int(raw["import_limits"]["maximum_previews"]),
                   tuple(raw["backup"]["forbidden_path_components"]))


@dataclass(frozen=True)
class Alert:
    text: str
    level: str  # normal / warn / danger


@dataclass
class _Preview:
    batch_id: UUID
    owner: str
    expires_at: datetime
    targets: dict
    parsed: ParsedWorkbook
    summary: dict
    new_rows: list[RowDraft]


def _years_after(day: date, years: int) -> date:
    try:
        return day.replace(year=day.year + years)
    except ValueError:  # 2월 29일
        return day.replace(year=day.year + years, day=28)


@dataclass(frozen=True)
class ExportAudit:
    logger: AccessLogger | None  # 메모리 시연에는 접속기록 DB가 없다.
    actor_label: str
    client_ip: str
    request_id: UUID | None = None
    reviewed_id: UUID | None = None
    reason: str = ""
    authorized: Callable | None = None


class ManualDashboardService:
    def __init__(self, clock: Clock | None = None, calendar: ClinicCalendar | None = None,
                 policy: DashboardPolicy | None = None, codebook: ResultCodeBook | None = None,
                 store: LedgerStore | None = None, config: LedgerAppConfig | None = None,
                 security: SecurityPolicy | None = None, export_dir: str | Path | None = None,
                 task_store: TaskStore | None = None, rulebook: RuleBook | None = None):
        self._clock = clock or SystemClock()
        self._calendar = calendar or ClinicCalendar.load()
        self._policy = policy or DashboardPolicy.load()
        self._codebook = codebook or ResultCodeBook.load()
        self._config = config or LedgerAppConfig.load()
        self._security = security or SecurityPolicy.load()
        self._reader = LedgerReader(self._config, self._codebook)
        self._export_dir = export_dir if export_dir is not None else os.environ.get(
            self._config.export["directory_env"], "")
        self._handoff_kinds = self._config.handoff_kinds
        self._review_kinds = self._config.review_kinds
        self._local_lock = RLock()
        self.manual_writes = self._config.manual_writes
        self._write_slots = BoundedSemaphore(self.manual_writes["maximum_in_flight"])
        self.maximum_outputs = self._config.export["maximum_in_flight"]
        self._output_slots = BoundedSemaphore(self.maximum_outputs)
        self._preview_lock = RLock()
        self._previews: dict[bytes, _Preview] = {}
        self._confirming: set[bytes] = set()
        self._marker_key = secrets.token_bytes(32)
        self._store = store if store is not None else MemoryStore()
        # 규칙·할 일(Stage B). 저장은 커널 실행기가, 후보 계산은 이 모듈의 rules.py가 맡는다.
        if task_store is None:
            task_store = PostgresTaskStore(self.engine) if self.persistent else MemoryTaskStore()
        self._tasks = TaskEngine(task_store, rulebook or RuleBook.load(),
                                 self._task_candidates, self._clock)
        if store is None:
            self.reset()

    @property
    def persistent(self) -> bool:
        return getattr(self._store, "persistent", False)

    @property
    def clock(self) -> Clock:
        return self._clock

    @property
    def max_upload_bytes(self) -> int:
        return self._security.max_upload_bytes

    @property
    def tasks(self) -> TaskEngine:
        return self._tasks

    def _task_candidates(self, now: datetime) -> list:
        entries = self._store.entries()
        stages = {e.id: self._stage(e) for e in entries}
        return ledger_candidates(entries, stages, now, self._tasks.book.specs, self._calendar, self._handoff_kinds)

    @property
    def engine(self):
        """DB 저장소의 연결. 로그인·접속기록이 같은 DB를 쓴다."""
        return self._store._engine

    @property
    def _lock(self):
        # DB 업무 안에서는 원행 NOWAIT·버전과 접수 집합 잠금으로 보호한다.
        # 메모리 시연과 직접 호출, 장부 조회 간 전체 규칙 실행은 기존처럼 직렬화한다.
        if self.persistent and in_transaction(self.engine):
            return nullcontext()
        return self._local_lock

    @contextmanager
    def manual_transaction(self):
        if not self.persistent:
            with self.transaction():
                yield
            return
        if not self._write_slots.acquire(blocking=False):
            raise DashboardError("동시 저장 한도로 이번 요청은 시작하지 않았습니다. 재전송을 중지하고 원기록과 대조하세요.", 409)
        try:
            with database_transaction(self.engine):
                on_rollback(self._tasks.invalidate_sync)
                yield
        except (PoolTimeout, TimeoutError) as error:
            raise DashboardError("장부 처리 시간이 지났습니다.", 503) from error
        except DBAPIError as error:
            if getattr(error.orig, "sqlstate", None) in ("55P03", "57014"):
                raise DashboardError("장부 대기 시간이 지났습니다.", 503) from error
            raise
        finally:
            self._write_slots.release()

    @contextmanager
    def transaction(self):
        """장부 변경·할 일·접속기록을 같은 업무로 저장한다. HTTP 핸들러 안에서 사용한다."""
        with self._lock:
            if not self.persistent:
                yield
                return
            try:
                with database_transaction(self.engine):
                    yield
            except BaseException:
                self._tasks.invalidate_sync()
                raise

    @contextmanager
    def output_request(self):
        # HTTP 최상위에서만 한 번 센다. 작업 스레드로 순번을 기다리지 않고 게시·감사 종료까지 유지한다.
        if self.persistent and not self._output_slots.acquire(blocking=False):
            raise DashboardError("동시 출력 한도에 도달해 이번 요청은 준비를 시작하지 않았습니다.", 409)
        try:
            with self.output_transaction():
                yield
        finally:
            if self.persistent:
                self._output_slots.release()

    def output_transaction(self):
        # 게시 대기 중 로그인·조회가 프로세스 잠금 뒤에서 기다리지 않도록 DB 잠금으로 직렬화한다.
        return database_transaction(self.engine) if self.persistent else self.transaction()

    @contextmanager
    def edit_transaction(self, entry_ids=(), *, handoff_form=None):
        """중지와 겹친 쓰기는 공용 잠금을 기다리기 전에 원접수에서 거부한다."""
        with self.manual_transaction():
            form = handoff_form() if handoff_form else None
            if self.persistent and not (form and form.result_id):
                if form:
                    entry_ids = [UUID(row[0]) for row in form.targets]
                try:
                    self._store.lock_entries(entry_ids)
                except ConcurrentUpdate:
                    raise DashboardError("다른 작업이 진행 중입니다. 중지하고 담당자와 원접수를 다시 대조하세요.", 409) from None
                if form:
                    form.journal.lock()
            yield form

    # ---------- 접속기록용 정보주체(차트번호) 조회

    def stage_of(self, entry_id: UUID) -> str:
        with self._lock:
            return self._stage(self._get(entry_id))

    def subject_of(self, entry_id: UUID) -> str:
        return self._get(entry_id).chart_no

    def subjects_of(self, entry_ids: list[UUID]) -> list[str]:
        wanted = set(entry_ids)
        return [e.chart_no for e in self._store.entries() if e.id in wanted]

    def ledger_path_of(self, entry_id: UUID) -> str:
        """그 검사가 속한 장부 화면 주소(조직검체 /dashboard, CLO /clo, 분변잠혈 /fobt)."""
        return self._config.ledger_path(self._get(entry_id).kind)

    def task_source(self, task) -> str | None:
        if task.subject_type != "exam":
            return None
        try:
            return f"{self.ledger_path_of(task.subject_id)}?selected_id={task.subject_id}"
        except UserError:
            return None

    def recall_items(self) -> list[RecallItem]:
        return [RecallItem("ENDOSCOPY", entry.id, entry.followup_due, entry.followup_done_on,
                           entry.followup_done_by, f"/dashboard?selected_id={entry.id}")
                for entry in self._store.entries() if entry.kind == "BIOPSY" and entry.followup_due]

    def ledger_path(self, ledger: str) -> str:
        """폼이 보낸 장부 이름을 알려진 주소로만 바꾼다. 모르는 값이면 조직검체 장부."""
        return self._config.ledgers.get(ledger, self._config.ledgers["tissue"])["path"]

    def known_ledger_path(self, ledger: str) -> str | None:
        """오류 화면의 복귀 주소. 모르는 이름을 다른 장부로 안내하지 않는다."""
        return f"{self.ledger_path(ledger)}?stage=ALL" if ledger in self._config.ledgers else None

    def _ledger_kinds(self, ledger: str) -> tuple[str, ...]:
        if ledger not in self._config.ledgers:
            raise DashboardError("알 수 없는 장부입니다.", 422)
        return self._config.ledger_kinds(ledger)

    def _sources(self) -> list[LedgerEntry]:
        # 원접수 기준 조회. 검체가 없으면 업무 쓰기나 검체 재생성에 사용하지 않는다.
        return self._store.import_entries() if self.persistent else self._store.entries()

    def pending_handoff_subjects(self) -> list[str]:
        return [e.chart_no for e in self._sources() if self._stage(e) == "HANDOFF_PENDING"]

    # ---------- 공통

    def _today(self) -> date:
        return self._clock.now().astimezone(KST).date()

    def _stage(self, entry: LedgerEntry) -> str:
        return entry.stage_for(self._handoff_kinds, self._review_kinds)

    def _closed_on(self, entry: LedgerEntry) -> date | None:
        """종결일. 원장 지시 단계가 없는 종류(CLO)는 결과 기록일이다(A27)."""
        if self._stage(entry) != "CLOSED":
            return None
        if entry.closed_on:
            return entry.closed_on
        if entry.kind not in self._review_kinds and entry.decided_at is None:
            return entry.reported_on
        return None

    def _get(self, entry_id: UUID) -> LedgerEntry:
        for entry in self._store.entries():
            if entry.id == entry_id:
                return entry
        raise DashboardError("장부 항목을 찾을 수 없습니다.", 404)

    def _write(self, **changes) -> None:
        if any(e.correction_pending for e in changes.get("updated", ())):
            raise DashboardError("정정·취소 미결인 검사가 있습니다. 처리를 중지하고 원접수를 대조하세요.", 409)
        try:
            self._store.write(**changes)
        except ConcurrentUpdate:
            raise DashboardError("다른 화면에서 먼저 바뀌었거나 이미 있는 번호입니다. 새로 고친 뒤 다시 입력해 주세요.", 409) from None
        # 바뀐 검사의 할 일만 바로 열고 닫는다. 출력 기록처럼 검사가 바뀌지 않으면 돌리지 않는다.
        subjects = {e.id for e in (*changes.get("inserted", ()), *changes.get("updated", ()))}
        if subjects:
            self._tasks.run(subjects, atomic=self.persistent and changes.get("import_batch") is not None)

    @staticmethod
    def _text(value: str, label: str, maximum: int, required: bool = True) -> str:
        clean = value.strip()
        if (required and not clean) or len(clean) > maximum:
            raise DashboardError(f"{label}을(를) {'1' if required else '0'}~{maximum}자로 입력해 주세요.", 422)
        return clean

    def _check_kind(self, kind: str) -> str:
        if kind not in KINDS:
            raise DashboardError("검사 종류를 선택해 주세요.", 422)
        return kind

    # ---------- 조회

    def _alert(self, entry: LedgerEntry, stage: str, today: date, pickup: dict) -> Alert:
        if entry.site is None:
            return Alert("검체 근거 누락 · 원접수 대조", "danger")
        if stage == "HANDOFF_PENDING":
            if entry.specimen_count is None:
                return Alert("병 수 미상 · 원자료와 실물 대조", "danger")
            if entry.correction_pending:
                return Alert("정정·취소 미결 · 인계 중지", "danger")
            if pickup["pending_specimens"] is None or pickup["stopped"]:
                return Alert("병 수 기록됨 · 전체 인계 중지", "warn")
            if entry.exam_date < today:
                return Alert("이전 검사일 · 인계 누락", "danger")
            return Alert(pickup["text"], pickup["level"])
        if stage == "RESULT_PENDING":
            days = self._calendar.business_days_between(entry.waiting_since, today)
            limit = (self._policy.rut_result_delay_business_days if entry.kind == "CLO"
                     else self._policy.result_delay_business_days)
            delayed = days > limit
            if "RESULT_UNPARSED" in entry.review_codes:
                return Alert("결과 표기 확인 · 다시 입력" + (" · 지연" if delayed else ""),
                             "danger" if delayed else "warn")
            label = "위탁 후" if entry.entrusted_on else "검사 후"
            return Alert(f"{label} {days}진료일" + (" · 지연" if delayed else ""), "danger" if delayed else "normal")
        positive = self._config.is_positive(entry.kind, entry.result_code)
        label = self._config.kind_ledger(entry.kind).get("positive_label", "")
        if stage == "DOCTOR_PENDING":
            if positive:
                return Alert(f"양성 · {label}", "warn")
            if entry.needs_review:
                return Alert(" · ".join(entry.review_labels), "warn")
            return Alert("과거 장부에서 가져옴" if entry.source == "IMPORT" else "결과 입력됨", "normal")
        if stage == "FOLLOWUP":
            left = (entry.followup_due - today).days
            if left < 0:
                return Alert(f"재검 기한 {-left}일 경과", "danger")
            if left == 0:
                return Alert("재검일 오늘", "danger")
            return Alert(f"재검 D-{left}", "warn" if left <= self._policy.followup_window_days else "normal")
        if entry.decided_at is None and entry.kind not in self._review_kinds:
            return Alert("결과 기록 · 종결", "normal")
        if not self._config.has_followup(entry.kind):
            return Alert(label, "warn") if positive else Alert("원장 확인", "normal")
        return Alert("재검 완료" if entry.followup_done_on else "재검 불필요", "normal")

    @staticmethod
    def _specimen_total(entries: list[LedgerEntry]) -> int | None:
        # 엑셀에서 수량을 비워 가져온 검체가 있으면 전체 병 수도 미상이다.
        total = 0
        for entry in entries:
            if entry.specimen_count is None:
                return None
            total += entry.specimen_count
        return total

    def _pickup(self, today: date, now: datetime, pending: list[LedgerEntry], entries: list[LedgerEntry]) -> dict:
        """오늘 수탁기관 수령 시각과 인계 상태. 시각은 config/clinic.yaml이 원천이다."""
        pickup = self._calendar.pickup_time(today)
        handed_today = []
        for handoff in self._store.handoffs():
            if handoff.handed_at.astimezone(KST).date() != today:
                continue
            participants = [e for e in entries if e.handoff_id == handoff.id and e.kind in self._handoff_kinds]
            if participants:
                # 과거 합동 인계 기록은 보존하고, 화면의 건수·병 수만 현재 장부 기준으로 보여준다(A31).
                handed_today.append(replace(handoff, case_count=len(participants),
                                            specimen_count=self._specimen_total(participants)))
        info = {"time": pickup, "pending_cases": len(pending), "stopped": any(e.correction_pending for e in pending),
                "pending_specimens": self._specimen_total(pending), "handed_today": handed_today}
        if not pending:
            info.update(status="DONE" if handed_today else "NONE", level="normal",
                        text="오늘 인계 완료" if handed_today else "인계할 검체 없음")
        elif pickup is None:
            info.update(status="NO_PICKUP", level="warn", text="오늘 수령 없음 · 보관 확인")
        else:
            minutes = int((datetime.combine(today, pickup, KST) - now.astimezone(KST)).total_seconds() // 60)
            if minutes < 0:
                info.update(status="OVERDUE", level="danger", text=f"수령 {pickup:%H:%M} 지남 · 인계 확인")
            else:
                info.update(status="DUE", level="warn", text=f"수령 {pickup:%H:%M}까지 {minutes // 60}시간 {minutes % 60}분")
        if info["stopped"]:
            info.update(level="danger", text=f"정정·취소 미결 · 전체 인계 중지 · {info['text']}")
        if info["pending_specimens"] is None:
            info.update(level="danger", text=f"병 수 미상 · 원자료 대조 필요 · {info['text']}")
        return info

    @staticmethod
    def _matches(entry: LedgerEntry, query: str) -> bool:
        if not query:
            return True
        upper = query.upper()
        return (query in entry.chart_no or (entry.report_ref and query in entry.report_ref)
                or query in entry.patient_name
                or any(f.code.upper() == upper for f in entry.findings) or entry.result_code.upper() == upper)

    def _sort_key(self, entry: LedgerEntry, stage: str, today: date):
        if stage == "RESULT_PENDING":
            within = -self._calendar.business_days_between(entry.waiting_since, today)
        elif stage == "FOLLOWUP":
            within = (entry.followup_due - today).days
        elif stage == "DOCTOR_PENDING":
            within = 0 if entry.needs_review else 1
        elif stage == "CLOSED":
            within = -(self._closed_on(entry) or entry.exam_date).toordinal()
        else:
            within = 0
        return (STAGE_ORDER[stage], within, entry.exam_date, entry.chart_no)

    def _retention(self, entries: list[LedgerEntry], today: date) -> dict:
        years = self._security.retention_years
        closed = [self._closed_on(e) for e in entries]
        expired = [day for day in closed if day and _years_after(day, years) < today]
        return {"years": years, "status": self._security.retention_status, "expired": len(expired)}

    @staticmethod
    def due_window(due: str, today: date, due_from: date | None = None,
                   due_to: date | None = None) -> tuple[date | None, date | None]:
        """재검일 필터의 시작·끝(둘 다 포함). None은 제한 없음."""
        if due not in DUE_FILTERS:
            raise DashboardError("알 수 없는 재검 기간입니다.", 422)
        if due == "due":
            return None, today
        if due == "week":
            monday = today - timedelta(days=today.weekday())
            return monday, monday + timedelta(days=6)
        if due == "month":
            first = today.replace(day=1)
            following = (first + timedelta(days=32)).replace(day=1)
            return first, following - timedelta(days=1)
        if due == "30d":
            return today, today + timedelta(days=30)
        if due == "range":
            if due_from is None or due_to is None or due_to < due_from:
                raise DashboardError("기간의 시작일과 종료일을 확인해 주세요.", 422)
            if (due_to - due_from).days > DUE_RANGE_MAX_DAYS:
                raise DashboardError("기간은 2년 이내로 지정해 주세요.", 422)
            return due_from, due_to
        return None, None

    def _followups(self, stored: list[LedgerEntry], kind: str, query: str, window,
                   kinds: tuple[str, ...] = KINDS) -> list[LedgerEntry]:
        """조건에 맞는 재검 예정 행을 재검일·차트번호 순서로. kinds는 장부에 속한 종류."""
        start, end = window
        rows = [e for e in stored if self._stage(e) == "FOLLOWUP" and e.kind in kinds and (kind == "ALL" or e.kind == kind)
                and (start is None or e.followup_due >= start) and (end is None or e.followup_due <= end)
                and self._matches(e, query)]
        return sorted(rows, key=lambda e: (e.followup_due, e.chart_no))

    def snapshot(self, stage: str = "ALL", selected_id: UUID | None = None, query: str = "",
                 kind: str = "ALL", page: int = 1, due: str = "", due_from: date | None = None,
                 due_to: date | None = None, ledger: str = "tissue", positive: bool = False) -> dict:
        with self._lock:
            self._tasks.run_if_stale()
            kinds = self._ledger_kinds(ledger)
            meta = self._config.ledgers[ledger]
            followup = meta.get("followup", True)
            # 재검 날짜가 없는 장부(분변잠혈)는 재검 예정 카드·기간 필터를 쓰지 않는다(A23).
            # 이름표는 모든 단계를 남겨 둔다: 예전에 재검 날짜를 적은 Stool 행도 목록에서 읽을 수 있어야 한다.
            stage_labels = dict(STAGE_LABELS) if followup else {**STAGE_LABELS, "DOCTOR_PENDING": "원장 확인 대기"}
            stage_actions = dict(STAGE_ACTIONS) if followup else {**STAGE_ACTIONS, "DOCTOR_PENDING": "원장 확인 기록"}
            if due and not followup:
                raise DashboardError("이 장부는 재검 기간을 쓰지 않습니다.", 422)
            if positive and meta.get("positive_re") is None:
                raise DashboardError("이 장부는 양성 대상자 목록이 없습니다.", 422)
            if due:
                stage = "FOLLOWUP"  # 기간 필터는 재검 대상에만 적용한다
            if stage != "ALL" and stage not in STAGE_LABELS:
                raise DashboardError("알 수 없는 업무 분류입니다.", 422)
            if kind != "ALL" and kind not in kinds:
                raise DashboardError("알 수 없는 검사 종류입니다.", 422)
            query = query.strip()
            if len(query) > SEARCH_MAX:
                raise DashboardError(f"검색어는 {SEARCH_MAX}자까지 입력할 수 있습니다.", 422)
            now = self._clock.now()
            today = now.astimezone(KST).date()
            stored = self._sources()
            stages = {e.id: self._stage(e) for e in stored}
            ordered = sorted(stored, key=lambda e: self._sort_key(e, stages[e.id], today))
            in_ledger = [e for e in ordered if e.kind in kinds]
            pending = [e for e in in_ledger if stages[e.id] == "HANDOFF_PENDING"]
            pickup = self._pickup(today, now, pending, in_ledger)
            if pickup["pending_specimens"] is None:
                stage_actions["HANDOFF_PENDING"] = "병 수 대조"
            alerts = {e.id: self._alert(e, stages[e.id], today, pickup) for e in ordered}
            scoped = [e for e in in_ledger if kind == "ALL" or e.kind == kind]
            counts = {key: sum(stages[e.id] == key for e in scoped) for key in STAGE_LABELS}
            # 장부에 없는 단계 카드는 숨긴다: CLO 대장은 인계·원장 지시가 없다(A27). 남은 건이 있으면 보인다.
            has_handoff = any(k in self._handoff_kinds for k in kinds)
            has_review = any(k in self._review_kinds for k in kinds)
            stage_cards = [key for key in STAGE_LABELS
                           if (followup or key != "FOLLOWUP") and (counts[key] or not (
                               (key == "HANDOFF_PENDING" and not has_handoff)
                               or (key == "DOCTOR_PENDING" and not has_review)))]
            columns = meta.get("export_headers")

            def count(stage_key: str, test) -> int:
                return sum(stages[e.id] == stage_key and test(e) for e in scoped)

            flags = {
                "result_delayed": count("RESULT_PENDING", lambda e: alerts[e.id].level == "danger"),
                "code_review": count("DOCTOR_PENDING", lambda e: e.needs_review),
                "imported_pending": count("DOCTOR_PENDING", lambda e: e.source == "IMPORT"),
                "followup_due": count("FOLLOWUP", lambda e: e.followup_due <= today),
                "followup_overdue": count("FOLLOWUP", lambda e: e.followup_due < today),
                "followup_soon": count("FOLLOWUP", lambda e: alerts[e.id].level == "warn"),
            }
            # 양성 표기 결과의 수진자 수(차트번호 기준). CFS 시행 여부는 원장이 정한다.
            positives = [e for e in scoped if self._config.is_positive(e.kind, e.result_code)]
            flags["positive_subjects"] = len({e.chart_no for e in positives})
            window = self.due_window(due, today, due_from, due_to)
            if due:
                matched = self._followups(stored, kind, query, window, kinds)
            elif positive:
                matched = [e for e in positives if self._matches(e, query)]
            else:
                matched = [e for e in scoped if (stage == "ALL" or stages[e.id] == stage) and self._matches(e, query)]
            pages = max(1, -(-len(matched) // PAGE_SIZE))
            page = min(max(page, 1), pages)
            cases = matched[(page - 1) * PAGE_SIZE: page * PAGE_SIZE]
            selected = None
            if selected_id:
                selected = next((e for e in in_ledger if e.id == selected_id), None)
                if selected is None:
                    raise DashboardError("장부 항목을 찾을 수 없습니다.", 404)
            elif cases:
                selected = cases[0]
            history = self._store.exports()
            return {
                "output_entries": in_ledger, "output_history": history,
                "cases": cases, "matched": len(matched), "page": page, "pages": pages,
                "counts": counts, "flags": flags, "alerts": alerts, "stages": stages,
                "selected": selected, "today": today, "stage": stage, "query": query, "kind": kind,
                "stage_labels": stage_labels, "stage_actions": stage_actions, "has_followup": followup, "stage_cards": stage_cards,
                "positive_label": meta.get("positive_label", ""), "positive": positive,
                "kind_labels": {k: self._config.kinds[k]["label"] for k in kinds},
                "procedure_labels": PROCEDURE_LABELS, "handoff_kinds": self._handoff_kinds,
                "ledger": ledger, "ledger_label": self._config.ledgers[ledger]["label"],
                "has_handoff": has_handoff, "review_kinds": self._review_kinds,
                # 수기 엑셀과 같은 열로 보는 장부(CLO 5열). 이름은 목록이라 가린다.
                "columns": columns, "cells": {e.id: self._cells(e, columns) for e in cases} if columns else {},
                "can_export_ledger": self._export_prefix(ledger) is not None,
                "total": len(in_ledger), "pickup": pickup, "pending_entries": pending,
                "sydney_text": self._codebook.format_sydney(dict(selected.sydney)) if selected else "",
                "delay_days": (self._policy.rut_result_delay_business_days if kinds == ("CLO",)
                               else self._policy.result_delay_business_days),
                "window_days": self._policy.followup_window_days,
                "retention": self._retention(stored, today), "persistent": self.persistent,
                "export_ready": bool(self._export_dir), "exports": history[-3:][::-1],
                "unconfirmed": [row for row in reversed(history) if row.publication is None],
                "due": due, "due_from": due_from, "due_to": due_to, "due_window": window, "due_labels": DUE_FILTERS,
                # 화면 링크가 현재 조건을 이어받는 데 쓴다(템플릿 매크로 기본값은 화면 변수를 못 읽는다).
                "current": {"path": self._config.ledgers[ledger]["path"], "ledger": ledger,
                            "stage": stage, "kind": kind, "query": query, "due": due, "positive": positive,
                            "due_from": due_from.isoformat() if due_from else "",
                            "due_to": due_to.isoformat() if due_to else ""},
            }

    @staticmethod
    def _cells(entry: LedgerEntry, columns: list[str]) -> list[str]:
        values = []
        for name in columns:
            value = entry.display_name if name == "수진자명" else EXPORT_COLUMNS[name](entry)
            values.append(value.strftime("%Y.%m.%d") if isinstance(value, date) else str(value or ""))
        return values

    # ---------- 접수·인계·결과·지시

    def _new_entry(self, kind: str, chart_no: str, patient_name: str, exam_date: date | None, sex: str,
                   age: str, procedure_type: str, specimen_count: str, site: str, now: datetime,
                   stored: list[LedgerEntry]) -> LedgerEntry:
        """접수 1건의 입력을 검사해 장부 한 줄을 만든다. 저장은 호출한 쪽이 한 번에 한다."""
        kind = self._check_kind(kind)
        chart_no = chart_no.strip()
        if not CHART_NO.match(chart_no):
            raise DashboardError("차트번호는 영문·숫자 1~20자로 입력해 주세요.", 422)
        name = self._text(patient_name, "성명", 30)
        if exam_date is None or exam_date > self._today():
            raise DashboardError("시행날짜(오늘 이전)를 입력해 주세요.", 422)
        if sex not in ("", "M", "F"):
            raise DashboardError("성별을 선택해 주세요.", 422)
        if age and not (age.isdigit() and int(age) <= 130):
            raise DashboardError("나이는 0~130 숫자로 입력해 주세요.", 422)
        if kind == "CLO":
            procedure_type = "stomach"
        if kind == "STOOL":
            specimen_count = ""  # 새 분변잠혈 접수에는 병 수를 받지 않는다. 과거 저장값은 유지한다(A31).
        if procedure_type not in ("", *PROCEDURE_LABELS):
            raise DashboardError("검사명(stomach·colon)을 선택해 주세요.", 422)
        if kind == "BIOPSY" and not procedure_type:
            raise DashboardError("조직검사는 검사명(stomach·colon)을 선택해 주세요.", 422)
        if specimen_count and not (specimen_count.isdigit() and 1 <= int(specimen_count) <= 99):
            raise DashboardError("개수(병)는 1~99로 입력해 주세요.", 422)
        if kind == "BIOPSY" and not specimen_count:
            raise DashboardError("조직검사는 개수(병)를 입력해 주세요.", 422)
        if any(e.chart_no == chart_no and e.patient_name != name for e in stored):
            raise DashboardError("같은 차트번호에 다른 이름이 등록돼 있습니다. 차트번호를 확인해 주세요.", 422)
        return LedgerEntry(
            id=uuid4(), kind=kind, chart_no=chart_no, patient_name=name, exam_date=exam_date,
            created_at=now, updated_at=now, sex=sex or None, age=int(age) if age else None,
            procedure_type=procedure_type or None, specimen_count=int(specimen_count) if specimen_count else None,
            site=self._text(site, "부위", 80, required=False),
        )

    def register(self, kind: str, chart_no: str, patient_name: str, exam_date: date | None, sex: str = "",
                 age: str = "", procedure_type: str = "", specimen_count: str = "", site: str = "",
                 *, submission: Submission | None = None) -> UUID | None:
        """새 검사 1건 접수. 같은 차트번호에 다른 이름이면 덮어쓰지 않고 거부한다."""
        with self._lock:
            stored = self._store.entries()
            entry = self._new_entry(kind, chart_no, patient_name, exam_date, sex, age, procedure_type,
                                    specimen_count, site, self._clock.now(), stored)
            if submission and submission.needs_confirmation([
                    str(e.id) for e in stored if (e.kind, e.chart_no, e.exam_date) ==
                    (entry.kind, entry.chart_no, entry.exam_date)]):
                return None
            self._write(inserted=[entry])
            return entry.id

    def register_endoscopy(self, chart_no: str, patient_name: str, exam_date: date | None, sex_age: str,
                           procedure_type: str, biopsy: bool, site: str, specimen_count: str,
                           rut: bool) -> list[UUID]:
        """종이 검체 관리 장부(①) 한 줄 = 내시경 1회. 조직검사·RUT(CLO) 건을 함께 만들고 한 번에 저장한다."""
        with self._lock:
            sex, age = parse_sex_age(sex_age)
            if procedure_type not in PROCEDURE_LABELS:
                raise DashboardError("검사명(stomach·colon)을 선택해 주세요.", 422)
            if not biopsy and not rut:
                raise DashboardError("조직검사나 RUT 중 하나 이상을 선택해 주세요. 둘 다 없으면 장부에 올리지 않습니다.", 422)
            if rut and procedure_type != "stomach":
                raise DashboardError("RUT는 stomach 검사에서만 기록합니다.", 422)
            now, stored = self._clock.now(), self._store.entries()
            entries = []
            if biopsy:
                entries.append(self._new_entry("BIOPSY", chart_no, patient_name, exam_date, sex, age,
                                               procedure_type, specimen_count, site, now, stored))
            if rut:
                entries.append(self._new_entry("CLO", chart_no, patient_name, exam_date, sex, age,
                                               procedure_type, "", "", now, stored))
            self._write(inserted=entries)
            return [e.id for e in entries]

    @staticmethod
    def handoff_targets(pending: list[LedgerEntry]) -> list:
        return sorted([str(e.id), e.version, e.specimen_count] for e in pending)

    def _handoff_name(self, value: str, label: str) -> str:
        # strip으로 사라지는 탭·개행도 원문에서 거부한다. 요청 지문은 제출 원문 그대로다.
        if any(unicodedata.category(char) in {"Cc", "Cf"} or char in "\u115f\u1160\u3164\uffa0" for char in value):
            raise DashboardError(f"{label}에 제어·서식 문자나 한글 채움 문자를 사용할 수 없습니다.", 422)
        name = self._text(unicodedata.normalize("NFC", value), label, self._policy.staff_name_max_length)

        def comparable(text: str) -> str:
            # 비교할 때만 결합 부호·이체자 선택자·공백류를 제외한다. 저장할 이름의 악센트는 보존한다.
            return "".join(c for c in unicodedata.normalize("NFD", text)
                           if unicodedata.category(c)[0] not in "CMZ" and c != "\u2800")

        key = comparable(name)
        if not any(char.isalpha() for char in key):
            raise DashboardError(f"{label}에 표시되는 이름을 입력해 주세요.", 422)
        if key in {comparable(v) for v in self._policy.handoff_defaults.values()}:
            raise DashboardError("시연 기본값을 사용할 수 없습니다. 세 담당자를 직접 확인해 주세요.", 422)
        return name

    def handoff(self, registered_by: str, handed_by: str, receiver_name: str, confirmed_count: int,
                *, targets: list | None = None, handoff_id: UUID | None = None) -> list[str]:
        """인계 대기 검체 전체를 한 번에 넘긴다. 확인 병 수가 장부와 다르면 기록하지 않는다."""
        with self._lock:
            pending = [e for e in self._sources() if e.kind == "BIOPSY" and self._stage(e) == "HANDOFF_PENDING"]
            if any(e.site is None for e in pending):
                raise DashboardError("검체 근거 누락 · 전체 인계를 중지하고 원접수와 실물을 대조하세요.", 409)
            if any(e.correction_pending for e in pending):
                raise DashboardError("정정·취소 미결 검체가 있어 전체 인계를 중지했습니다.", 409)
            expected = self._specimen_total(pending)
            if expected is None:
                raise DashboardError("병 수 미상 검체가 있어 전체 인계를 중지했습니다. 원자료를 대조해 주세요.", 409)
            if targets is not None and self.handoff_targets(pending) != targets:
                raise conflict()
            if not pending:
                raise DashboardError("인계할 검체가 없습니다.")
            names = (self._handoff_name(registered_by, "접수인"), self._handoff_name(handed_by, "인계인"),
                     self._handoff_name(receiver_name, "수령인"))
            if confirmed_count != expected:
                raise DashboardError(
                    f"병 수가 맞지 않습니다. 장부 {expected}병 / 확인 {confirmed_count}병. 다시 세어 주세요.", 422)
            now = self._clock.now()
            record = Handoff(handoff_id or uuid4(), now, *names, specimen_count=expected, case_count=len(pending))
            today = now.astimezone(KST).date()
            self._write(handoff=record, updated=[
                replace_entry(e, now, handoff_id=record.id, entrusted_on=today, registered_by=names[0],
                              handed_by=names[1], received_by=names[2]) for e in pending])
            return [e.chart_no for e in pending]

    def handoff_source(self, handoff_id: UUID) -> dict:
        entries = [e for e in self._store.entries() if e.handoff_id == handoff_id]
        return {"cases": len(entries), "unknown": sum(e.specimen_count is None for e in entries),
                "count": self._specimen_total(entries)}

    def handoff_receipt(self, handoff_id: UUID) -> Handoff:
        record = next((h for h in self._store.handoffs() if h.id == handoff_id), None)
        if record is None:
            raise DashboardError("인계 기록을 찾을 수 없습니다.", 404)
        return record

    def receive(self, entry_id: UUID, report_ref: str, result_notation: str, site_summary: str,
                sydney_notation: str = "") -> None:
        with self._lock:
            entry = self._get(entry_id)
            if self._stage(entry) != "RESULT_PENDING":
                if entry.kind == "CLO" and entry.reported_on:
                    raise DashboardError("이미 결과가 기록돼 상태가 달라졌습니다. 원회차를 다시 조회하세요.", 409)
                raise DashboardError("결과 대기 항목에서 입력해 주세요.")
            ref = report_ref.strip()
            if (ref or entry.kind == "BIOPSY") and not REPORT_REF.match(ref):
                raise DashboardError("접수번호는 영문·숫자 4~20자로 입력해 주세요.", 422)
            if ref and any(o.kind == entry.kind and o.report_ref == ref and o.id != entry.id
                           for o in self._store.entries()):
                raise DashboardError("다른 검체에 이미 입력된 접수번호입니다.", 422)
            findings, result_code = (), ""
            try:
                if self._config.kinds[entry.kind]["result_format"] == "codes":
                    findings = self._codebook.parse_findings(result_notation)
                else:
                    result_code = result_notation.strip()
                    if not self._config.short_result_pattern.match(result_code):
                        raise DashboardError("결과는 +, -, 양성, 음성처럼 20자 이내 판정으로 입력해 주세요.", 422)
                sydney = self._codebook.parse_sydney(sydney_notation) if sydney_notation.strip() else {}
            except NotationError as error:
                raise DashboardError(str(error), 422) from None
            if sydney and entry.procedure_type != "stomach":
                raise DashboardError("Sydney 등급은 위 검체에만 입력합니다.", 422)
            site = self._text(site_summary, "부위", 80, required=entry.kind == "BIOPSY")
            now = self._clock.now()
            self._write(updated=[replace_entry(
                entry, now, report_ref=ref, reported_on=now.astimezone(KST).date(), findings=findings,
                result_code=result_code, sydney=tuple(sydney.items()), site=site or entry.site, review_codes=())])

    def _decision(self, entry: LedgerEntry, mode: str, due_date: date | None, reason: str, now: datetime,
                  actor: str | None):
        if self._stage(entry) != "DOCTOR_PENDING":
            raise DashboardError("결과 입력 후 원장 지시를 기록해 주세요.")
        if entry.kind == "BIOPSY" and entry.specimen_count is None:
            raise DashboardError("병 수 미상 · 종결을 보류하고 원자료와 실물을 대조하세요.", 409)
        if not self._config.has_followup(entry.kind):
            # 분변잠혈은 재검 날짜 없이 원장 확인만 남긴다. 메모는 선택(A23).
            if mode != "confirmed":
                raise DashboardError("분변잠혈 대장은 재검 날짜 없이 원장 확인만 기록합니다.", 422)
            return replace_entry(entry, now, decided_at=now, decided_by=actor, followup_due=None,
                                 no_followup_reason=self._text(reason, "확인 메모", 120, required=False))
        if mode == "required":
            if due_date is None:
                raise DashboardError("원장이 정한 재검 날짜를 입력해 주세요.", 422)
            # 연도 오타 등으로 이미 지난 날짜가 지시로 남지 않게 한다. 날짜를 대신 정하지는 않는다.
            if due_date < now.astimezone(KST).date():
                raise DashboardError("재검 날짜가 오늘보다 이전입니다. 원장이 정한 날짜를 다시 확인해 주세요.", 422)
            clean_reason = ""
        elif mode == "not_required":
            clean_reason = self._text(reason, "재검 불필요 사유", 120)
            due_date = None
        else:
            raise DashboardError("재검 여부를 선택해 주세요.", 422)
        # 재검 간격을 추천하거나 계산하지 않고 입력 날짜만 보관한다.
        return replace_entry(entry, now, decided_at=now, decided_by=actor, followup_due=due_date,
                             no_followup_reason=clean_reason)

    def decide(self, entry_id: UUID, mode: str, due_date: date | None = None, reason: str = "",
               actor: str | None = None) -> None:
        """actor는 기록한 계정 이름이다(원장 본인 또는 대리 입력자)."""
        with self._lock:
            self._write(updated=[self._decision(self._get(entry_id), mode, due_date, reason, self._clock.now(),
                                                actor)])

    def bulk_not_required(self, entry_ids: list[UUID], reason: str, actor: str | None = None) -> int:
        """원장이 고른 여러 건에 같은 '재검 불필요'(분변잠혈은 '확인') 지시를 한 번에 기록한다.
        하나라도 안 되면 전부 취소."""
        with self._lock:
            unique = list(dict.fromkeys(entry_ids))
            if not unique or len(unique) > BULK_MAX:
                raise DashboardError(f"1~{BULK_MAX}건을 선택해 주세요.", 422)
            stored = {e.id: e for e in self._store.entries()}
            if any(i not in stored for i in unique):
                raise DashboardError("장부 항목을 찾을 수 없습니다.", 404)
            now = self._clock.now()
            changes = []
            for entry in (stored[i] for i in unique):
                if self._stage(entry) != "DOCTOR_PENDING":
                    # 응답을 놓친 뒤의 재전송일 수 있다. 완료로 단정하지 않고 선택 건 전체를 다시 보게 한다.
                    raise DashboardError("지시 대기가 아닌 건이 있어 이번 요청은 저장하지 않았습니다. 앞서 보낸 지시가 처리됐을 수 "
                                         "있으니 다시 보내지 말고 원래 장부에서 선택한 건을 모두 재조회하세요.")
                changes.append(self._decision(entry, "not_required" if self._config.has_followup(entry.kind)
                                              else "confirmed", None, reason, now, actor))
            self._write(updated=changes)
            return len(changes)

    def complete_followup(self, entry_id: UUID, done_on: date | None, actor: str | None = None) -> None:
        with self._lock:
            entry = self._get(entry_id)
            if entry.kind == "BIOPSY" and entry.specimen_count is None:
                raise DashboardError("병 수 미상 · 종결을 보류하고 원자료와 실물을 대조하세요.", 409)
            if self._stage(entry) != "FOLLOWUP":
                raise DashboardError("재검 예정 항목에서 기록해 주세요.")
            if done_on is None or done_on > self._today():
                raise DashboardError("재검을 시행한 날짜(오늘 이전)를 입력해 주세요.", 422)
            self._write(updated=[replace_entry(entry, self._clock.now(), followup_done_on=done_on,
                                               followup_done_by=actor)])

    # ---------- 엑셀 가져오기·대조

    @staticmethod
    def _diff(draft: RowDraft, entry: LedgerEntry | RowDraft, *, reconcile: bool) -> list[str]:
        pairs = [
            ("접수번호", draft.report_ref, entry.report_ref),
            ("결과보고일", draft.reported_on, entry.reported_on),
            ("결과", draft.result_notation, entry.result_notation),
            ("검체수량", draft.specimen_count, entry.specimen_count),
            ("특이소견", draft.sydney, dict(entry.sydney)),
            ("검사위치", draft.site, entry.site),
            ("위탁일", draft.entrusted_on, entry.entrusted_on),
        ]
        if reconcile:
            if draft.kind == "CLO":
                # 원내 5열에는 회신날짜가 없다. 검사일과 실제 결과 입력일을 혼동하지 않는다.
                pairs = [("성별", draft.sex, entry.sex), ("CLO결과", draft.result_code, entry.result_code)]
            else:
                pairs.extend([("나이", draft.age, entry.age), ("성별", draft.sex, entry.sex),
                              ("검사종류", draft.procedure_type, entry.procedure_type),
                              ("접수인", draft.registered_by, entry.registered_by),
                              ("인계인", draft.handed_by, entry.handed_by),
                              ("인수인", draft.received_by, entry.received_by)])
        return [label for label, left, right in pairs if (reconcile or left or right) and left != right]

    def _duplicate_fields(self, parsed: ParsedWorkbook) -> dict[tuple, str]:
        """중복 키마다 서로 다른 항목명만 남긴다. 첫 행을 채택하거나 원문을 표시하지 않는다."""
        groups: dict[tuple, list[RowDraft]] = defaultdict(list)
        for sheet in parsed.sheets:
            for draft in sheet.rows:
                groups[draft.key].append(draft)
        conflicts = {}
        for key, rows in groups.items():
            if len(rows) < 2:
                continue
            fields = set()
            first = rows[0]
            for row in rows[1:]:
                fields.update(self._diff(row, first, reconcile=True))
                for field, label in (("chart_no", "차트번호"), ("patient_name", "수진자명"), ("exam_date", "검사일")):
                    if getattr(row, field) != getattr(first, field):
                        fields.add(label)
            conflicts[key] = ", ".join(sorted(fields))
        return conflicts

    @staticmethod
    def _mixed_keys(parsed: ParsedWorkbook) -> set[tuple]:
        """번호가 다 있거나 검사종류로 구분되는 반복은 허용한다. 빈칸을 회차 근거로 쓰지 않는다."""
        groups = defaultdict(list)
        for sheet in parsed.sheets:
            for draft in sheet.rows:
                groups[draft.kind, draft.chart_no, draft.exam_date].append(draft)
        mixed = set()
        for rows in groups.values():
            blanks = {row.procedure_type for row in rows if not row.report_ref}
            for row in rows:
                for procedure in blanks:
                    if procedure and row.procedure_type and procedure != row.procedure_type:
                        continue
                    if row.report_ref or procedure != row.procedure_type:
                        mixed.add(row.key)
                        mixed.add((row.kind, row.chart_no, row.exam_date, procedure))
        return mixed

    def _classify(self, parsed: ParsedWorkbook, existing: list[LedgerEntry], *,
                  reconcile: bool = False) -> tuple[dict, list[RowDraft]]:
        by_ref = {(e.kind, e.report_ref): e for e in existing if e.report_ref}
        by_natural: dict[tuple, list[LedgerEntry]] = defaultdict(list)
        for entry in existing:
            by_natural[(entry.kind, entry.chart_no, entry.exam_date)].append(entry)
        names = {e.chart_no: e.patient_name for e in existing}
        sheets, differences, missing, new_rows = [], [], [], []
        issues = list(parsed.issues)
        issue_counts = Counter((i.sheet, i.code) for i in issues)
        # 같은 장부의 월별 시트를 합쳐 DB 한 건을 한 번만 센다.
        matched: set[UUID] = set()
        pending: set[UUID] = set()
        pairs: list[tuple[RowDraft, LedgerEntry, dict]] = []
        duplicates = self._duplicate_fields(parsed)
        mixed = self._mixed_keys(parsed)
        review_rows = {(i.sheet, i.row) for i in issues if i.row}
        invalid_rows = {(i.sheet, i.row) for i in issues if i.code in ("INVALID_DATE", "INVALID_VALUE", "UNNAMED_COLUMN")}
        name_conflicts = {(i.sheet, i.row) for i in issues if i.code == "NAME_MISMATCH"}
        result_reviews = {(i.sheet, i.row) for i in issues if i.code in ("REVIEW_SYDNEY", "REVIEW_RESULT")}
        for sheet in parsed.sheets:
            counts = {
                "new": 0, "same": 0, "different": 0,
                "errors": sum(issue_counts[sheet.sheet, code] for code in (
                    "INVALID_REQUIRED", "INVALID_VALUE", "INVALID_DATE", "UNREADABLE_CELL", "UNNAMED_COLUMN")),
                "duplicates": 0,
                "outside": issue_counts[sheet.sheet, "OUTSIDE"],
            }
            for draft in sheet.rows:
                # 중복은 첫 행도 보류한다. 연결된 DB 건을 엑셀 누락으로 중복 집계하지 않는다.
                duplicate = draft.key in duplicates
                if duplicate:
                    issues.append(Issue(sheet.sheet, draft.row, "DUPLICATE_REVIEW", duplicates[draft.key]))
                    counts["duplicates"] += 1
                location = (sheet.sheet, draft.row)
                match = by_ref.get((draft.kind, draft.report_ref)) if draft.report_ref else None
                review = duplicate or location in invalid_rows or (reconcile and location in review_rows)
                name_conflict = (sheet.sheet, draft.row) in name_conflicts
                if not name_conflict and draft.chart_no in names and names[draft.chart_no] != draft.patient_name:
                    issues.append(Issue(sheet.sheet, draft.row, "NAME_MISMATCH", "수진자명"))
                    name_conflict = True
                if name_conflict:
                    review = True
                if match is not None and (match.chart_no != draft.chart_no or match.exam_date != draft.exam_date
                                          or (match.procedure_type and draft.procedure_type
                                              and match.procedure_type != draft.procedure_type)):
                    # 식별 정보가 충돌한 원행은 다른 무번호 행에도 배정하거나 누락으로 노출하지 않는다.
                    pending.add(match.id)
                    issues.append(Issue(sheet.sheet, draft.row, "IDENTITY_MISMATCH", "접수번호"))
                    continue
                if match is None:
                    candidates = [e for e in by_natural[(draft.kind, draft.chart_no, draft.exam_date)]
                                  if (not draft.procedure_type or not e.procedure_type
                                      or e.procedure_type == draft.procedure_type)
                                  and (not e.report_ref or not draft.report_ref)]
                    if len(candidates) > 1:
                        pending.update(e.id for e in candidates)
                        issues.append(Issue(sheet.sheet, draft.row, "AMBIGUOUS"))
                        continue
                    match = candidates[0] if candidates else None
                    if draft.key in mixed and (not review or not reconcile):
                        issues.append(Issue(sheet.sheet, draft.row, "AMBIGUOUS" if match else "MIXED_IDENTITY"))
                        review = True
                if match and match.correction_pending:
                    pending.add(match.id)
                    issues.append(Issue(sheet.sheet, draft.row, "PENDING_CORRECTION"))
                    continue
                if review:
                    if match is not None:
                        pending.add(match.id)
                    continue
                if match is None:
                    counts["new"] += 1
                    new_rows.append(draft)
                    continue
                pairs.append((draft, match, counts))
            if reconcile:
                review_count = sum((sheet.sheet, d.row) in result_reviews for d in sheet.rows)
            else:
                review_count = sum(1 for d in sheet.rows if d.review_codes or any(not f.registered for f in d.findings))
            sheets.append({"kind": sheet.kind, "sheet": sheet.sheet, "counts": counts, "skipped": sheet.skipped,
                           "ignored_headers": sheet.ignored_headers, "unknown_headers": sheet.unknown_headers,
                           "review": review_count})
        # 번호가 다른 여러 행이 하나의 무번호 원접수에 걸려도 첫 행을 임의 배정하지 않는다.
        hits = Counter(match.id for _, match, _ in pairs)
        pending.update(key for key, count in hits.items() if count > 1)
        for sheet in parsed.sheets:
            for chart, day, procedure in sheet.uncertain_rows:
                pending.update(e.id for e in by_natural[sheet.kind, chart, day]
                               if not procedure or not e.procedure_type or procedure == e.procedure_type)
        if reconcile or mixed or any(sheet.uncertain_rows for sheet in parsed.sheets):
            # 전체 시트의 후보를 먼저 보류한다. 검증된 독립 번호 일치만 남기고
            # 다회차의 나머지 후보는 소거법으로 배정하지 않는다.
            pending.difference_update(match.id for draft, match, _ in pairs
                                      if draft.report_ref and draft.report_ref == match.report_ref)
        # 세 경로 모두에서 제외된 행의 동일 번호는 유효한 후보보다 먼저 보류한다.
        for sheet in parsed.sheets:
            if not sheet.skipped:
                pending.update(by_ref[sheet.kind, ref].id for ref in sheet.excluded_refs
                               if (sheet.kind, ref) in by_ref)
        for draft, match, counts in pairs:
            if match.id in pending:
                issues.append(Issue(draft.sheet, draft.row, "AMBIGUOUS"))
                continue
            matched.add(match.id)
            fields = self._diff(draft, match, reconcile=reconcile)
            if fields:
                counts["different"] += 1
                differences.append({"sheet": draft.sheet, "row": draft.row, "entry": match,
                                    "path": self._config.ledger_path(match.kind), "fields": fields})
            else:
                counts["same"] += 1
        if reconcile:
            missing = [{"entry": e, "path": self._config.ledger_path(e.kind)}
                       for e in existing if e.id not in matched and e.id not in pending]
        # 오류 항목은 빠짐없이 보여주되 같은 시트의 한 행은 제외 건수에 한 번만 더한다.
        exclusions = {"REQUIRED_MISSING", "INVALID_REQUIRED", "INVALID_DATE", "INVALID_VALUE", "UNNAMED_COLUMN",
                      "NAME_MISMATCH", "UNREADABLE_CELL",
                      "MIXED_IDENTITY", "IDENTITY_MISMATCH", "AMBIGUOUS", "PENDING_CORRECTION"}
        excluded = defaultdict(set)
        for issue in issues:
            if issue.row and issue.code in exclusions:
                excluded[issue.sheet].add(issue.row)
        for detail in sheets:
            detail["counts"]["invalid"] = len(excluded[detail["sheet"]])
        sheet_order = {s.sheet: index for index, s in enumerate(parsed.sheets)}
        summary = {
            "pending_ids": pending, "sheets": sheets, "uncertain": any(s.uncertain_rows for s in parsed.sheets), "other_sheets": parsed.other_sheets, "blocked": bool(issues), "pending_total": len(pending),
            "issues": sorted(issues, key=lambda i: (sheet_order[i.sheet], i.row))[:PREVIEW_LIST_MAX], "issue_total": len(issues),
            "differences": differences[:PREVIEW_LIST_MAX], "difference_total": len(differences),
            "missing": missing[:PREVIEW_LIST_MAX], "missing_total": len(missing), "new_total": len(new_rows),
        }
        if reconcile:
            db_keys = Counter((e.report_ref,) if e.report_ref else (e.chart_no, e.exam_date, e.procedure_type)
                              for e in existing)
            db_duplicates = sum(n - 1 for n in db_keys.values())
            summary.update(
                db_duplicates=db_duplicates, db_total=len(existing),
                excel_total=len(new_rows) + len(matched),
                same_total=len(matched) - len(differences),
                new_locations=[(d.sheet, d.row, d.exam_date) for d in new_rows[:PREVIEW_LIST_MAX]],
                incomplete=bool(issues or db_duplicates or parsed.other_sheets or any(
                    s["skipped"] or s["review"] or s["unknown_headers"] for s in sheets)
                    or any(e.needs_review for e in existing)),
                db_review=sum(e.needs_review for e in existing), limit=PREVIEW_LIST_MAX,
            )
        return summary, new_rows

    def _read_excel(self, data: bytes, ledger: str, period: tuple[date, date] | None = None) -> ParsedWorkbook:
        kind = None
        if ledger:
            kinds = self._ledger_kinds(ledger)
            if len(kinds) != 1:
                raise DashboardError("시트 이름으로 구분해 올려 주세요.", 422)
            kind = kinds[0]
        if not data:
            raise DashboardError("엑셀 파일을 선택해 주세요.", 422)
        if len(data) > self._security.max_upload_bytes:
            raise DashboardError("파일이 너무 큽니다. 5MB 이하로 올려 주세요.", 413)
        try:
            return self._reader.read(data, self._today(), kind, period=period)
        except WorkbookError as error:
            raise DashboardError(str(error), 422) from None

    def reconcile(self, data: bytes, ledger: str, start: date | None, end: date | None) -> dict:
        """대조는 양쪽에 같은 검사일 범위를 적용한다. 저장용 미리보기나 토큰을 만들지 않는다."""
        if ledger not in ("tissue", "clo"):
            raise DashboardError("대조할 조직검체 장부 또는 CLO 대장을 선택해 주세요.", 422)
        if start is None or end is None or start > end:
            raise DashboardError("검사 시작일과 종료일을 빠짐없이 순서대로 입력해 주세요.", 422)
        parsed = self._read_excel(data, ledger, (start, end))
        kinds = self._ledger_kinds(ledger)
        # 검체가 사라진 회차를 제외하고 집계하면 '엑셀에만' 또는 양쪽 일치로 잘못 보일 수 있다.
        entries = self._store.import_entries() if self.persistent else self._store.entries()
        existing = [e for e in entries if e.kind in kinds and start <= e.exam_date <= end]
        if any(e.site is None for e in existing):
            raise DashboardError("기간 내 검체 근거가 없는 원접수가 있습니다. 마감을 보류하고 기간 마감 대조에서 원회차를 확인하세요.", 409)
        summary, _ = self._classify(parsed, existing, reconcile=True)
        held = [e for e in existing if output.exam_flags(e)]
        summary.update(start=start, end=end, ledger=ledger, label=self._config.ledgers[ledger]["label"],
                       holds=len(held), incomplete=summary["incomplete"] or bool(held))
        return summary

    def _import_state(self, parsed: ParsedWorkbook) -> tuple[dict, list[RowDraft], dict]:
        entries = self._store.import_entries() if self.persistent else self._store.entries()
        drafts = [d for sheet in parsed.sheets for d in sheet.rows]
        days = {(d.kind, d.chart_no, d.exam_date) for d in drafts}
        refs = {(d.kind, d.report_ref) for d in drafts if d.report_ref}
        # 신규 목록만 같아도 비교했던 기존 회차·버전·근거가 바뀌면 전체를 다시 확인한다.
        targets = {e.id: (e, e.patient_id, e.correction_pending) for e in entries
                   if (e.kind, e.chart_no, e.exam_date) in days or (e.kind, e.report_ref) in refs}
        # 행이 형식 검사에서 빠져도 읽은 번호와 종류가 호환되는 후보는 원접수와 대조한다.
        refs.update((s.kind, ref) for s in parsed.sheets for ref in s.excluded_refs)
        candidates = defaultdict(set)
        for d in drafts:
            candidates[d.kind, d.chart_no, d.exam_date].add((d.procedure_type, d.report_ref))
        for sheet in parsed.sheets:
            for chart, day, procedure in sheet.uncertain_rows:
                candidates[sheet.kind, chart, day].add((procedure, ""))

        def affected(e):
            return (e.kind, e.report_ref) in refs or any(
                (not proc or not e.procedure_type or proc == e.procedure_type)
                and (not ref or not e.report_ref)
                for proc, ref in candidates[e.kind, e.chart_no, e.exam_date])

        if any(e.site is None and affected(e) for e in entries):
            raise DashboardError("검체 근거가 없는 원접수입니다. 저장을 중지하고 담당자와 대조하세요.", 409)
        summary, rows = self._classify(parsed, entries)
        return summary, rows, targets

    def excel_context(self) -> dict:
        """엑셀 진입은 할 일 재계산과 원접수 상세 선정을 하지 않는다."""
        entries, history, today = self._sources(), self._store.exports(), self._today()
        return {
            "output_entries": entries, "output_history": history,
            "today": today, "persistent": self.persistent,
            "total": sum(e.kind in self._ledger_kinds("tissue") for e in entries),
            "retention": self._retention(entries, today), "export_ready": bool(self._export_dir),
            "exports": history[-3:][::-1],
            "unconfirmed": [row for row in reversed(history) if row.publication is None],
        }

    def inspect_excel(self, data: bytes, ledger: str) -> dict:
        """조회 전용 경로는 저장용 발급·예약에 접근하지 않는다."""
        return self._import_state(self._read_excel(data, ledger))[0]

    def _target_marker(self, value: str, domain: bytes) -> str:
        # 같은 끝자리도 구별하되 차트와 접수번호는 서로 다른 표식을 쓴다.
        suffix = value[-2:] if len(value) > 2 else ""
        tag = blake2s(value.encode(), key=self._marker_key, person=domain, digest_size=4).hexdigest()
        return f"••{suffix} · {tag}"

    def _import_destination(self, row: RowDraft) -> dict:
        procedure = (self._config.procedure_types.get(row.procedure_type, "종류 미상")
                     if row.kind == "BIOPSY" else self._config.kinds[row.kind]["label"])
        return dict(ledger=self._config.kind_ledger(row.kind)["label"], sheet=row.sheet, row=row.row,
                    day=row.exam_date, procedure=procedure, chart=self._target_marker(row.chart_no, b"chart"),
                    report=self._target_marker(row.report_ref, b"report") if row.report_ref else "번호 없음")

    @contextmanager
    def issuing_import(self, data: bytes, ledger: str, owner: str):
        parsed = self._read_excel(data, ledger)
        summary, rows, targets = self._import_state(parsed)
        if owner and (summary["blocked"] or not rows):
            # HTTP 보류 화면에는 저장 키와 이관 묶음 번호 자체를 발급하지 않는다.
            yield "", summary
            return
        token = secrets.token_urlsafe(32)
        batch_id = uuid4()
        if owner:
            days = [row.exam_date for row in rows]
            summary.update(reference=batch_id.hex[:12], earliest=min(days), latest=max(days),
                           destinations=[self._import_destination(r) for r in rows])
        # 감사 COMMIT과 화면 생성까지 성공한 뒤에만 공개한다. 기존 폼은 교체하지 않는다.
        yield token, summary
        with self._preview_lock:
            now = self._clock.now()
            self._previews = {k: v for k, v in self._previews.items() if v.expires_at > now}
            if len(self._previews) >= self._security.maximum_previews:
                raise DashboardError("미리보기 한도에 도달했습니다. 만료 후 다시 대조하세요.", 409)
            expires = now + timedelta(minutes=self._security.preview_ttl_minutes)
            self._previews[sha256(token.encode()).digest()] = _Preview(batch_id, owner, expires, targets, parsed, summary, rows)

    def preview_import(self, data: bytes, ledger: str = "") -> str:
        """HTTP 발급과 분리된 내부 합성 시험용."""
        with self.issuing_import(data, ledger, "") as (token, _):
            return token

    def _owned_preview(self, key: bytes, owner: str) -> _Preview:
        preview = self._previews.get(key)
        if not preview or preview.owner != owner or preview.expires_at <= self._clock.now():
            raise DashboardError("이 미리보기를 사용할 수 없습니다. 본인 세션에서 다시 대조하세요.", 410)
        if key in self._confirming:
            raise DashboardError("이미 확인 중입니다. 원기록을 다시 조회하세요.", 409)
        return preview

    def preview(self, token: str, owner: str = "") -> dict:
        key = sha256(token.encode()).digest()
        with self._preview_lock:
            return self._owned_preview(key, owner).summary

    def _check_import_state(self, preview: _Preview) -> None:
        summary, rows, targets = self._import_state(preview.parsed)
        if summary["blocked"] or targets != preview.targets or rows != preview.new_rows:
            raise DashboardError("대조 대상이 달라졌습니다. 전체 저장을 중지하고 원기록을 다시 대조하세요.", 409)

    def review_import(self, token: str, owner: str) -> dict:
        key = sha256(token.encode()).digest()
        with self._preview_lock:
            preview = self._owned_preview(key, owner)
        try:
            self._check_import_state(preview)
        except Exception:
            with self._preview_lock:
                self._previews.pop(key, None)
            raise
        # 조회 도중의 만료·다른 탭 확정도 확인한다. 최종 판정은 확정 트랜잭션에서 한다.
        return self.preview(token, owner)

    @contextmanager
    def confirming_import(self, token: str, owner: str, *, actor=None):
        key = sha256(token.encode()).digest()
        with self._preview_lock:
            preview = self._owned_preview(key, owner)
            # DB 연결을 대기열로 쓰지 않는다. 로그인·다른 업무의 풀 여유를 남긴다.
            if len(self._confirming) >= self._config.maximum_confirmations:
                raise ConfirmationLimit("다른 가져오기 처리 중입니다. 동시 한도 초과로 이번 확정은 시작하지 않았습니다. 잠시 후 같은 폼을 다시 보기로 확인하세요.", 409)
            self._confirming.add(key)
        committing = retryable = False
        try:
            if preview.summary["blocked"]:
                raise DashboardError("파일 전체 저장을 보류했습니다. 원접수와 다시 대조하세요.", 409)
            if not preview.new_rows:
                raise DashboardError("새로 저장할 행이 없습니다.", 422)
            # 1B 수기 접수와 같은 집합 잠금. DB·규칙·감사 대기 중 서비스 잠금을 잡지 않는다.
            with (database_transaction(self.engine) if self.persistent else self._lock) as db:
                if self.persistent:
                    db.exec_driver_sql("""
                        SELECT set_config(name, least(NULLIF(setting::int, 0), %s)::text, true)
                        FROM pg_settings WHERE name='lock_timeout'
                    """, (self._config.confirmation_lock_ms,))
                    on_rollback(self._tasks.invalidate_sync)
                    FormJournal(self.engine, self._clock).lock()
                    try:
                        self._store.lock_entries(preview.targets)
                    except ConcurrentUpdate:
                        raise DashboardError("대조 대상이 처리 중입니다. 원접수를 다시 대조하세요.", 409) from None
                self._check_import_state(preview)
                self._check_expiry(preview)
                ids = self._insert_import(preview, actor)
                subjects = [str(e.patient_id) for e in self._store.entries() if e.id in ids and e.patient_id]
                if self.persistent and len(subjects) != len(ids):
                    raise UserError("감사 대상이 일치하지 않습니다. 원접수를 다시 대조하세요.", 500)
                yield len(ids), subjects, preview.batch_id
                if self.persistent:
                    self._check_expiry(preview)
                committing = True
        except Exception as error:
            if (not committing and isinstance(error, DBAPIError) and not error.connection_invalidated
                    and getattr(error.orig, "sqlstate", None) in ("55P03", "57014")):
                raise DashboardError("DB 대기 시간이 끝났거나 처리가 중단됐습니다. 이 폼은 폐기했습니다. 원기록 확인 후 새로 대조하세요.", 409) from None
            # COMMIT 직전까지는 업무 예외로 롤백된다. 이후에는 PostgreSQL이 거부를
            # 명시한 지연 제약 오류만 재시도한다. 연결 단절·반환 뒤 예외는 결과 불명이다.
            disconnected = isinstance(error, DBAPIError) and error.connection_invalidated
            rejected = (isinstance(error, DBAPIError)
                        and getattr(error.orig, "sqlstate", None) in {"P0001", "23503", "23505", "23514"})
            retryable = (self.persistent and not isinstance(error, DashboardError) and not disconnected
                         and (not committing or rejected))
            raise
        finally:
            with self._preview_lock:
                if not retryable:
                    self._previews.pop(key, None)
                self._confirming.discard(key)

    def _check_expiry(self, preview: _Preview) -> None:
        if preview.expires_at <= self._clock.now():
            raise DashboardError("미리보기가 만료됐습니다. 다시 대조하세요.", 410)

    def commit_import(self, token: str) -> int:
        with self.confirming_import(token, "") as (count, _, _):
            return count

    def import_lookup(self, reference):
        return import_proof.lookup(self, reference)

    def _insert_import(self, preview: _Preview, actor) -> set[UUID]:
        digest = sha256(json.dumps(sorted((d.normalized() for d in preview.new_rows), key=repr), default=str,
                                   ensure_ascii=False).encode()).hexdigest()
        now = self._clock.now()
        batch = ImportBatch(preview.batch_id, now, digest, accepted=len(preview.new_rows),
                            skipped=preview.summary["issue_total"],
                            sheet_counts={s["sheet"]: s["counts"]["new"] for s in preview.summary["sheets"]})
        rows = [LedgerEntry(
            id=uuid4(), kind=d.kind, chart_no=d.chart_no, patient_name=d.patient_name, exam_date=d.exam_date,
            created_at=now, updated_at=now, source="IMPORT", sex=d.sex, age=d.age,
            procedure_type=d.procedure_type, specimen_count=d.specimen_count, site=d.site,
            report_ref=d.report_ref, registered_by=d.registered_by, handed_by=d.handed_by,
            received_by=d.received_by, entrusted_on=d.entrusted_on, reported_on=d.reported_on,
            findings=tuple(d.findings), sydney=tuple(d.sydney.items()), result_code=d.result_code,
            review_codes=tuple(d.review_codes), import_batch_id=batch.id,
        ) for d in preview.new_rows]
        self._write(inserted=rows, import_batch=batch)
        if actor:
            import_proof.record(self, batch, actor, rows, preview.new_rows)
        return {row.id for row in rows}

    # ---------- 엑셀 출력

    def _export_folder(self) -> Path:
        """지정 원내 폴더만 허용한다. 링크·클라우드 동기화 경로·없는 폴더는 거부한다."""
        if not self._export_dir:
            raise DashboardError("출력 폴더가 지정되지 않았습니다. 관리자에게 원내 저장 폴더 설정을 요청해 주세요.", 409)
        try:
            return local_directory(Path(self._export_dir), self._security.forbidden_path_components)
        except (OSError, ValueError):
            raise DashboardError("출력 폴더가 없거나 링크·동기화 경로 등으로 허용되지 않습니다.", 409) from None

    def unconfirmed_exports(self) -> list[ExportRecord]:
        return [row for row in reversed(self._store.exports()) if row.publication is None]

    def _export_prefix(self, ledger: str) -> str | None:
        """장부 사본 파일 이름. 분변잠혈은 종이 대장 ③ 양식으로 따로 출력하므로 없다(A22)."""
        if ledger == "tissue":
            return self._config.export["file_prefix"]
        return self._config.ledgers[ledger].get("file_prefix")

    def export_scopes(self) -> dict[str, str]:
        return {key: self._export_prefix(key) for key in self.ledger_choices()["export"]}

    def ledger_choices(self) -> dict[str, dict[str, str]]:
        """엑셀 화면의 장부 선택지. 가져오기는 종류가 하나인 장부, 출력은 사본 양식이 있는 장부."""
        ledgers = self._config.ledgers
        return {"import": {n: m["label"] for n, m in ledgers.items() if len(self._config.ledger_kinds(n)) == 1},
                "export": {n: m["label"] for n, m in ledgers.items() if self._export_prefix(n)}}

    def _export_subject(self, entry: LedgerEntry) -> str:
        if not self.persistent:
            return entry.chart_no  # 감사 DB를 사용하지 않는 메모리 시연
        if entry.patient_id is None:
            raise DashboardError("출력 대상자를 확인할 수 없습니다.", 409)
        return str(entry.patient_id)

    def output_lookup(self, request_id):
        return output.inspect_request(self, request_id)

    def issue_output(self, actor, scope, context):
        entries = context["output_entries"]
        filters = None
        if scope == "재검대상":
            filters = [context["ledger"], context["kind"], context["query"], context["due"],
                       str(context["due_from"]), str(context["due_to"]), str(context["today"])]
        elif "paper_scope" not in context:
            ledger = next(k for k, prefix in self.export_scopes().items() if prefix == scope)
            entries = [e for e in entries if e.kind in self._ledger_kinds(ledger)]
        return output.issue(self, actor, scope, entries, context["output_history"], filters)

    def _prepare_export(self, workbook: Workbook, folder: Path, name: str, now: datetime, subjects: list[str],
                        target: str, actor_id: UUID | None, source: ExportAudit | None,
                        entries, select_entries, *, locations, printed=None, filters=None) -> ExportRecord:
        """환자별 준비 기록과 출력 이력을 먼저 확정한다. 게시 결과는 별도 추가 기록이다."""
        if Path(name).name != name:
            raise DashboardError("출력 파일 이름이 잘못되었습니다.", 409)
        directory = folder.stat()
        request_id = source.request_id if source and source.request_id else uuid4()
        record = ExportRecord(request_id, now, name, len(subjects), actor_id)
        content = workbook_bytes(workbook)

        def publish() -> None:
            # 커밋 대기 중 폴더가 교체되거나 링크로 바뀌었으면 쓰지 않는다.
            checked = self._export_folder()
            if checked != folder or not os.path.samestat(directory, checked.stat()):
                raise OSError("OUTPUT_CHANGED")
            publish_workbook(content, folder / name, export_id=record.id, directory=directory)

        if not self.persistent:
            if any(row.id == record.id for row in self._store.exports()):
                raise DashboardError("이미 처리한 출력 요청입니다. 엑셀 화면에서 이력을 확인하세요.", 409)
            try:
                publish()
            except FileExistsError:
                raise DashboardError("같은 이름의 파일이 있습니다. 잠시 뒤 다시 출력해 주세요.", 409) from None
            except (OSError, PublicationUnknown):
                raise DashboardError("게시 결과를 확인할 수 없습니다. 지정 폴더를 확인해 주세요.", 503) from None
            record = replace(record, publication="PUBLISHED")
            self._write(export=record)
            return record

        # 직접 서비스 호출에도 동일한 감사를 적용한다. HTTP에서는 인증한 계정과 접속지를 넘긴다.
        audit = source or ExportAudit(AccessLogger(self.engine, self._clock), str(actor_id), "local")
        if audit.logger is None:
            raise DashboardError("출력 접속기록을 확인할 수 없습니다.", 503)
        evidence = output.prepare(self, record, audit, folder, content, target, subjects, entries,
                                  printed or entries, filters, select_entries, locations)
        try:
            self._store.write(export=record)
        except ConcurrentUpdate:
            raise DashboardError("이미 처리한 출력 요청입니다. 엑셀 화면에서 이력을 확인하세요.", 409) from None
        audit.logger.record(actor_id=actor_id, actor_label=audit.actor_label, client_ip=audit.client_ip,
                            action="EXPORT", target_type=target, subjects=subjects, detail_count=record.row_count,
                            outcome=f"PREPARED:{record.id}")

        with database_transaction(self.engine) as db:
            if output.proof(db, record, folder, prepared=True) != evidence:
                raise output.stop()

        def finish(outcome: str) -> None:
            try:
                audit.logger.record(actor_id=actor_id, actor_label=audit.actor_label, client_ip=audit.client_ip,
                                    action="EXPORT_FILE", target_type=str(record.id), detail_count=record.row_count,
                                    outcome=outcome)
                # INSERT가 정상 반환돼도 트리거 등으로 결과가 누락·중복됐을 수 있다.
                confirmed, = self._store.exports(record.id)
                if confirmed.publication != outcome:
                    raise PublicationUnknown()
            except Exception:
                raise DashboardError("게시 결과를 확인할 수 없습니다. 재출력 전에 관리자에게 확인해 주세요.", 503) from None

        def publish_committed() -> None:
            linked = False
            try:
                with database_transaction(self.engine) as db:
                    output.lock_sources(db, publication_wait_ms=self._config.export["publication_wait_ms"])
                    output.check_actor(db, actor_id, audit)
                    if (output.versions(select_entries()) != evidence["binding"]["versions"]
                            or output.proof(db, record, folder, prepared=True) != evidence):
                        raise output.stop()
                    output.check_history(db, [r for r in self._store.exports() if r.id != record.id],
                                         record, folder, audit)
                    publish()
                    linked = True
                    if not output.file_matches(folder / name, evidence["file"]):
                        raise PublicationUnknown()
            except UserError as error:
                finish("FAILED")
                raise error
            except PublicationUnknown:
                raise DashboardError("게시 결과를 확인할 수 없습니다. 재출력 전에 관리자에게 확인해 주세요.", 503) from None
            except FileExistsError:
                finish("CONFLICT")
                raise DashboardError("같은 이름의 파일이 있어 게시하지 않았습니다. 기존 파일을 확인해 주세요.", 409) from None
            except Exception:
                if linked:
                    raise DashboardError("게시 결과를 확인할 수 없습니다. 재출력을 중지하세요.", 503) from None
                finish("FAILED")
                raise DashboardError("파일 게시에 실패했습니다. 재출력 전에 관리자에게 확인해 주세요.", 503) from None
            finish("PUBLISHED")

        after_commit(self.engine, publish_committed)
        return record

    def export(self, ledger: str = "tissue", *, actor_id: UUID | None = None, source: ExportAudit | None = None) -> ExportRecord:
        """기존 서비스 호출에서는 출력 기록만 반환한다."""
        record, _ = self.export_with_subjects(ledger, actor_id=actor_id, source=source)
        return record

    def export_with_subjects(self, ledger: str = "tissue", *,
                             actor_id: UUID | None = None, source: ExportAudit | None = None) -> tuple[ExportRecord, list[str]]:
        """실제 사본에 쓰는 행에서 감사 대상도 얻는다. 쓰기 후 장부를 다시 조회하지 않는다."""
        with self.output_transaction():
            kinds = self._ledger_kinds(ledger)
            prefix = self._export_prefix(ledger)
            if prefix is None:
                raise DashboardError("이 장부는 종이 대장 대조 화면에서 출력합니다.", 422)
            if self.persistent and actor_id is None:
                raise DashboardError("출력자를 확인할 수 없습니다.", 403)
            folder = self._export_folder()
            stored = [e for e in self._sources() if e.kind in kinds]
            if any(e.site is None for e in stored):
                raise output.stop()
            if not stored:
                raise DashboardError("출력할 장부가 없습니다.", 422)
            subjects = [self._export_subject(e) for e in stored]
            locations = []
            workbook = build_workbook([(e, self._stage(e)) for e in stored], self._config, self._codebook,
                                      kinds, locations=locations)
            now = self._clock.now()
            name = f"{prefix}_{now.astimezone(KST):%Y%m%d_%H%M%S}.xlsx"
            record = self._prepare_export(workbook, folder, name, now, subjects, "excel_export", actor_id, source,
                                          stored, lambda: [e for e in self._store.import_entries() if e.kind in kinds],
                                          locations=locations)
            return record, subjects

    def export_followups(self, kind: str = "ALL", query: str = "", due: str = "", due_from: date | None = None,
                         due_to: date | None = None, ledger: str = "tissue", *,
                         actor_id: UUID | None = None, source: ExportAudit | None = None) -> tuple[ExportRecord, list[str]]:
        """화면의 재검 대상 조건 그대로 대상자 목록만 지정 폴더에 저장한다. (기록, 감사 대상들)"""
        with self.output_transaction():
            kinds = self._ledger_kinds(ledger)
            if kind != "ALL" and kind not in kinds:
                raise DashboardError("알 수 없는 검사 종류입니다.", 422)
            query = query.strip()[:SEARCH_MAX]
            if self.persistent and actor_id is None:
                raise DashboardError("출력자를 확인할 수 없습니다.", 403)
            folder = self._export_folder()
            now = self._clock.now()
            today = now.astimezone(KST).date()
            window = self.due_window(due, today, due_from, due_to)
            entries = [e for e in self._sources() if e.kind in kinds]
            if any(e.site is None for e in entries):
                raise output.stop()
            rows = self._followups(entries, kind, query, window, kinds)
            if not rows:
                raise DashboardError("조건에 맞는 재검 대상자가 없습니다.", 422)
            pickup = {"text": "", "level": "normal"}
            labels = {k: self._config.kinds[k]["label"] for k in KINDS}
            start, end = window
            period = "전체 기간" if start is None and end is None else \
                f"{start.isoformat() if start else '처음'} ~ {end.isoformat() if end else '끝'}"
            title = (f"재검 대상자 · {DUE_FILTERS[due]} · {period} · {labels.get(kind, self._config.ledgers[ledger]['label'])}"
                     f" · {len(rows)}명 · 출력 {now.astimezone(KST):%Y-%m-%d %H:%M}")
            locations = []
            workbook = build_followup_workbook(
                [(e, self._alert(e, "FOLLOWUP", today, pickup).text) for e in rows], title, labels, locations=locations)
            name = f"재검대상_{now.astimezone(KST):%Y%m%d_%H%M%S}.xlsx"
            subjects = [self._export_subject(e) for e in rows]
            record = self._prepare_export(workbook, folder, name, now, subjects, "followup_list", actor_id, source,
                                          entries, lambda: [e for e in self._store.import_entries() if e.kind in kinds],
                                          locations=locations, printed=rows, filters=[ledger, kind, query, due, str(due_from),
                                                                 str(due_to), str(today)])
            return record, subjects

    # ---------- 종이 대장 대조 (A15)

    def _paper_window(self, start: date | None, end: date | None) -> tuple[date, date]:
        today = self._today()
        start, end = start or today, end or start or today
        if end < start:
            raise DashboardError("기간의 끝 날짜가 시작 날짜보다 앞입니다.", 422)
        if (end - start).days > DUE_RANGE_MAX_DAYS:
            raise DashboardError("기간은 2년 이내로 지정해 주세요.", 422)
        return start, end

    @staticmethod
    def _paper_entries(entries, form, start, end):
        kinds = {"specimen": {"BIOPSY", "CLO"}, "fobt": {"STOOL"}, "pathology": {"BIOPSY"}}[form]
        return [e for e in entries if e.kind in kinds and start <= e.exam_date <= end]

    def paper_rows(self, form: str, start: date | None = None, end: date | None = None) -> dict:
        """종이 대장과 같은 열 순서의 행. ①은 내시경 1회(조직검사+RUT)를 한 줄로 묶는다. ③은 분변잠혈만.
        날짜는 시행(접수)날짜 기준."""
        if form not in PAPER_FORMS:
            raise DashboardError("알 수 없는 대장입니다.", 422)
        start, end = self._paper_window(start, end)
        summary = ""
        entries = sorted(self._paper_entries(self._sources(), form, start, end),
                         key=lambda e: (e.exam_date, e.created_at, e.chart_no, e.id))
        missing = [e for e in entries if e.site is None]
        if missing:
            # 불완전한 묶음은 한쪽을 N으로 보이게 하거나 일부만 종이 양식에 배치하지 않는다.
            rows = []
        elif form == "specimen":
            # 여러 회차의 조직과 CLO를 임의로 짝짓지 않는다. 단일 쌍만 기존 양식대로 묶는다.
            def group_key(e):
                return e.exam_date, e.chart_no, e.procedure_type

            counts = Counter((group_key(e), e.kind) for e in entries)
            repeated = {key for (key, kind), n in counts.items() if kind in ("BIOPSY", "CLO") and n > 1}
            grouped: dict[tuple, dict] = {}
            for e in entries:
                if e.kind not in ("BIOPSY", "CLO"):
                    continue
                key = group_key(e)
                # 종류가 확인되지 않은 행은 같은 날의 다른 검사와 묶지 않는다.
                separate = not e.procedure_type or key in repeated
                row = grouped.setdefault((*key, e.id if separate else None), {
                    "subject_ref": self._export_subject(e),
                    "exam_date": e.exam_date, "chart_no": e.chart_no, "name": e.patient_name,
                    "display_name": e.display_name, "procedure": e.procedure_type or "종류 미상",
                    "biopsy": None, "rut": None})
                row["biopsy" if e.kind == "BIOPSY" else "rut"] = e
            rows = []
            for row in grouped.values():
                b, r = row["biopsy"], row["rut"]
                row["sources"] = [e for e in (b, r) if e is not None]
                row["biopsy_text"] = "N" if b is None else " · ".join(
                    part for part in ("Y", b.site, f"{b.specimen_count}병" if b.specimen_count else "병 수 미상") if part)
                row["rut_done"] = "Y" if r else "N"
                row["rut_result"] = (r.result_code or "판정 전") if r else ""
                rows.append(row)
        elif form == "fobt":
            rows = [{"subject_ref": self._export_subject(e), "sources": [e],
                     "exam_date": e.exam_date, "chart_no": e.chart_no, "name": e.patient_name,
                     "display_name": e.display_name, "sex": e.sex, "age": e.age, "reported_on": e.reported_on,
                     "result": e.result_code or ""}
                    for e in entries if self._config.kinds[e.kind]["ledger"] == "fobt"]
            meta = self._config.ledgers["fobt"]
            positive_subjects = len({e.chart_no for e in entries if self._config.kinds[e.kind]["ledger"] == "fobt"
                                     and self._config.is_positive(e.kind, e.result_code)})
            summary = f"{meta['positive_label']}자 {positive_subjects}명" if positive_subjects else ""
        else:
            rows = []
            for e in entries:
                if e.kind != "BIOPSY":
                    continue
                sydney = self._codebook.format_sydney(dict(e.sydney)) if e.sydney else ""
                rows.append({
                    "subject_ref": self._export_subject(e), "sources": [e],
                    "exam_date": e.exam_date, "report_ref": e.report_ref, "chart_no": e.chart_no,
                    "name": e.patient_name, "display_name": e.display_name,
                    "sex_age": format_sex_age(e.sex, e.age), "site": e.site, "registered_by": e.registered_by,
                    "entrusted_on": e.entrusted_on, "handed_by": e.handed_by, "received_by": e.received_by,
                    "reported_on": e.reported_on,
                    "result": " ".join(part for part in (e.result_notation, sydney) if part)})
        return {"output_entries": entries, "output_history": self._store.exports(),
                "missing_sources": [(e, self._config.ledger_path(e.kind)) for e in missing],
                "form": form, "title": PAPER_FORMS[form]["title"], "headers": PAPER_FORMS[form]["headers"],
                "rows": rows, "start": start, "end": end, "summary": summary}

    def export_paper(self, form: str, start: date | None = None, end: date | None = None, *,
                     actor_id: UUID | None = None, source: ExportAudit | None = None) -> tuple[ExportRecord, list[str]]:
        """종이 대장과 같은 양식으로 지정 폴더에 저장한다. (기록, 감사 대상들)"""
        with self.output_transaction():
            if self.persistent and actor_id is None:
                raise DashboardError("출력자를 확인할 수 없습니다.", 403)
            folder = self._export_folder()
            data = self.paper_rows(form, start, end)
            if data["missing_sources"]:
                raise output.stop()
            if not data["rows"]:
                raise DashboardError("이 기간에 대조할 기록이 없습니다.", 422)
            now = self._clock.now()
            locations = []
            workbook = build_paper_workbook(form, data["rows"], data["start"], data["end"], now.astimezone(KST),
                                            data["summary"], locations=locations)
            name = (f"{PAPER_FORMS[form]['file_prefix']}_{data['start']:%Y%m%d}-{data['end']:%Y%m%d}"
                    f"_{now.astimezone(KST):%H%M%S}.xlsx")
            subjects = [row["subject_ref"] for row in data["rows"]]
            record = self._prepare_export(workbook, folder, name, now, subjects, "paper_ledger", actor_id, source,
                                          data["output_entries"], lambda: self._paper_entries(
                                              self._store.import_entries(), form, data["start"], data["end"]), locations=locations)
            return record, subjects

    # ---------- 시연 초기화

    def reset(self) -> None:
        """메모리 시연에서만 고정 합성 14건으로 되돌린다. DB 저장소에서는 거부한다."""
        with self._lock:
            if self.persistent:
                raise DashboardError("DB 저장 모드에서는 초기화할 수 없습니다.", 403)
            now = self._clock.now()
            today = now.astimezone(KST).date()
            back = self._calendar.subtract_business_days
            book = self._codebook
            plans = [
                # (종류, 검사종류, 병 수, 검사일, 단계별 추가 값)
                ("BIOPSY", "stomach", 1, today, {}),
                ("BIOPSY", "colon", 3, today, {}),
                ("BIOPSY", "stomach", 1, back(today, 1), {"handed": True}),
                ("BIOPSY", "colon", 2, back(today, 2), {"handed": True}),
                ("BIOPSY", "stomach", 2, back(today, 4), {"handed": True}),
                ("BIOPSY", "colon", 2, back(today, 2), {"result": "TA#2(L), H#1"}),
                ("BIOPSY", "stomach", 1, back(today, 3), {"result": "CAG#1(im)", "sydney": "HP-/Neu+/Mon++/Atr+/IM+"}),
                ("BIOPSY", "stomach", 1, back(today, 3), {"result": "TEST#1"}),
                ("BIOPSY", "colon", 3, today - timedelta(days=200), {"result": "TA#3(L)", "due": today + timedelta(days=20)}),
                ("BIOPSY", "stomach", 1, today - timedelta(days=380), {"result": "CAG#1(im)", "due": today - timedelta(days=10)}),
                ("BIOPSY", "colon", 1, today - timedelta(days=30), {"result": "SS#1", "due": today + timedelta(days=300)}),
                ("BIOPSY", "stomach", 1, today - timedelta(days=14), {"result": "CG#1", "reason": "합성 원장 지시"}),
                ("CLO", "stomach", None, today, {}),
                ("STOOL", None, 1, today - timedelta(days=7), {"short": "-", "reason": "합성 원장 지시"}),
            ]
            seed = []
            for number, (kind, procedure, count, day, extra) in enumerate(plans, start=1):
                created = datetime.combine(day, datetime.min.time(), KST)
                entry = LedgerEntry(
                    id=UUID(int=number), kind=kind, chart_no=f"T-{number:04}", patient_name=f"테스트환자{number}",
                    exam_date=day, created_at=created, updated_at=created, source="SEED", sex="F" if number % 2 else "M",
                    age=40 + number, procedure_type=procedure, specimen_count=count,
                )
                if extra:
                    entry = LedgerEntry(**{**entry.__dict__, "entrusted_on": day, "registered_by": "테스트 접수자",
                                           "handed_by": "테스트 인계자", "received_by": "테스트 수령인"})
                if "result" in extra or "short" in extra:
                    entry = LedgerEntry(**{
                        **entry.__dict__, "report_ref": f"T97{number:05}", "reported_on": day + timedelta(days=1),
                        "findings": book.parse_findings(extra["result"]) if "result" in extra else (),
                        "result_code": extra.get("short", ""), "site": "합성 위치" if "result" in extra else "",
                        "sydney": tuple(book.parse_sydney(extra["sydney"]).items()) if "sydney" in extra else (),
                    })
                if "due" in extra or "reason" in extra:
                    # 합성 지시 예시일 뿐 환자별 주기를 산출하지 않는다.
                    entry = LedgerEntry(**{**entry.__dict__, "decided_at": created + timedelta(days=2),
                                           "followup_due": extra.get("due"),
                                           "no_followup_reason": extra.get("reason", "")})
                seed.append(entry)
            self._store.replace_all(seed)
            with self._preview_lock:
                self._previews.clear()
            if isinstance(self._tasks.store, MemoryTaskStore):
                self._tasks.store.clear()
            self._tasks.run()


def parse_sex_age(value: str) -> tuple[str, str]:
    """'M/65' → ('M', '65'). 빈 값은 ('', ''). 형식이 다르면 추측하지 않고 거부한다."""
    match = SEX_AGE.match(value or "")
    if not match:
        raise DashboardError("성별/나이는 M/65, F/56처럼 입력해 주세요.", 422)
    sex = {"m": "M", "f": "F", "남": "M", "여": "F"}.get((match.group(1) or "").lower(), "")
    return sex, match.group(2) or ""


def form_date(value: str) -> date | None:
    # fromisoformat은 20300115·2030-W03-2도 받으므로 브라우저 date 입력 형식만 허용한다.
    if value and not ISO_DATE.fullmatch(value):
        raise DashboardError("날짜 형식을 확인해 주세요.", 422)
    try:
        return date.fromisoformat(value) if value else None
    except ValueError:
        raise DashboardError("날짜 형식을 확인해 주세요.", 422) from None

