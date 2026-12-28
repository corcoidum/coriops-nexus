"""HTTP 입력을 검증하고 업무 변경을 서비스에 위임한다. DB·파일에 직접 접근하지 않는다.

모든 화면은 권한(require)을 확인하고, 환자 정보를 보여주거나 바꾸면 접속기록(audit)을 남긴다.
목록은 LIST(이름 가림), 상세는 VIEW(전체 이름), 변경은 CREATE/UPDATE로 차트번호마다 한 행씩 기록한다.
"""

from contextlib import contextmanager
from hashlib import sha256
from typing import Annotated
from urllib.parse import urlencode
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import RedirectResponse
from starlette.concurrency import run_in_threadpool

from app.kernel.form_requests import conflict, digest, submitted_fields
from app.kernel.web import (OLD_TAB, SESSION_COOKIE, UserError, audit, audit_confirmed, current_actor, check_csrf, client_ip,
                            render, require)

from .excel_io import PAPER_FORMS
from .output_control import REASONS
from .ledger_model import KINDS, KST, PROCEDURE_LABELS, STAGE_LABELS
from .manual_dashboard import (ConfirmationLimit, DashboardError, ExportAudit, ManualDashboardService,
                               form_date, parse_sex_age)


router = APIRouter()
NOTICES = {
    "registered": "새 검사를 접수했습니다.",
    "bulk": "선택한 건에 원장 지시를 기록했습니다.",
    "exported": "지정 폴더에 엑셀을 저장했습니다.",
    "followups_exported": "재검 대상자 목록을 지정 폴더에 저장했습니다.",
    "paper_exported": "종이 대장 양식으로 지정 폴더에 저장했습니다.",
}


def service(request: Request) -> ManualDashboardService:
    return request.app.state.dashboard_service


def csrf(request: Request, csrf_token: Annotated[str, Form()] = "") -> None:
    check_csrf(request, csrf_token)


Service = Annotated[ManualDashboardService, Depends(service)]
Csrf = Depends(csrf)


def redirect(path: str = "/dashboard", **params) -> RedirectResponse:
    query = urlencode({k: v for k, v in params.items() if v not in (None, "")})
    return RedirectResponse(f"{path}?{query}" if query else path, status_code=303)


# 처리 후에도 그 검사가 속한 장부의 보던 단계·종류 목록으로 돌아간다. 알 수 없는 값은 전체 보기로 되돌린다.
ReturnStage = Annotated[str, Form(alias="stage")]
ReturnKind = Annotated[str, Form(alias="kind")]


def case_redirect(service: ManualDashboardService, entry_id: UUID, stage: str, kind: str) -> RedirectResponse:
    stage = stage if stage in STAGE_LABELS else ""
    kind = kind if kind in KINDS else ""
    # 다음 단계로 넘어간 항목은 보던 단계의 목록·상세와 어긋나므로 선택하지 않는다.
    keep = not stage or service.stage_of(entry_id) == stage
    return redirect(service.ledger_path_of(entry_id), stage=stage, kind=kind,
                    selected_id=entry_id if keep else None)


@contextmanager
def edit_case(request: Request, service: ManualDashboardService, entry_id: UUID):
    try:
        with service.edit_transaction([entry_id]):
            yield
        return
    except UserError as error:
        if error.status_code not in (400, 409, 422, 500):
            raise
        failure = error
    except Exception as cause:
        failure = DashboardError("저장 여부를 확인할 수 없습니다.", 500)
        failure.__cause__ = cause
    # 쓰기 종료 뒤 서버의 원접수로만 복귀한다. 제출된 종류·검색 조건·이동 주소를 쓰지 않는다.
    actor = current_actor(request)
    if actor.can("ledger.view"):
        try:
            path = service.ledger_path_of(entry_id)
            auth = request.app.state.auth
            if not auth or auth.still_authorized(request.cookies.get(SESSION_COOKIE, ""), actor, "ledger.view"):
                request.state.entry_path = request.state.recovery_path = f"{path}?selected_id={entry_id}"
        except Exception:
            pass
    raise failure


def _export_forms(context: dict, actor, service: ManualDashboardService) -> None:
    context["can_export"] = actor.can("excel.export")
    # 게시 결과는 임의의 notice 쿼리로 확인할 수 없다.
    if service.persistent and context.get("notice") in {
            NOTICES[k] for k in ("exported", "followups_exported", "paper_exported")}:
        context["notice"] = ""
    if not context["can_export"]:
        context["exports"] = []
        return
    rows = context["unconfirmed"] if "unconfirmed" in context else service.unconfirmed_exports()
    own = [row for row in rows if row.actor_id == actor.staff_id]
    context.update(new_request=lambda scope: service.issue_output(actor.staff_id, scope, context),
                   scopes=service.export_scopes(), unconfirmed=own, output_reasons=REASONS)


def ledger_page(request: Request, service: ManualDashboardService, ledger: str, stage: str, kind: str,
                selected_id: UUID | None, q: str, page: int, new: bool, notice: str, due: str, due_from: str,
                due_to: str, positive: bool = False):
    actor = require(request, "ledger.view")
    context = service.snapshot(stage=stage, selected_id=selected_id, query=q, kind=kind, page=page, due=due,
                               due_from=form_date(due_from), due_to=form_date(due_to), ledger=ledger,
                               positive=positive)
    # 조직검사(A28)·CLO(A27)·분변잠혈 제출 대상(A31)은 각 장부에서 따로 접수한다.
    new_kind = {"fobt": "STOOL", "clo": "CLO"}.get(ledger, "")
    context.update(new=new, new_kind=new_kind, notice=NOTICES.get(notice, ""))
    _export_forms(context, actor, service)
    # 화면에 나가기 전에 기록한다. 기록이 실패하면 화면도 나가지 않는다.
    subjects = [c.chart_no for c in context["cases"]]
    forms = request.app.state.forms
    if new and actor.can("ledger.register"):
        context["intake_request"] = forms.issue(actor.staff_id, new_kind or "BIOPSY")
    if ledger == "tissue" and actor.can("ledger.handoff") and context["pending_entries"]:
        if context["pickup"]["pending_specimens"] is None or context["pickup"]["stopped"]:
            context["handoff_blocked"] = True
        else:
            targets = service.handoff_targets(context["pending_entries"])
            context["handoff_request"] = forms.issue(actor.staff_id, "HANDOFF", targets)
            context["target_digest"] = digest(targets)
        subjects.extend(e.chart_no for e in context["pending_entries"])
    audit(request, "LIST", "ledger_list", subjects=subjects)
    if context["selected"] is not None and not new:
        audit(request, "VIEW", "ledger_entry", subjects=[context["selected"].chart_no])
    return render(request, "manual_dashboard.html", context)


@router.get("/dashboard")
def dashboard(request: Request, service: Service, stage: str = "ALL", kind: str = "ALL",
              selected_id: UUID | None = None, q: str = "", page: int = 1, new: bool = False, notice: str = "",
              due: str = "", due_from: str = "", due_to: str = ""):
    return ledger_page(request, service, "tissue", stage, kind, selected_id, q, page, new, notice, due,
                       due_from, due_to)


@router.get("/fobt")
def fobt(request: Request, service: Service, stage: str = "ALL", kind: str = "ALL",
         selected_id: UUID | None = None, q: str = "", page: int = 1, new: bool = False, notice: str = "",
         due: str = "", due_from: str = "", due_to: str = "", positive: bool = False):
    """분변잠혈 대장(A22). Stool만 걸러 보여주며 재검 날짜 없이 원장 확인만 기록한다(A23).
    positive=1이면 양성 표기 결과(CFS 권고 대상)만 본다."""
    return ledger_page(request, service, "fobt", stage, kind, selected_id, q, page, new, notice, due,
                       due_from, due_to, positive)


@router.get("/clo")
def clo(request: Request, service: Service, stage: str = "ALL", kind: str = "ALL",
        selected_id: UUID | None = None, q: str = "", page: int = 1, new: bool = False, notice: str = ""):
    """CLO 대장(A27). RUT(CLO)만 수기 엑셀과 같은 5열로 보여주며, 결과를 기록하면 종결한다."""
    return ledger_page(request, service, "clo", stage, kind, selected_id, q, page, new, notice, "", "", "")


@router.post("/ledger/register", dependencies=[Csrf])
def register(request: Request, service: Service, fields: Annotated[dict, Depends(submitted_fields)],
             kind: Annotated[str, Form()] = "",
             chart_no: Annotated[str, Form()] = "", patient_name: Annotated[str, Form()] = "",
             exam_date: Annotated[str, Form()] = "", sex: Annotated[str, Form()] = "",
             age: Annotated[str, Form()] = "", sex_age: Annotated[str, Form()] = "",
             procedure_type: Annotated[str, Form()] = "", specimen_count: Annotated[str, Form()] = "",
             site: Annotated[str, Form()] = "", biopsy: Annotated[str, Form()] = ""):
    actor = require(request, "ledger.register")
    require(request, "ledger.view")  # 기존 후보를 표시하거나 확인하려면 조회 권한도 필요하다.
    with service.manual_transaction():
        operation = "BIOPSY" if kind == "ENDOSCOPY" else kind
        if operation not in KINDS:
            raise DashboardError("장부를 다시 선택해 주세요.", 422)
        submission = request.app.state.forms.begin(actor.staff_id, operation, fields)
        entry_id = submission.result_id
        if entry_id is None:
            if kind == "ENDOSCOPY" and biopsy != "on":
                raise DashboardError("조직검사를 선택해 주세요. RUT는 CLO 대장에서 접수합니다.", 422)
            if kind == "ENDOSCOPY" or sex_age.strip():
                sex, age = parse_sex_age(sex_age)
            day = form_date(exam_date)
            entry_id = service.register(operation, chart_no, patient_name, day, sex, age.strip(),
                                        procedure_type, specimen_count.strip(), site, submission=submission)
            if entry_id is not None:
                submission.complete(entry_id)
                audit(request, "CREATE", "ledger_entry", subjects=[service.subject_of(entry_id)])
        if entry_id is not None:
            return redirect(service.ledger_path_of(entry_id), selected_id=entry_id, notice="registered")
    back, ledger, summary = {
        "BIOPSY": ("/dashboard", "조직검체 장부", "조직검사"),
        "CLO": ("/clo", "CLO 대장", "RUT(CLO) 검사"),
        "STOOL": ("/fobt", "분변잠혈 대장", "분변잠혈 제출"),
    }[operation]
    if operation == "BIOPSY":
        summary = f"{PROCEDURE_LABELS[procedure_type]} 조직검사 · {int(specimen_count)}병"
    return submission.prompt(request, back, ledger=ledger, chart_no=chart_no, day=day,
                             summary=summary, audit_target="ledger_list")


@router.post("/ledger/handoff", dependencies=[Csrf])
def handoff(request: Request, service: Service, fields: Annotated[dict, Depends(submitted_fields)],
            registered_by: Annotated[str, Form()] = "", handed_by: Annotated[str, Form()] = "",
            receiver_name: Annotated[str, Form()] = "", confirmed_count: Annotated[str, Form()] = "",
            ledger: Annotated[str, Form()] = ""):
    actor = require(request, "ledger.handoff")
    if ledger != "tissue":
        raise DashboardError("조직검체 장부에서만 인계할 수 있습니다.", 422)
    def handoff_form():
        return request.app.state.forms.begin(actor.staff_id, "HANDOFF", fields, per_request=True)

    with service.edit_transaction(handoff_form=handoff_form) as submission:
        if (fields.get("target_digest") != [digest(submission.targets)] or
                set(fields) - {"registered_by", "handed_by", "receiver_name", "confirmed_count",
                               "ledger", "request_id", "target_digest"}):
            raise conflict()
        result = submission.result_id
        if result is None:
            if not confirmed_count.isascii() or not confirmed_count.isdigit() or len(confirmed_count) > 3:
                raise DashboardError("확인한 병 수를 숫자로 입력해 주세요.", 422)
            result = uuid4()
            subjects = service.handoff(registered_by, handed_by, receiver_name, int(confirmed_count),
                                       targets=submission.targets, handoff_id=result)
            submission.complete(result)
            audit(request, "UPDATE", "ledger_handoff", subjects=subjects)
        return redirect(f"/ledger/handoff/{result}")


@router.get("/ledger/handoff/{handoff_id}")
def handoff_receipt(request: Request, service: Service, handoff_id: UUID):
    actor = require(request, "ledger.view")
    if not request.app.state.forms.owns_result(actor.staff_id, "HANDOFF", handoff_id):
        raise conflict()
    record = service.handoff_receipt(handoff_id)
    return render(request, "handoff_receipt.html", {
        "record": record, "source": service.handoff_source(handoff_id), "kst": KST,
    })


@router.post("/ledger/cases/{entry_id}/receive", dependencies=[Csrf])
def receive(request: Request, entry_id: UUID, service: Service, report_ref: Annotated[str, Form()] = "",
            result_notation: Annotated[str, Form()] = "", site_summary: Annotated[str, Form()] = "",
            sydney_notation: Annotated[str, Form()] = "",
            return_stage: ReturnStage = "", return_kind: ReturnKind = ""):
    require(request, "ledger.result")
    with edit_case(request, service, entry_id):
        service.receive(entry_id, report_ref, result_notation, site_summary, sydney_notation)
        audit(request, "UPDATE", "ledger_result", subjects=[service.subject_of(entry_id)])
        return case_redirect(service, entry_id, return_stage, return_kind)


@router.post("/ledger/cases/{entry_id}/decide", dependencies=[Csrf])
def decide(request: Request, entry_id: UUID, service: Service, mode: Annotated[str, Form()] = "",
           due_date: Annotated[str, Form()] = "", reason: Annotated[str, Form()] = "",
           return_stage: ReturnStage = "", return_kind: ReturnKind = ""):
    actor = require(request, "ledger.decide")
    with edit_case(request, service, entry_id):
        service.decide(entry_id, mode, form_date(due_date), reason, actor=actor.label)
        audit(request, "UPDATE", "ledger_decision", subjects=[service.subject_of(entry_id)])
        return case_redirect(service, entry_id, return_stage, return_kind)


def bulk_csrf(request: Request, service: Service, csrf_token: Annotated[str, Form()] = "",
              ledger: Annotated[str, Form()] = "tissue") -> None:
    # 폼·권한 거부도 원래 장부로 돌려보내도록 검사보다 먼저 정한다. 설정에 있는 고정 주소만 쓴다.
    request.state.ledger_path = service.known_ledger_path(ledger)
    check_csrf(request, csrf_token, OLD_TAB)


@router.post("/ledger/bulk-decide", dependencies=[Depends(bulk_csrf)])
def bulk_decide(request: Request, service: Service, entry_ids: Annotated[list[UUID], Form()] = (),
                reason: Annotated[str, Form()] = "", ledger: Annotated[str, Form()] = "tissue"):
    actor = require(request, "ledger.decide")
    with service.edit_transaction(entry_ids):
        count = service.bulk_not_required(list(entry_ids), reason, actor=actor.label)
        audit_confirmed(request, "UPDATE", "ledger_decision_bulk", subjects=service.subjects_of(list(entry_ids)),
                        count=count)
        return redirect(service.ledger_path(ledger), stage="DOCTOR_PENDING", notice="bulk")


@router.post("/ledger/cases/{entry_id}/followup-done", dependencies=[Csrf])
def followup_done(request: Request, entry_id: UUID, service: Service, done_on: Annotated[str, Form()] = "",
                  return_stage: ReturnStage = "", return_kind: ReturnKind = ""):
    actor = require(request, "ledger.followup")
    with edit_case(request, service, entry_id):
        service.complete_followup(entry_id, form_date(done_on), actor=actor.label)
        audit(request, "UPDATE", "ledger_followup", subjects=[service.subject_of(entry_id)])
        return case_redirect(service, entry_id, return_stage, return_kind)


@router.get("/ledger/excel")
def excel_page(request: Request, service: Service, notice: str = ""):
    actor = require(request, "ledger.view")
    context = service.excel_context()
    context.update(preview=None, notice=NOTICES.get(notice, ""), choices=service.ledger_choices(),
                   can_import=actor.can("excel.import"), saving=request.app.state.synthetic_imports,
                   max_upload_mb=service.max_upload_bytes // (1024 * 1024))
    _export_forms(context, actor, service)
    return render(request, "ledger_excel.html", context)


@router.get("/privacy/unconfirmed-exports")
def unconfirmed_exports(request: Request, service: Service):
    require(request, "privacy.logs")
    rows = service.unconfirmed_exports()
    audit(request, "LOG_VIEW", "unconfirmed_exports", count=len(rows))
    return render(request, "unconfirmed_exports.html", {"unconfirmed": rows})


def _audit_excel(request: Request, preview: dict) -> None:
    shown = [str(item["entry"].patient_id) for group in ("differences", "missing") for item in preview[group]]
    audit(request, "LIST", "excel_reconcile", subjects=shown)


async def _excel_upload(request: Request, service: Service) -> tuple[bytes, str, str, str]:
    # 크기 제한을 넘는 요청은 본문을 읽기 전에 거절한다. 파일은 메모리에서만 다룬다.
    length = request.headers.get("content-length", "")
    if (request.headers.get("transfer-encoding") or not length.isdigit() or len(length) > 10
            or int(length) > service.max_upload_bytes + 64 * 1024):
        raise DashboardError("파일이 너무 큽니다. 5MB 이하로 올려 주세요.", 413)
    form = await request.form(max_files=1, max_fields=5)
    try:
        check_csrf(request, str(form.get("csrf_token", "")))
        # 거부 시 감사 순번을 기다리므로 이벤트 루프에서 실행하지 않는다.
        await run_in_threadpool(require, request, "excel.import")
        await run_in_threadpool(require, request, "ledger.view")
        allowed = {"ledger", "ledger_file", "csrf_token"}
        if request.url.path == "/ledger/reconcile":
            allowed.update(("start", "end"))
        if request.query_params or set(form) - allowed or any(len(form.getlist(k)) != 1 for k in form):
            raise DashboardError("장부와 날짜를 한 번씩만 입력해 주세요.", 422)
        ledger = str(form.get("ledger", ""))
        upload = form.get("ledger_file")
        if upload is None or isinstance(upload, str):
            raise DashboardError("엑셀 파일을 선택해 주세요.", 422)
        return await upload.read(), ledger, str(form.get("start", "")), str(form.get("end", ""))
    finally:
        await form.close()


# 본문 수신만 비동기로 남기고 장부 조회·감사·공통 경고 렌더링은 동기 경로에서 처리한다.
ExcelUpload = Annotated[tuple[bytes, str, str, str], Depends(_excel_upload)]


@contextmanager
def excel_errors():
    # 라이브러리·DB 예외에는 입력값이 섞일 수 있다. 성공 여부를 추측하거나 그대로 기록하지 않는다.
    try:
        yield
    except UserError:
        raise
    except Exception:
        raise DashboardError("처리 결과를 확인할 수 없습니다. 담당자와 원기록을 다시 조회하세요.", 500) from None


def _recheck(request: Request) -> None:
    auth = request.app.state.auth
    if auth and not auth.still_authorized(request.cookies.get(SESSION_COOKIE, ""), current_actor(request),
                                          "excel.import", "ledger.view"):
        raise DashboardError("로그인과 권한을 다시 확인하세요.", 403)


def _import_owner(request: Request) -> str:
    actor = require(request, "excel.import")
    require(request, "ledger.view")
    if not request.app.state.synthetic_imports:
        raise DashboardError("저장용 가져오기는 중지되어 있습니다.", 403)
    # CSRF 값은 해당 로그인 쿠키에서 유도된다. 세션 원문을 보관하지 않는다.
    return sha256(f"{actor.staff_id}:{actor.csrf_token}".encode()).hexdigest()


@router.post("/ledger/reconcile")
def reconcile(request: Request, service: Service, upload: ExcelUpload):
    data, ledger, start, end = upload
    with excel_errors():
        preview = service.reconcile(data, ledger, form_date(start), form_date(end))
        _audit_excel(request, preview)
        _recheck(request)
        return render(request, "ledger_excel.html", {"preview": preview, "reconciling": True})


@router.post("/ledger/preview")
def inspect_excel(request: Request, service: Service, upload: ExcelUpload):
    data, ledger, _, _ = upload
    with excel_errors():
        preview = service.inspect_excel(data, ledger)
        audit(request, "LIST", "excel_inspect", count=preview["new_total"])
        _recheck(request)
        return render(request, "ledger_excel.html", {"preview": preview})


@router.post("/ledger/import/preview")
def import_preview(request: Request, service: Service, upload: ExcelUpload):
    data, ledger, _, _ = upload
    owner = _import_owner(request)
    with excel_errors(), service.issuing_import(data, ledger, owner) as (token, preview):
        audit(request, "IMPORT", "excel_preview", count=preview["new_total"], outcome="PREVIEW")
        _recheck(request)
        return render(request, "ledger_excel.html", {"preview": preview, "token": token, "saving": True})


def _import_form(request: Request, fields: Annotated[dict, Depends(submitted_fields)]) -> tuple[str, str]:
    owner = _import_owner(request)
    if request.query_params or set(fields) != {"token"} or len(fields["token"]) != 1:
        raise DashboardError("확인 양식을 사용할 수 없습니다. 다시 대조하세요.", 410)
    return fields["token"][0], owner


ImportForm = Annotated[tuple[str, str], Depends(_import_form)]


@router.post("/ledger/import/review", dependencies=[Csrf])
def import_review(request: Request, service: Service, form: ImportForm):
    token, owner = form
    with excel_errors():
        service.preview(token, owner)
        audit(request, "VIEW", "excel_preview")
        preview = service.review_import(token, owner)
        _recheck(request)
        return render(request, "ledger_excel.html", {"preview": preview, "token": token, "saving": True})


@router.post("/ledger/import/commit", dependencies=[Csrf])
def import_commit(request: Request, service: Service, form: ImportForm):
    with excel_errors():
        try:
            with service.confirming_import(*form, actor=current_actor(request).staff_id) as (count, subjects, batch_id):
                audit(request, "IMPORT", "excel_commit", subjects=subjects, count=count, outcome=f"IMPORTED:{batch_id}")
                reference = batch_id.hex[:12]
                _recheck(request)
        except ConfirmationLimit as error:
            # 한도 거부 후 다른 탭에서 이미 사용한 폼이나 권한이 사라진 세션은 제외한다.
            _recheck(request)
            preview = service.preview(*form)
            return render(request, "manual_error.html", {
                "message": error.message, "status_code": 409, "review_token": form[0],
                "reference": preview["reference"],
            }, status_code=409)
        # COMMIT 반환 후 같은 POST에만 응답한다. URL·세션 공용 알림으로 다른 탭에 전달하지 않는다.
        try:
            _recheck(request)
        except DashboardError:
            request.state.import_unverified = True
            raise DashboardError("저장됐을 수 있으니 재전송·재입력하지 마세요. 권한 있는 담당자와 원장부·기존 엑셀·"
                                 "이관 묶음·성공 감사를 대조하고 미확인 사항을 인계하세요.", 403) from None
        return render(request, "excel_receipt.html", {"count": count, "reference": reference})


@router.post("/ledger/import/lookup", dependencies=[Csrf])
def lookup_import(request: Request, service: Service, fields: Annotated[dict, Depends(submitted_fields)]):
    require(request, "ledger.view")
    require(request, "excel.import")
    if not service.persistent:
        raise DashboardError("DB 저장 모드에서만 조회합니다.", 403)
    if request.query_params or set(fields) != {"reference"}:
        raise DashboardError("대조 번호를 다시 확인하세요.", 422)
    with excel_errors():
        reference = fields["reference"][0]
        proof = service.import_lookup(reference)
        audit(request, "VIEW", "import_lookup", subjects=proof["subjects"] if proof else None,
              outcome="MATCH" if proof else "UNKNOWN")
        _recheck(request)
        return render(request, "import_lookup.html", dict(proof=proof, reference=reference, kst=KST))


def _export_source(request: Request, request_id: str, reviewed_id: str, reason: str) -> ExportAudit | None:
    if request.app.state.access_log is None and not request_id:
        return None
    try:
        key = UUID(request_id)
        if key.version != 4 or str(key) != request_id:
            raise ValueError
        reviewed = UUID(reviewed_id) if reviewed_id else None
    except ValueError:
        raise DashboardError("출력 요청 번호를 확인할 수 없습니다. 화면을 다시 열어 주세요.", 422) from None
    actor = require(request, "ledger.view")
    auth = request.app.state.auth
    if request.query_params:
        raise DashboardError("출력 양식을 다시 확인하세요.", 422)
    return ExportAudit(request.app.state.access_log, actor.label, client_ip(request), key, reviewed, reason,
                       lambda: auth.still_authorized(request.cookies.get(SESSION_COOKIE, ""), actor,
                                                     "excel.export", "ledger.view"))


@router.post("/ledger/output-check", dependencies=[Csrf])
def output_check(request: Request, service: Service, fields: Annotated[dict, Depends(submitted_fields)]):
    actor = require(request, "excel.export")
    require(request, "ledger.view")
    if not service.persistent:
        raise DashboardError("DB 저장 모드에서만 조회합니다.", 403)
    if request.query_params or set(fields) != {"output_id"}:
        raise DashboardError("요청 번호를 확인하세요.", 422)
    try:
        key = UUID(fields["output_id"][0])
    except ValueError:
        raise DashboardError("요청 번호를 확인하세요.", 422) from None
    with excel_errors():
        proof = service.output_lookup(key)
        audit(request, "VIEW", "output_check", subjects=proof["subjects"] if proof else None,
              outcome="FOUND" if proof else "UNKNOWN")
        if not request.app.state.auth.still_authorized(request.cookies.get(SESSION_COOKIE, ""), actor,
                                                       "excel.export", "ledger.view"):
            raise DashboardError("로그인과 권한을 확인하세요.", 403)
        return render(request, "output_check.html", dict(proof=proof))


@router.post("/ledger/export", dependencies=[Csrf, Depends(submitted_fields)])
def export(request: Request, service: Service, ledger: Annotated[str, Form()] = "tissue",
           back: Annotated[str, Form()] = "", request_id: Annotated[str, Form()] = "",
           reviewed_id: Annotated[str, Form()] = "", reason: Annotated[str, Form()] = ""):
    actor = require(request, "excel.export")
    source = _export_source(request, request_id, reviewed_id, reason)
    with service.output_request():
        service.export(ledger, actor_id=actor.staff_id, source=source)
        if back == "ledger":
            return redirect(service.ledger_path(ledger), notice="exported")
        return redirect("/ledger/excel", notice="exported")


@router.post("/ledger/export/followups", dependencies=[Csrf, Depends(submitted_fields)])
def export_followups(request: Request, service: Service, kind: Annotated[str, Form()] = "ALL",
                     q: Annotated[str, Form()] = "", due: Annotated[str, Form()] = "",
                     due_from: Annotated[str, Form()] = "", due_to: Annotated[str, Form()] = "",
                     ledger: Annotated[str, Form()] = "tissue", request_id: Annotated[str, Form()] = "",
                     reviewed_id: Annotated[str, Form()] = "", reason: Annotated[str, Form()] = ""):
    actor = require(request, "excel.export")
    source = _export_source(request, request_id, reviewed_id, reason)
    with service.output_request():
        service.export_followups(kind, q, due, form_date(due_from), form_date(due_to), ledger,
                                 actor_id=actor.staff_id, source=source)
        return redirect(service.ledger_path(ledger), stage="FOLLOWUP", kind=kind, q=q, due=due, due_from=due_from, due_to=due_to,
                        notice="followups_exported")


@router.get("/ledger/paper")
def paper(request: Request, service: Service, form: str = "specimen", date_from: str = "", date_to: str = "",
          notice: str = ""):
    """종이 대장(①·②·③)과 같은 열 순서로 기간의 기록을 보여준다. 이름은 가린다."""
    actor = require(request, "ledger.view")
    context = service.paper_rows(form, form_date(date_from), form_date(date_to))
    context.update(forms=PAPER_FORMS, notice=NOTICES.get(notice, ""),
                   paper_scope=f"{PAPER_FORMS[form]['file_prefix']}_{context['start']:%Y%m%d}-{context['end']:%Y%m%d}")
    _export_forms(context, actor, service)
    audit(request, "LIST", "paper_ledger", subjects=[e.chart_no for e in context["output_entries"]])
    return render(request, "ledger_paper.html", context)


@router.post("/ledger/paper/export", dependencies=[Csrf, Depends(submitted_fields)])
def paper_export(request: Request, service: Service, form: Annotated[str, Form()] = "specimen",
                 date_from: Annotated[str, Form()] = "", date_to: Annotated[str, Form()] = "",
                 request_id: Annotated[str, Form()] = "", reviewed_id: Annotated[str, Form()] = "", reason: Annotated[str, Form()] = ""):
    actor = require(request, "excel.export")
    source = _export_source(request, request_id, reviewed_id, reason)
    with service.output_request():
        service.export_paper(form, form_date(date_from), form_date(date_to),
                             actor_id=actor.staff_id, source=source)
        return redirect("/ledger/paper", form=form, date_from=date_from, date_to=date_to, notice="paper_exported")


@router.post("/ledger/reset", dependencies=[Csrf])
def reset(service: Service):
    service.reset()
    return RedirectResponse("/dashboard", status_code=303)
