"""PDF 업로드는 대조 미리보기와 직원 확정 저장을 분리한다."""

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, File, Form, Request, UploadFile
from fastapi.responses import RedirectResponse

from app.kernel.web import OLD_TAB, audit, audit_confirmed, check_csrf, render, require

from .routes_dashboard import Csrf, Service, case_action, case_redirect
from .dashboard import KST


router = APIRouter()


def commit_csrf(request: Request, csrf_token: Annotated[str, Form()] = "") -> None:
    check_csrf(request, csrf_token, OLD_TAB)


@router.get("/lab/pdf/{case_id}")
def upload(request: Request, service: Service, case_id: UUID):
    require(request, "ledger.result")
    case = service.case(case_id)
    audit(request, "VIEW", "lab_pdf_upload", subjects=[case.record.chart_no])
    return render(request, "lab_pdf.html", {"case": case, "preview": None, "today": service.now().astimezone(KST).date()})


@router.post("/lab/pdf/preview/{case_id}", dependencies=[Csrf])
def preview_pdf(request: Request, service: Service, case_id: UUID, file: Annotated[UploadFile, File()]):
    # FastAPI의 동기 경로에서 권한 거부 감사·추출·회차 잠금·감사 대기를 모두 처리한다.
    assist = request.app.state.pdf_assist
    with file.file as stream:
        actor = require(request, "ledger.result")
        data = stream.read(assist.limits["maximum_upload_bytes"] + 1)
    with case_action(request, service, actor, case_id), assist.issuing(actor, case_id, data) as token:
        audit(request, "IMPORT", "lab_pdf_preview", subjects=[service.subject_of(case_id)])
        return RedirectResponse(f"/lab/pdf/preview/{token}", 303)


@router.get("/lab/pdf/preview/{token}")
def show_preview(request: Request, service: Service, token: str):
    actor = require(request, "ledger.result")
    preview = request.app.state.pdf_assist.get(token, actor)
    case = service.case(preview.case_id)
    audit(request, "VIEW", "lab_pdf_preview", subjects=[case.record.chart_no])
    return render(request, "lab_pdf.html", {"case": case, "preview": preview, "token": token,
                                            "today": service.now().astimezone(KST).date()})


@router.post("/lab/pdf/commit/{token}", dependencies=[Depends(commit_csrf)])
def commit(request: Request, service: Service, token: str, acknowledged: Annotated[str, Form()] = "",
           no_flagged: Annotated[str, Form()] = ""):
    actor = require(request, "ledger.result")
    assist = request.app.state.pdf_assist
    with (case_action(request, service, actor, preview_token=token),
          assist.confirmed(token, actor, acknowledged == "1", no_flagged == "1") as preview):
        with service.result_transaction(preview.case_id):
            parsed = preview.parsed
            service.enter_result(preview.case_id, report_ref=parsed.identity["report_ref"],
                                 report_date=parsed.report_date, rows=list(parsed.rows),
                                 qualitative=parsed.qualitative, no_flagged=not parsed.rows,
                                 version=preview.version, entered_by=actor.label)
            audit_confirmed(request, "IMPORT", "lab_pdf_commit", subjects=[service.subject_of(preview.case_id)])
    return case_redirect(preview.case_id)
