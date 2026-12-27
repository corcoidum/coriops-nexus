"""로컬 PDF를 대조해 세션에 묶인 미리보기로 보관한다. 직원 확정 전에는 업무 자료를 바꾸지 않는다."""

from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta
from hashlib import sha256
import json
from pathlib import Path
import re
import secrets
import subprocess
import sys
from threading import BoundedSemaphore, RLock
from uuid import UUID

import yaml

from app.kernel.auth import Actor
from app.kernel.web import UserError

from .dashboard import LabDashboardService
from .ledger import load_policy
from .model import LabCase


ROOT = Path(__file__).resolve().parents[3]
CONFIG = ROOT / "config/lab_pdf.yaml"


@dataclass(frozen=True, repr=False)
class ParsedResult:
    identity: dict[str, str]
    rows: tuple[tuple[str, str, str], ...]
    qualitative: dict[str, str]
    report_date: date | None
    issues: tuple[str, ...]
    unflagged_count: int


def parse_text(content: str) -> ParsedResult:
    config = yaml.safe_load(CONFIG.read_text(encoding="utf-8"))
    policy = load_policy()
    headers = {alias: key for key, aliases in config["headers"].items() for alias in aliases}
    headers.update({alias: key for key, aliases in config["optional_headers"].items() for alias in aliases})
    # 값·검사 항목은 그대로 두고 알려진 헤더의 구분자만 동일하게 해석한다.
    header = re.compile(r"(?<!\w)((?ai:" + "|".join(map(re.escape, headers)) + r"))(?!\w)")
    headers = {alias.casefold(): field for alias, field in headers.items()}
    names = {name.casefold(): name for name in (*policy.item_names, *policy.qualitative_names)}
    names.update({code.casefold(): name for code, name in config["insurance_codes"].items()})
    identity: dict[str, str] = {}
    rows, qualitative, issues, seen = [], {}, [], set()
    unflagged_count = 0
    for raw in content.splitlines():
        line = " ".join(raw.split())
        if not line:
            continue
        match = re.fullmatch(r"([A-Za-z][A-Za-z0-9_-]*)\s*:?\s+(.+)", line)
        name = names.get(match[1].casefold()) if match else None
        # 등록 항목 끝의 판정만 아래에서 검증한다. 다른 열·머리글에 섞인 독립 H/L은 추측하지 않는다.
        tokens = line.replace(":", " ").replace("：", " ").split()
        if {"H", "L"}.intersection(tokens[:-1] if name else tokens):
            issues.append("배치를 해석할 수 없는 H/L 항목이 있습니다.")
        label = header.search(line)
        if label:
            body = line[label.end():].lstrip()
            if (label.start() or not body.startswith((":", "：")) or not body[1:].strip()
                    or header.search(body)):
                issues.append("식별정보 머리글과 값의 배치를 확인해 주세요.")
                continue
            field = headers[label[1].casefold()]
            value = body[1:].strip()
            if field in identity and identity[field] != value:
                issues.append("서로 다른 식별정보가 함께 있습니다.")
            identity[field] = value
            continue
        if not match:
            continue
        key, body = match.groups()
        if not name:
            if re.match(r"(?:[<>≤≥]?[+-]?[0-9.]|Neg\b|Pos\b)", body) or re.fullmatch(r"D\d+", key):
                issues.append("미등록 또는 해석 불가 항목이 있습니다.")
            continue
        if name in seen:
            issues.append("같은 검사 항목이 중복되어 있습니다.")
            continue
        seen.add(name)
        if name in policy.qualitative_names:
            result = next((v for v in policy.qualitative_values if v.lower() == body.lower()), None)
            if result is None:
                issues.append("정성 결과의 표기를 확인해 주세요.")
            else:
                qualitative[name] = result
            continue
        # 항목·값·선택 단위·선택 H/L이 한 줄인 배치만 받는다. 범위나 다중 열은 추측하지 않는다.
        value = re.fullmatch(r"([<>≤≥]?[+-]?(?:\d+(?:\.\d*)?|\.\d+))"
                             r"(?:\s+(?![HL]$)[A-Za-z%µμ/\^*0-9.]+)?(?:\s+([HL]))?", body)
        if value is None:
            issues.append("항목의 값·단위·판정 배치를 확인해 주세요.")
        elif value[2]:
            rows.append((name, value[1], value[2]))
        else:
            unflagged_count += 1
    for field in config["headers"]:
        if not identity.get(field):
            issues.append("필수 식별정보 또는 날짜를 찾지 못했습니다.")
    report_date = None
    try:
        if identity.get("report_date"):
            report_date = date.fromisoformat(identity["report_date"].replace(".", "-"))
        if identity.get("received_date"):
            date.fromisoformat(identity["received_date"].replace(".", "-"))
    except ValueError:
        issues.append("날짜 표기를 확인해 주세요.")
    if not seen:
        issues.append("읽을 수 있는 검사 항목이 없습니다.")
    return ParsedResult(identity, tuple(rows), qualitative, report_date, tuple(dict.fromkeys(issues)), unflagged_count)


def extract_pdf(data: bytes, limits: dict) -> str:
    if len(data) > limits["maximum_upload_bytes"]:
        raise UserError("PDF 허용 크기를 초과했습니다.", 413)
    if not data.startswith(b"%PDF-"):
        raise UserError("PDF 파일 형식을 확인해 주세요.", 422)
    try:
        # 서버를 어느 폴더에서 띄워도 같은 app 패키지를 찾도록 실행 위치를 저장소 루트로 고정한다.
        result = subprocess.run([sys.executable, "-m", "app.modules.screening_lab.pdf_worker"], input=data,
                                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, cwd=ROOT,
                                timeout=limits["timeout_seconds"], check=False)
        if result.returncode != 0:
            raise ValueError()
        return json.loads(result.stdout)["text"]
    except (subprocess.TimeoutExpired, ValueError, KeyError, OSError):
        raise UserError("PDF를 안전하게 읽지 못했습니다. 암호·스캔·페이지 수·배치를 확인하거나 직접 입력해 주세요.", 422) from None


# 확정 응답을 놓친 직원도 같은 안내를 본다. 소유자를 확인하지 못한 토큰의 회차나 저장 여부는 알리지 않는다.
RECHECK = ("앞서 확정을 눌렀다면 저장됐을 수 있으니 다시 제출하지 말고 혈액 장부에서 같은 회차를 재조회하세요. "
           "결과 대기로 남아 있을 때만 원본을 대조해 새로 올리세요.")


@dataclass(frozen=True, repr=False)
class Preview:
    case_id: UUID
    version: int
    owner: str
    expires_at: datetime
    parsed: ParsedResult
    issues: tuple[str, ...]


class PdfAssist:
    def __init__(self, lab: LabDashboardService):
        self.lab = lab
        self.limits = yaml.safe_load(CONFIG.read_text(encoding="utf-8"))["limits"]
        self._previews: dict[str, Preview] = {}
        self._lock = RLock()
        self._confirming: set[str] = set()
        self._extract_slot = BoundedSemaphore(self.limits["maximum_parallel_extractions"])

    @staticmethod
    def _owner(actor: Actor) -> str:
        return sha256(f"{actor.staff_id}:{actor.csrf_token}".encode()).hexdigest()

    def _issues(self, case: LabCase, parsed: ParsedResult) -> tuple[str, ...]:
        issues = list(parsed.issues)
        identity = parsed.identity
        record = case.record
        if identity.get("chart_no") != record.chart_no or identity.get("patient_name") != record.patient_name:
            issues.append("선택한 환자와 PDF 식별정보가 일치하지 않습니다.")
        if identity.get("received_date", "").replace(".", "-") != record.received_date.isoformat():
            issues.append("원의뢰의 원내 접수일이 불명확하거나 일치하지 않습니다. 원본 날짜를 고치지 말고 원의뢰를 대조한 뒤 수기로 입력하세요.")
        if case.record.received:
            issues.append("이미 결과가 입력된 접수입니다.")
        else:
            try:
                self.lab.validate_result(case, identity.get("report_ref", ""), parsed.report_date)
            except UserError as error:
                issues.append(error.message)
        if "intake_id" in identity and identity["intake_id"] != str(case.id):
            issues.append("원의뢰 회차가 일치하지 않습니다.")
        if "exam_kinds" in identity and sorted(k.strip() for k in identity["exam_kinds"].split(",")) != sorted(record.exam_kinds):
            issues.append("접수 분류가 일치하지 않습니다.")
        if set(parsed.qualitative) - set(self.lab.required_qualitative(record.exam_kinds)):
            issues.append("분류 외 간염 결과는 회차와 추가 의뢰를 대조한 후 수기 입력해 주세요.")
        if not set(self.lab.required_qualitative(record.exam_kinds)) <= set(parsed.qualitative):
            issues.append("접수 분류에 해당하는 간염 결과가 빠져 있습니다.")
        return tuple(dict.fromkeys(issues))

    def create(self, actor: Actor, case_id: UUID, data: bytes) -> str:
        case = self.lab.case(case_id)
        if not self._extract_slot.acquire(blocking=False):
            raise UserError("다른 PDF를 처리 중입니다. 잠시 후 다시 시도해 주세요.", 429)
        try:
            parsed = parse_text(extract_pdf(data, self.limits))
        finally:
            self._extract_slot.release()
        issues = self._issues(case, parsed)
        now = self.lab.now()
        with self._lock:
            self._previews = {key: preview for key, preview in self._previews.items() if preview.expires_at > now}
            if len(self._previews) >= self.limits["maximum_previews"]:
                raise UserError("미리보기가 많습니다. 이전 확인을 마치고 다시 시도해 주세요.", 429)
            token = secrets.token_urlsafe(32)
            self._previews[token] = Preview(case_id, case.version, self._owner(actor),
                now + timedelta(minutes=self.limits["preview_minutes"]), parsed, issues)
            return token

    @contextmanager
    def issuing(self, actor: Actor, case_id: UUID, data: bytes):
        """발급 중 감사 실패·취소 시 이번 토큰만 없앤다. 기존 확정 재시도 토큰은 유지한다."""
        token = self.create(actor, case_id, data)
        try:
            yield token
        except BaseException:
            with self._lock:
                self._previews.pop(token, None)
            raise

    def _owned(self, token: str, actor: Actor) -> Preview:
        # 호출자가 공용 잠금 안에서 소유자·유효 시간과 예약 상태만 대조한다.
        preview = self._previews.get(token)
        if preview is None or preview.owner != self._owner(actor):
            raise UserError("이 로그인에서 미리보기를 확인할 수 없습니다. " + RECHECK, 404)
        if preview.expires_at <= self.lab.now():
            self._previews.pop(token)
            raise UserError("미리보기 시간이 지났습니다. " + RECHECK, 410)
        return preview

    def _checked(self, preview: Preview) -> Preview:
        case = self.lab.case(preview.case_id)
        issues = preview.issues or self._issues(case, preview.parsed)
        if case.version != preview.version:
            issues = (*issues, "미리보기 이후 접수가 바뀌었습니다. " + RECHECK)
        return replace(preview, issues=issues)

    def get(self, token: str, actor: Actor) -> Preview:
        with self._lock:
            preview = self._owned(token, actor)
        return self._checked(preview)

    @contextmanager
    def confirmed(self, token: str, actor: Actor, confirmed: bool, no_flagged: bool):
        with self._lock:
            preview = self._owned(token, actor)
            if token in self._confirming:
                raise UserError("이미 확정 처리 중입니다. 저장 여부를 다시 확인해 주세요.", 409)
            self._confirming.add(token)
        # 다른 회차의 선점·오류 복귀를 막지 않도록 DB 조회와 감사 커밋은 잠금 밖에서 한다.
        try:
            preview = self._checked(preview)
            if preview.issues:
                changed = self.lab.case(preview.case_id).version != preview.version
                raise UserError("저장할 수 없습니다. 원의뢰와 접수일·분류·회차·번호를 다시 대조해 주세요."
                                + (" " + RECHECK if changed else ""), 422)
            if not confirmed or (not preview.parsed.rows and not no_flagged):
                raise UserError("원본 대조와 H/L 표시 없음 여부를 확인해 주세요.", 422)
            yield preview
            with self._lock:
                self._previews.pop(token, None)
        finally:
            with self._lock:
                self._confirming.discard(token)
