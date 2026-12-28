"""기존 엑셀 장부(Biopsy·CLO·Stool) 읽기와 지정 폴더 출력.

- 업로드 파일은 메모리에서만 읽고 디스크에 저장하지 않는다.
- 오류 보고에는 시트·행 번호·열 이름만 담고 셀 값을 담지 않는다.
- 비고 등 무시 열은 저장·표시하지 않는다(값 대신 헤더 이름만 보고).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime
from io import BytesIO
from itertools import chain
from pathlib import Path
import re
import unicodedata
import zipfile
from xml.etree.ElementTree import ParseError

from openpyxl import Workbook, load_workbook
from openpyxl.cell.cell import ILLEGAL_CHARACTERS_RE
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter
from openpyxl.worksheet.page import PageMargins
from openpyxl.worksheet.pagebreak import Break
import yaml

from .ledger_model import KINDS, KST, LedgerEntry
from .result_notation import NotationError, ResultCodeBook


DEFAULT_CONFIG = Path(__file__).resolve().parents[3] / "config" / "ledger_app.yaml"
CHART_NO = re.compile(r"^[0-9A-Za-z-]{1,20}$")
REPORT_REF = re.compile(r"^[0-9A-Za-z-]{4,20}$")
DATE_FORMATS = ("%Y.%m.%d", "%Y-%m-%d", "%Y/%m/%d", "%Y%m%d")
FIELD_LABELS = {
    "exam_date": "검사일", "report_ref": "접수번호", "chart_no": "차트번호", "patient_name": "수진자명",
    "age": "나이", "sex": "성별", "entrusted_on": "위탁일", "registered_by": "접수인",
    "procedure_type": "검사종류", "site": "검사위치", "specimen_count": "검체수량", "handed_by": "인계인",
    "received_by": "인수인", "reported_on": "결과보고일", "result": "결과", "sydney": "특이소견",
}
ISSUE_LABELS = {
    "REQUIRED_MISSING": "필수 값 없음(가져오지 않음)",
    "INVALID_DATE": "날짜 형식 오류(원본 확인 필요)",
    "INVALID_VALUE": "형식 오류(원본 확인 필요)",
    "INVALID_REQUIRED": "필수 값 형식 오류(가져오지 않음)",
    "NAME_MISMATCH": "같은 차트번호에 다른 이름(가져오지 않음)",
    "IDENTITY_MISMATCH": "접수번호는 같지만 환자·검사 정보가 다름(가져오지 않음)",
    "MISSING_HEADER": "첫 행에 필수 열 없음(시트 전체 건너뜀)",
    "UNASSIGNED_SHEET": "장부 또는 머리글 위치 불명 · 원본은 그대로 보존하세요. 별도 사본에서만 시트 종류와 첫 행 머리글을 바로잡고 다시 대조하세요.",
    "HEADER_VARIANT": "등록되지 않은 열 표기 · 원본은 그대로 보존하세요. 별도 사본에서만 첫 행 머리글을 등록된 표기로 바로잡고 다시 대조하세요.",
    "TOO_MANY_ROWS": "행 수 초과(시트 전체 건너뜀)",
    "UNNAMED_COLUMN": "머리글 없는 열에 값이 있음 · 원본 확인 필요",
    "REVIEW_SYDNEY": "위내시경 Sydney 표기 외 특이소견은 원본 수동 확인 필요",
    "WRONG_RESULT_HEADER": "선택한 장부의 결과 열이 아님 · 원본의 첫 행을 확인하세요",
    "DUPLICATE_REVIEW": "같은 키의 모든 행 대조 보류 · 원본과 정정본 확인 필요",
    "REVIEW_RESULT": "결과·특이소견 표기 확인 필요",
    "OUTSIDE": "검사일이 선택 기간 밖임",
    "UNREADABLE_CELL": "수식 또는 읽을 수 없는 값 · 원본은 그대로 보존하세요. 별도 사본에서만 해당 오류 셀을 확인하고 바로잡은 뒤 다시 대조하세요.",
    "DUPLICATE_HEADER": "같은 항목의 열이 여러 개임",
    "OTHER_LEDGER": "선택한 장부와 열 구성이 다름 · 원본의 첫 행을 확인하세요",
    "INCOMPLETE_HEADER": "대조할 열 없음",
    "AMBIGUOUS": "DB 후보가 여러 개이거나 이미 대조·보류된 건 · 원본 확인 필요",
    "MIXED_IDENTITY": "번호 또는 검사종류가 비어 별도 회차인지 불명확함",
    "PENDING_CORRECTION": "정정·취소 미결 · 원접수와 대조 필요",
}


class WorkbookError(ValueError):
    """사용자에게 보여줄 수 있는 파일 단위 오류. 셀 값을 담지 않는다."""


@dataclass(frozen=True)
class LedgerAppConfig:
    kinds: dict[str, dict]
    fields: dict[str, tuple[str, ...]]
    required_fields: tuple[str, ...]
    ignored_headers: frozenset[str]
    procedure_types: dict[str, str]
    sexes: dict[str, str]
    short_result_pattern: re.Pattern
    max_rows_per_sheet: int
    manual_writes: dict[str, int]
    maximum_confirmations: int
    confirmation_lock_ms: int
    export: dict
    ledgers: dict[str, dict]

    @classmethod
    def load(cls, path: Path | None = None) -> LedgerAppConfig:
        with open(path or DEFAULT_CONFIG, encoding="utf-8") as source:
            raw = yaml.safe_load(source)
        if set(raw["kinds"]) != set(KINDS) or any(meta["ledger"] not in raw["ledgers"] for meta in raw["kinds"].values()):
            raise ValueError("INVALID_LEDGER_APP_CONFIG")
        for name, meta in raw["ledgers"].items():
            if set(meta.get("export_headers") or ()) - set(EXPORT_COLUMNS):
                raise ValueError(f"INVALID_EXPORT_HEADERS:{name}")
        for key in ("maximum_in_flight", "preparation_wait_ms", "publication_wait_ms"):
            value = raw["export"][key]
            if type(value) is not int or value <= 0:
                raise ValueError("INVALID_EXPORT_LIMIT")
        writes = raw["manual_writes"]
        if any(type(writes[k]) is not int or writes[k] <= 0 for k in ("maximum_in_flight", "lock_ms", "request_ms")):
            raise ValueError("INVALID_MANUAL_WRITES")
        confirmations = raw["import_confirmations"]
        capacity, timeout = int(confirmations["maximum_in_flight"]), int(confirmations["lock_timeout_ms"])
        if min(capacity, timeout) <= 0:
            raise ValueError("INVALID_IMPORT_CONFIRMATIONS")
        return cls(
            manual_writes=writes, maximum_confirmations=capacity, confirmation_lock_ms=timeout,
            kinds=raw["kinds"], fields={k: tuple(v) for k, v in raw["fields"].items()},
            required_fields=tuple(raw["required_fields"]), ignored_headers=frozenset(raw["ignored_headers"]),
            procedure_types=raw["procedure_types"], sexes=raw["sexes"],
            short_result_pattern=re.compile(raw["short_result_pattern"]),
            max_rows_per_sheet=int(raw["max_rows_per_sheet"]), export=raw["export"],
            ledgers={name: {**meta, "positive_re": re.compile(meta["positive_pattern"], re.IGNORECASE)
                            if meta.get("positive_pattern") else None}
                     for name, meta in raw["ledgers"].items()},
        )

    def ledger_kinds(self, ledger: str) -> tuple[str, ...]:
        """그 장부 화면에 보이는 검사 종류(KINDS 순서)."""
        return tuple(kind for kind in KINDS if self.kinds[kind]["ledger"] == ledger)

    def ledger_path(self, kind: str) -> str:
        return self.ledgers[self.kinds[kind]["ledger"]]["path"]

    def kind_ledger(self, kind: str) -> dict:
        return self.ledgers[self.kinds[kind]["ledger"]]

    def has_followup(self, kind: str) -> bool:
        """그 종류의 원장 지시에 재검 날짜가 있는지. 분변잠혈은 없다(A23)."""
        return self.kind_ledger(kind).get("followup", True)

    def is_positive(self, kind: str, result_code: str) -> bool:
        """직원이 적은 결과가 결과지의 양성 표기인지. 표기만 보고, 수치·임상 의미는 판단하지 않는다."""
        pattern = self.kind_ledger(kind)["positive_re"]
        return bool(pattern and result_code and pattern.search(result_code))

    @property
    def handoff_kinds(self) -> frozenset[str]:
        return frozenset(kind for kind, meta in self.kinds.items() if meta["handoff"])

    @property
    def review_kinds(self) -> frozenset[str]:
        """결과 뒤 원장 지시(확인) 단계가 있는 종류. CLO는 없다(A27)."""
        return frozenset(kind for kind in KINDS if self.kind_ledger(kind).get("doctor_review", True))

    def header_to_field(self) -> dict[str, str]:
        return {alias: name for name, aliases in self.fields.items() for alias in aliases}


@dataclass(frozen=True)
class Issue:
    sheet: str
    row: int  # 0 = 시트 전체
    code: str
    column: str = ""

    @property
    def label(self) -> str:
        return ISSUE_LABELS.get(self.code, self.code)


@dataclass
class RowDraft:
    """엑셀 1행을 정규화한 값. 저장 전 미리보기·대조에만 쓴다."""

    kind: str
    sheet: str
    row: int
    chart_no: str
    patient_name: str
    exam_date: date
    sex: str | None = None
    age: int | None = None
    procedure_type: str | None = None
    specimen_count: int | None = None
    site: str = ""
    report_ref: str = ""
    registered_by: str = ""
    handed_by: str = ""
    received_by: str = ""
    entrusted_on: date | None = None
    reported_on: date | None = None
    findings: tuple = ()
    sydney: dict = field(default_factory=dict)
    result_code: str = ""
    review_codes: list[str] = field(default_factory=list)

    @property
    def result_notation(self) -> str:
        return ", ".join(f.display() for f in self.findings) if self.findings else self.result_code

    @property
    def key(self) -> tuple:
        return (self.kind, self.report_ref) if self.report_ref else (
            self.kind, self.chart_no, self.exam_date, self.procedure_type)

    def normalized(self) -> tuple:
        """가져오기 digest용. 행 위치·시트 이름은 넣지 않는다."""
        return (self.kind, self.chart_no, self.exam_date.isoformat(), self.report_ref, self.procedure_type,
                self.specimen_count, self.reported_on and self.reported_on.isoformat(), self.result_notation,
                tuple(sorted(self.sydney.items())))


@dataclass
class SheetResult:
    kind: str
    sheet: str
    rows: list[RowDraft] = field(default_factory=list)
    uncertain_rows: set[tuple] = field(default_factory=set, repr=False)
    excluded_refs: set[str] = field(default_factory=set, repr=False)
    ignored_headers: list[str] = field(default_factory=list)
    unknown_headers: list[str] = field(default_factory=list)
    skipped: bool = False


@dataclass
class ParsedWorkbook:
    sheets: list[SheetResult]
    issues: list[Issue]
    other_sheets: list[str]


# ---------- 값 변환

def _text(value) -> str:
    if value is None:
        return ""
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    return ILLEGAL_CHARACTERS_RE.sub("", str(value)).strip()


def _date(value) -> date | None:
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    text = _text(value).rstrip(".")
    # strptime은 구분자 없는 7자리도 임의로 월·일로 나누므로 모든 읽기 경로에서 추정하지 않는다.
    if text.isdigit() and len(text) != 8:
        raise ValueError
    for fmt in DATE_FORMATS:
        try:
            return datetime.strptime(text, fmt).date()
        except ValueError:
            continue
    raise ValueError


def _int(value, low: int, high: int) -> int | None:
    text = _text(value)
    if not text:
        return None
    number = int(text)
    if not low <= number <= high:
        raise ValueError
    return number


def _header_key(value: str) -> str:
    """충돌 탐지 전용. 실제 열 배정에는 등록된 별칭만 사용한다."""
    # 분해된 한글 사이의 공백·제어 문자·결합 표식을 먼저 걷어 낸 뒤 한글과 전각을 정규화한다.
    visible = "".join(ch for ch in value if not ch.isspace()
                      and unicodedata.category(ch) not in {"Cf", "Mn", "Me"}
                      and ch not in "\u115f\u1160\u3164\uffa0")  # 한글 채움 문자
    return unicodedata.normalize("NFKC", visible).casefold()


class LedgerReader:
    def __init__(self, config: LedgerAppConfig, codebook: ResultCodeBook):
        self.config = config
        self.codebook = codebook
        self._risk_fields = {_header_key(k): v for k, v in config.header_to_field().items()}

    def read(self, data: bytes, today: date, kind: str | None = None, *,
             period: tuple[date, date] | None = None) -> ParsedWorkbook:
        """월별 시트에는 지정한 종류를 적용하되 명시된 장부나 전용 열과 충돌하면 보류한다.
        기간 대조는 다른 장부로 명시된 시트를 빼고, 필수 열이 없는 시트도 오류로 보고한다."""
        try:
            workbook = load_workbook(BytesIO(data), read_only=True, data_only=False)
        except (zipfile.BadZipFile, KeyError, OSError, ValueError, TypeError, ParseError, EOFError):
            raise WorkbookError("엑셀(.xlsx) 파일을 읽을 수 없습니다. 암호가 걸려 있으면 해제한 사본을 올려 주세요.") from None
        sheet_kinds = {name.casefold(): kind for kind, meta in self.config.kinds.items() for name in meta["sheet_names"]}
        result = ParsedWorkbook(sheets=[], issues=[], other_sheets=[])
        try:
            for number, worksheet in enumerate(workbook.worksheets, start=1):
                # 시트명은 종류 판별에만 쓴다. 원문을 화면·오류·가져오기 이력으로 넘기지 않는다.
                label = f"시트 {number}"
                named_kind = sheet_kinds.get(worksheet.title.strip().casefold())
                if period and named_kind and named_kind != kind:
                    result.other_sheets.append(label)
                    continue
                sheet_kind = kind or named_kind
                sheet = self._read_sheet(
                    worksheet, label, sheet_kind or "", today, result.issues,
                    optional=kind is not None and not period, period=period, named_kind=named_kind)
                if sheet is None:
                    result.other_sheets.append(label)
                    continue
                result.sheets.append(sheet)
        except (zipfile.BadZipFile, KeyError, OSError, ValueError, TypeError, ParseError, EOFError, IndexError):
            raise WorkbookError("시트 형식을 읽을 수 없습니다. 엑셀 파일을 확인해 주세요.") from None
        finally:
            workbook.close()
        if period and not result.sheets:
            raise WorkbookError("선택한 장부와 일치하는 시트가 없습니다. 장부와 파일을 확인해 주세요.")
        if not any(s.kind for s in result.sheets):
            if kind:
                raise WorkbookError("필수 열(검사일·차트번호·수진자명)이 있는 시트를 찾지 못했습니다. 첫 줄의 열 이름을 확인해 주세요.")
            raise WorkbookError("Biopsy·CLO·Stool 시트를 찾지 못했습니다. 시트 이름을 확인하거나 장부 종류를 골라 주세요.")
        self._check_names_in_file(result)
        return result

    def _check_summary(self, sheet, header, rows, issues) -> SheetResult | None:
        """제목·빈 행 뒤에 업무 표가 있으면 자동으로 옮겨 읽지 않고 파일 전체를 보류한다."""
        date_summary = False
        for position, values in enumerate(chain([header], ([c.value for c in row] for row in rows)), 1):
            if position - 1 > self.config.max_rows_per_sheet:
                issues.append(Issue(sheet.sheet, 0, "TOO_MANY_ROWS"))
                break
            content = [value for value in values if _text(value)]
            if not content:
                continue
            fields = {self._risk_fields.get(_header_key(_text(value))) for value in content}
            if fields == {"exam_date"}:
                date_summary = True
                continue
            if fields == {None}:
                if len(content) == 1:
                    continue
                if date_summary:
                    try:
                        if all(_date(value) for value in content):
                            continue
                    except ValueError:
                        pass
            issues.append(Issue(sheet.sheet, position, "UNASSIGNED_SHEET"))
            break
        else:
            return None
        sheet.skipped = True
        return sheet

    def _read_sheet(self, worksheet, label: str, kind: str, today: date, issues: list[Issue],
                    optional: bool = False, period: tuple[date, date] | None = None,
                    named_kind: str | None = None) -> SheetResult | None:
        sheet = SheetResult(kind=kind, sheet=label)
        # 작성 도구가 누락·축소한 시트 범위 때문에 실제 행을 놓치지 않는다.
        worksheet.reset_dimensions()
        rows = worksheet.iter_rows()
        header = [_text(cell.value) for cell in next(rows, ())]
        mapping = self.config.header_to_field()
        columns: dict[int, str] = {}
        seen: set[str] = set()
        warnings = []
        for index, name in enumerate(header):
            if not name:
                continue
            risk = self._risk_fields.get(_header_key(name))
            if risk:
                if risk in seen:
                    warnings.append(Issue(label, 0, "DUPLICATE_HEADER", FIELD_LABELS[risk]))
                seen.add(risk)
                if name not in mapping:
                    warnings.append(Issue(label, 0, "HEADER_VARIANT", f"{get_column_letter(index + 1)}열"))
            if name in self.config.ignored_headers:
                sheet.ignored_headers.append(name)
            elif name in mapping:
                columns[index] = mapping[name]
            else:
                sheet.unknown_headers.append(f"{get_column_letter(index + 1)}열")
        present = set(columns.values())
        missing = [FIELD_LABELS[f] for f in self.config.required_fields if f not in present]
        # 이름이 불명확한 탭도 장부 단서나 밀린 머리글이 있으면 요약으로 버리지 않는다.
        if not kind or (optional and not named_kind and missing and not seen - {"exam_date"}):
            return self._check_summary(sheet, header, rows, issues)
        tissue_fields = {"procedure_type", "site", "specimen_count", "sydney"}
        result_owners = {"조직검사결과": "BIOPSY", "CLO결과": "CLO"}
        keys = {_header_key(name) for name in header}
        owners = {owner for title, owner in result_owners.items() if _header_key(title) in keys}
        if ((named_kind and named_kind != kind)
                or (kind != "BIOPSY" and seen & tissue_fields)
                or (period and kind == "CLO" and seen - {*self.config.required_fields, "sex", "result"})):
            warnings.append(Issue(label, 0, "OTHER_LEDGER"))
        elif owners - {kind}:
            warnings.append(Issue(label, 0, "WRONG_RESULT_HEADER", "결과"))
        elif not named_kind and not owners and not seen & tissue_fields:
            # 날짜·차트·이름·일반 결과만으로는 종류를 확인할 수 없다.
            warnings.append(Issue(label, 0, "UNASSIGNED_SHEET"))
        warnings.extend(Issue(label, 0, "MISSING_HEADER", column) for column in missing)
        if warnings:
            # 등록 장부도 월별 탭과 마찬가지로 밀린 머리글의 위치만 알린다.
            if missing:
                for number, row in enumerate(rows, 2):
                    if number > self.config.max_rows_per_sheet + 1:
                        break
                    fields = {self._risk_fields.get(_header_key(_text(cell.value))) for cell in row}
                    if len(fields - {None}) >= 2:
                        warnings.append(Issue(label, number, "UNASSIGNED_SHEET"))
                        break
            issues.extend(warnings)
            sheet.skipped = True
            return sheet
        if period:
            expected = ("sex", "result") if kind == "CLO" else (
                "age", "sex", "procedure_type", "report_ref", "specimen_count", "site", "entrusted_on", "registered_by",
                "handed_by", "received_by", "reported_on", "result", "sydney")
            issues.extend(Issue(sheet.sheet, 0, "INCOMPLETE_HEADER", FIELD_LABELS[f])
                          for f in expected if f not in present)
        for row_no, values in enumerate(rows, start=2):
            if row_no - 1 > self.config.max_rows_per_sheet:
                issues.append(Issue(sheet.sheet, 0, "TOO_MANY_ROWS"))
                sheet.rows.clear()
                sheet.skipped = True
                return sheet
            # 머리글보다 긴 행과 중간의 빈 머리글을 모두 검사한다. 값 자체는 남기지 않는다.
            for index, cell in enumerate(values):
                if (index >= len(header) or not header[index]) and _text(cell.value):
                    issues.append(Issue(sheet.sheet, row_no, "UNNAMED_COLUMN", f"{get_column_letter(index + 1)}열"))
            mapped = {name: values[i] for i, name in columns.items() if i < len(values)}
            # 수식·오류는 계산하거나 문자열로 해석하지 않는다. 다른 셀의 번호만 독립적으로 확인한다.
            cells = {name: cell.value for name, cell in mapped.items()
                     if cell.data_type not in ("f", "e")
                     and (name != "report_ref" or cell.data_type in ("s", "inlineStr", "n"))}
            unreadable = len(cells) != len(mapped)
            if not unreadable and not any(_text(value) for value in cells.values()):
                continue
            try:
                exam_date = _date(cells.get("exam_date"))
            except ValueError:
                exam_date = None
                issues.append(Issue(sheet.sheet, row_no, "INVALID_REQUIRED", FIELD_LABELS["exam_date"]))
            if period and exam_date and not period[0] <= exam_date <= period[1]:
                issues.append(Issue(sheet.sheet, row_no, "OUTSIDE", FIELD_LABELS["exam_date"]))
                continue
            if unreadable:
                # 한 행의 오류는 한 번만 센다. 원문 머리글·수식 대신 등록된 항목명만 표시한다.
                fields = ", ".join(FIELD_LABELS[name] for name in mapped if name not in cells and name in FIELD_LABELS)
                issues.append(Issue(sheet.sheet, row_no, "UNREADABLE_CELL", fields))
                draft = None
            elif not exam_date and _text(cells.get("exam_date")):
                draft = None
            else:
                draft = self._row(sheet, row_no, cells, exam_date, today, issues, period=period)
            if draft is None:
                # 제외된 행은 연결하지 않는다. 읽힌 유효 번호로 같은 장부의 원행만 보류한다.
                ref = _text(cells.get("report_ref"))
                if REPORT_REF.fullmatch(ref):
                    sheet.excluded_refs.add(ref)
                elif exam_date and CHART_NO.fullmatch(_text(cells.get("chart_no"))):
                    # 다른 필수값 오류로 제외된 실제 무번호도 후보를 보존한다. 원회차를 배정하지 않는다.
                    procedure = _text(cells.get("procedure_type")).casefold()
                    labels = {label: code for code, label in self.config.procedure_types.items()}
                    kind_hint = procedure if procedure in self.config.procedure_types else labels.get(procedure)
                    sheet.uncertain_rows.add((_text(cells["chart_no"]), exam_date, kind_hint))
                continue
            if period and (draft.review_codes or any(not f.registered for f in draft.findings)):
                issues.append(Issue(sheet.sheet, row_no, "REVIEW_RESULT"))
            # 첫 행도 채택하지 않고 모든 시트를 모은 뒤 회차를 대조한다.
            sheet.rows.append(draft)
        return sheet

    def _row(self, source: SheetResult, row_no, cells, exam_date, today, issues, *,
             period: tuple[date, date] | None) -> RowDraft | None:
        kind, sheet = source.kind, source.sheet

        def bad(field_name: str, code: str = "INVALID_VALUE"):
            issues.append(Issue(sheet, row_no, code, FIELD_LABELS[field_name]))

        # 필수 값
        chart_no = _text(cells.get("chart_no"))
        name = _text(cells.get("patient_name"))
        for field_name, value in (("chart_no", chart_no), ("patient_name", name), ("exam_date", exam_date)):
            if not value:
                bad(field_name, "REQUIRED_MISSING")
                return None
        if not CHART_NO.match(chart_no):
            bad("chart_no", "INVALID_REQUIRED")
            return None
        if len(name) > 30:
            bad("patient_name", "INVALID_REQUIRED")
            return None
        draft = RowDraft(kind=kind, sheet=sheet, row=row_no, chart_no=chart_no, patient_name=name, exam_date=exam_date)

        # 형식 오류와 정상 공란을 구분한다. 오류 날짜에 과거 장부 기본값을 채우지 않는다.
        invalid_date = False
        for field_name in ("entrusted_on", "reported_on"):
            try:
                setattr(draft, field_name, _date(cells.get(field_name)))
            except ValueError:
                bad(field_name, "INVALID_DATE")
                invalid_date = True
        try:
            draft.age = _int(cells.get("age"), 0, 130)
        except ValueError:
            bad("age")
        try:
            draft.specimen_count = _int(cells.get("specimen_count"), 1, 99)
        except ValueError:
            bad("specimen_count")
        sex = _text(cells.get("sex"))
        if sex:
            draft.sex = self.config.sexes.get(sex.upper()) or self.config.sexes.get(sex)
            if draft.sex is None:
                bad("sex")
        procedure = _text(cells.get("procedure_type")).casefold()
        if procedure:
            labels = {label: code for code, label in self.config.procedure_types.items()}
            draft.procedure_type = procedure if procedure in self.config.procedure_types else labels.get(procedure)
            if draft.procedure_type is None:
                bad("procedure_type")
        if kind == "CLO" and draft.procedure_type is None:
            draft.procedure_type = "stomach"
        ref = _text(cells.get("report_ref"))
        if ref and not REPORT_REF.fullmatch(ref):
            bad("report_ref")
            return None
        else:
            draft.report_ref = ref
        for field_name, limit in (("site", 80), ("registered_by", 20), ("handed_by", 20), ("received_by", 20)):
            value = _text(cells.get(field_name))
            if len(value) > limit:
                bad(field_name)
            else:
                setattr(draft, field_name, value)

        # 결과: 조직검사는 등록 코드 표기, CLO·Stool은 짧은 판정만(A11). 문장은 저장하지 않는다.
        result = _text(cells.get("result"))
        if result:
            if self.config.kinds[kind]["result_format"] == "codes":
                try:
                    draft.findings = self.codebook.parse_findings(result)
                except NotationError:
                    draft.review_codes.append("RESULT_UNPARSED")
            elif self.config.short_result_pattern.match(result):
                draft.result_code = result
            else:
                draft.review_codes.append("RESULT_UNPARSED")
        elif draft.reported_on:
            draft.review_codes.append("RESULT_UNPARSED")
        sydney = _text(cells.get("sydney"))
        if sydney and draft.procedure_type == "stomach":
            try:
                draft.sydney = self.codebook.parse_sydney(sydney)
            except NotationError:
                draft.review_codes.append("SYDNEY_UNPARSED")
        elif period and sydney:
            bad("sydney", "REVIEW_SYDNEY")

        # 기간 대조는 원본의 빈 위탁일·회신일을 가져오기 규칙으로 채우지 않는다.
        if period or invalid_date:
            return draft
        # 회신날짜 열이 없는 장부(CLO 대장)는 결과가 적힌 행의 결과 날짜를 검사일로 본다(A27).
        if (draft.reported_on is None and (draft.result_code or draft.findings)
                and self.config.kind_ledger(kind).get("result_date_default") == "exam_date"):
            draft.reported_on = draft.exam_date
        # 과거 행은 이미 인계된 것으로 본다. 오늘 행은 위탁일이 없으면 인계 대기로 남긴다.
        if (self.config.kinds[kind]["handoff"] and draft.entrusted_on is None
                and (draft.reported_on or draft.exam_date < today)):
            draft.entrusted_on = draft.exam_date
        return draft

    def _check_names_in_file(self, parsed: ParsedWorkbook) -> None:
        names: dict[str, set[str]] = {}
        for sheet in parsed.sheets:
            for draft in sheet.rows:
                names.setdefault(draft.chart_no, set()).add(draft.patient_name)
        conflicted = {chart for chart, values in names.items() if len(values) > 1}
        for sheet in parsed.sheets:
            for draft in [d for d in sheet.rows if d.chart_no in conflicted]:
                parsed.issues.append(Issue(sheet.sheet, draft.row, "NAME_MISMATCH", "수진자명"))


# ---------- 출력

LEDGER_HEADERS = ("검사일", "접수번호", "차트번호", "수진자명", "나이", "성별", "위탁일", "접수인", "검사종류",
                  "검사위치", "검체수량", "인계인", "인수인", "결과보고일", "조직검사결과", "특이소견", "비고란")
SHORT_HEADERS = ("검사일", "접수번호", "차트번호", "수진자명", "나이", "성별", "위탁일", "접수인",
                 "인계인", "인수인", "결과보고일", "검사결과")


def _status(entry: LedgerEntry, stage: str) -> str:
    if entry.followup_done_on:
        return f"재검 완료 {entry.followup_done_on.isoformat()}"
    if stage == "CLOSED":
        return "재검 불필요"
    return {"FOLLOWUP": "재검 예정", "DOCTOR_PENDING": "원장 지시 대기",
            "RESULT_PENDING": "결과 대기", "HANDOFF_PENDING": "인계 대기"}[stage]


def _header(sheet, headers) -> None:
    sheet.append(headers)
    for index, _ in enumerate(headers, 1):
        cell = sheet.cell(1, index)
        cell.fill = PatternFill("solid", fgColor="243746")
        cell.font = Font(bold=True, color="FFFFFF")
        cell.alignment = Alignment(horizontal="center", vertical="center")
        sheet.column_dimensions[get_column_letter(index)].width = 14


def _append(sheet, values) -> None:
    sheet.append([None if value == "" else value for value in values])
    for cell in sheet[sheet.max_row]:
        if isinstance(cell.value, str):
            # '='로 시작하는 값이 수식으로 실행되지 않게 문자열로 고정한다.
            cell.data_type = "s"
        elif isinstance(cell.value, date):
            cell.number_format = "yyyy.mm.dd"


# 장부별 고정 열(config ledgers.*.export_headers)에 쓸 수 있는 열 이름과 값.
EXPORT_COLUMNS = {
    "검사일": lambda e: e.exam_date, "접수번호": lambda e: e.report_ref, "차트번호": lambda e: e.chart_no,
    "수진자명": lambda e: e.patient_name, "나이": lambda e: e.age, "성별": lambda e: e.sex,
    "CLO결과": lambda e: e.result_notation, "검사결과": lambda e: e.result_notation,
    "결과보고일": lambda e: e.reported_on, "위탁일": lambda e: e.entrusted_on,
}


def _locate(locations, sheet, row, entries, slot=""):
    # 파일에는 쓰지 않는다. 실제 셀을 채운 순간의 위치와 구성 원회차를 별도 감사 근거로만 전달한다.
    locations.append(dict(sheet=sheet.title, row=row, slot=slot,
                          sources=[[str(e.id), e.version, e.kind] for e in entries]))


def build_workbook(rows: list[tuple[LedgerEntry, str]], config: LedgerAppConfig, codebook: ResultCodeBook,
                   kinds: tuple[str, ...] = KINDS, *, locations: list[dict]) -> Workbook:
    """DB 사본 엑셀. 종류별 시트, 기존 17열 + 재검 2열. 수기 엑셀 열이 정해진 장부(CLO 5열, A27)는
    그 열만 쓴다. 이 파일을 고쳐 DB로 되돌리지 않는다."""
    workbook = Workbook()
    workbook.remove(workbook.active)
    followup_headers = tuple(config.export["followup_headers"])
    for kind in kinds:
        sheet = workbook.create_sheet(config.kinds[kind]["sheet_names"][0])
        fixed = config.kind_ledger(kind).get("export_headers")
        if fixed:
            _header(sheet, tuple(fixed))
            sheet.freeze_panes = "A2"
            for entry, _ in sorted((r for r in rows if r[0].kind == kind), key=lambda r: (r[0].exam_date, r[0].chart_no)):
                _append(sheet, [EXPORT_COLUMNS[name](entry) for name in fixed])
                _locate(locations, sheet, sheet.max_row, [entry])
            sheet.auto_filter.ref = f"A1:{get_column_letter(len(fixed))}{max(sheet.max_row, 1)}"
            continue
        headers = (LEDGER_HEADERS if kind == "BIOPSY" else SHORT_HEADERS) + followup_headers
        _header(sheet, headers)
        sheet.freeze_panes = "E2"
        for entry, stage in sorted((r for r in rows if r[0].kind == kind), key=lambda r: (r[0].exam_date, r[0].chart_no)):
            common = [entry.exam_date, entry.report_ref, entry.chart_no, entry.patient_name, entry.age, entry.sex,
                      entry.entrusted_on, entry.registered_by]
            if kind == "BIOPSY":
                values = common + [entry.procedure_type, entry.site, entry.specimen_count, entry.handed_by,
                                   entry.received_by, entry.reported_on, entry.result_notation,
                                   codebook.format_sydney(dict(entry.sydney)), ""]
            else:
                values = common + [entry.handed_by, entry.received_by, entry.reported_on, entry.result_notation]
            _append(sheet, values + [entry.followup_due, _status(entry, stage)])
            _locate(locations, sheet, sheet.max_row, [entry])
        sheet.auto_filter.ref = f"A1:{get_column_letter(len(headers))}{max(sheet.max_row, 1)}"
    return workbook


FOLLOWUP_HEADERS = ("재검 예정일", "상태", "장부", "검사종류", "검사일", "차트번호", "수진자명", "나이", "성별",
                    "결과", "원장 지시일")


def build_followup_workbook(rows: list[tuple[LedgerEntry, str]], title: str, kind_labels: dict[str, str],
                            *, locations: list[dict]) -> Workbook:
    """재검 대상자 목록. 화면에서 고른 조건(도래·기간·종류)의 행만, 재검일 순서로 담는다."""
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "재검 대상"
    sheet.append([title])
    sheet["A1"].font = Font(bold=True)
    sheet.append([])
    sheet.append(FOLLOWUP_HEADERS)
    for index, _ in enumerate(FOLLOWUP_HEADERS, 1):
        cell = sheet.cell(3, index)
        cell.fill = PatternFill("solid", fgColor="243746")
        cell.font = Font(bold=True, color="FFFFFF")
        cell.alignment = Alignment(horizontal="center", vertical="center")
        sheet.column_dimensions[get_column_letter(index)].width = 13
    sheet.freeze_panes = "A4"
    for entry, status in rows:
        _append(sheet, [entry.followup_due, status, kind_labels[entry.kind], entry.procedure_label, entry.exam_date,
                        entry.chart_no, entry.patient_name, entry.age, entry.sex, entry.result_notation,
                        entry.decided_at.astimezone(KST).date() if entry.decided_at else None])
        _locate(locations, sheet, sheet.max_row, [entry])
    sheet.auto_filter.ref = f"A3:{get_column_letter(len(FOLLOWUP_HEADERS))}{max(sheet.max_row, 3)}"
    return workbook


# ---------- 종이 대장 양식 (A15). 열 이름·순서는 원내 종이 대장과 같다.
PAPER_FORMS = {
    "specimen": {
        "title": "검체 관리 장부", "short": "① 검체 관리 장부", "file_prefix": "검체관리장부",
        "headers": ("시행날짜", "차트번호", "성명", "검사명\n(위/대장내시경)", "조직검사 유무, 위치 및 개수",
                    "RUT\n유무", "RUT\n결과"),
        "keys": ("exam_date", "chart_no", "name", "procedure", "biopsy_text", "rut_done", "rut_result"),
        "widths": (12, 12, 12, 16, 44, 8, 10),
    },
    "pathology": {
        "title": "조직병리검체 접수, 인계, 인수 및 회신결과 대장 (위/대장)", "short": "② 조직병리검체 대장",
        "file_prefix": "조직병리검체대장",
        "headers": ("날짜", "접수번호", "차트번호", "성명", "성별/나이", "부위", "접수인(서명)", "위탁날짜",
                    "인계인(서명)", "수령인(서명)", "회신날짜", "결과"),
        "keys": ("exam_date", "report_ref", "chart_no", "name", "sex_age", "site", "registered_by", "entrusted_on",
                 "handed_by", "received_by", "reported_on", "result"),
        "widths": (11, 11, 10, 12, 9, 14, 11, 11, 11, 11, 11, 28),
    },
    # 원내 분변잠혈 대장(A22): 한 쪽을 좌우 두 칸 묶음으로 나눠 쓴다. 왼쪽을 다 채운 뒤 오른쪽을 채운다.
    "fobt": {
        "title": "분변잠혈검사 결과기록대장", "short": "③ 분변잠혈 대장", "file_prefix": "분변잠혈대장",
        "subtitle": "[검진] Stool occult blood 정량",
        "headers": ("접수\n일자", "차트\n번호", "수진자", "성별", "나이", "결과\n보고일", "결과\n(참고치\n<100ng/mL)"),
        "keys": ("exam_date", "chart_no", "name", "sex", "age", "reported_on", "result"),
        "widths": (11, 9, 12, 5, 5, 11, 14),
        "two_up": True, "rows_per_page": 20,
    },
}


def format_sex_age(sex: str | None, age: int | None) -> str:
    """종이 대장 표기 M/65. 빈 쪽은 비워 둔다."""
    if not sex and age is None:
        return ""
    return f"{sex or ''}/{age if age is not None else ''}"


def build_paper_workbook(form: str, rows: list[dict], start: date, end: date, printed: datetime,
                         summary: str = "", *, locations: list[dict]) -> Workbook:
    """종이 대장과 같은 열 순서·제목으로 출력한다. A4 가로, 열 이름 줄은 쪽마다 반복."""
    spec = PAPER_FORMS[form]
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = spec["file_prefix"]
    blocks = 2 if spec.get("two_up") else 1
    width = len(spec["headers"])
    columns = width * blocks
    thin = Side(style="thin", color="000000")
    border = Border(left=thin, right=thin, top=thin, bottom=thin)
    sheet.merge_cells(start_row=1, start_column=1, end_row=1, end_column=columns)
    sheet["A1"] = spec["title"]
    sheet["A1"].font = Font(bold=True, size=16, underline="single")
    sheet["A1"].alignment = Alignment(horizontal="center", vertical="center")
    sheet.row_dimensions[1].height = 30
    sheet.merge_cells(start_row=2, start_column=1, end_row=2, end_column=columns)
    sheet["A2"] = ((f"{spec['subtitle']} · " if spec.get("subtitle") else "")
                   + f"기간 {start:%Y.%m.%d} ~ {end:%Y.%m.%d} · {len(rows)}줄 · "
                   + (f"{summary} · " if summary else "") + f"출력 {printed:%Y.%m.%d %H:%M}"
                   " · CoriOps DB 사본(종이 대장 대조용)")
    sheet["A2"].font = Font(size=9, color="555555")
    sheet["A2"].alignment = Alignment(horizontal="right")
    if form == "specimen":
        sheet["A2"] = sheet["A2"].value + "\nN은 이 행에 연결된 검사가 없다는 뜻입니다. 미시행을 단정하지 마세요."
        sheet["A2"].alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
        sheet.row_dimensions[2].height = 40
    for block in range(blocks):
        for offset, (label, col_width) in enumerate(zip(spec["headers"], spec["widths"]), 1):
            index = block * width + offset
            cell = sheet.cell(3, index, label)
            cell.fill = PatternFill("solid", fgColor="EEEAE0")
            cell.font = Font(bold=True, size=10)
            cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
            cell.border = border
            sheet.column_dimensions[get_column_letter(index)].width = col_width
    sheet.row_dimensions[3].height = 44 if blocks > 1 else 30
    if blocks == 1:
        for row in rows:
            _append(sheet, [row[key] if row[key] is not None else "" for key in spec["keys"]])
            _locate(locations, sheet, sheet.max_row, row["sources"])
            sheet.row_dimensions[sheet.max_row].height = 22
            for cell in sheet[sheet.max_row]:
                cell.border = border
                cell.alignment = Alignment(vertical="center", wrap_text=True)
    else:
        # 쪽마다 왼쪽 칸을 rows_per_page줄 채운 뒤 오른쪽 칸을 채운다. 빈 줄도 테두리를 그려 손으로 적을 수 있게 한다.
        per_page = spec["rows_per_page"]
        pages = max(1, -(-len(rows) // (per_page * blocks)))
        for page in range(pages):
            for line in range(per_page):
                sheet_row = 4 + page * per_page + line
                # 머리글을 포함해 A4 가로 한 장에 20줄이 들어가는 높이다(LibreOffice PDF로 확인).
                sheet.row_dimensions[sheet_row].height = 20
                for block in range(blocks):
                    position = page * per_page * blocks + block * per_page + line
                    row = rows[position] if position < len(rows) else None
                    if row is not None:
                        _locate(locations, sheet, sheet_row, row["sources"], ("왼쪽", "오른쪽")[block])
                    for offset, key in enumerate(spec["keys"], 1):
                        value = row[key] if row is not None and row[key] is not None else ""
                        cell = sheet.cell(sheet_row, block * width + offset, value)
                        if isinstance(value, str):
                            cell.data_type, cell.number_format = "s", "@"
                        elif isinstance(value, date):
                            cell.number_format = "yyyy-mm-dd"
                        cell.border = border
                        cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
                # 두 칸 묶음 사이를 굵은 선으로 나눈다.
                divider = sheet.cell(sheet_row, width)
                divider.border = Border(left=thin, right=Side(style="medium", color="000000"), top=thin, bottom=thin)
            if page < pages - 1:
                sheet.row_breaks.append(Break(id=4 + (page + 1) * per_page - 1))
    sheet.freeze_panes = "A4"
    sheet.print_title_rows = "3:3"
    sheet.page_setup.orientation = "landscape"
    sheet.page_setup.paperSize = sheet.PAPERSIZE_A4
    sheet.page_setup.fitToWidth = 1
    if blocks > 1:
        sheet.page_margins = PageMargins(left=0.4, right=0.4, top=0.5, bottom=0.5)
    sheet.page_setup.fitToHeight = 0
    sheet.sheet_properties.pageSetUpPr.fitToPage = True
    return workbook
