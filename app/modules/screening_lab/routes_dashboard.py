"""혈액검체 탭의 HTTP 입력을 검증하고 업무 변경을 서비스에 위임한다.

시연·DB 모드에 조립된다(app/main.py). 권한·접속기록은 공통 경계를 사용한다.
"""

from datetime import date
from itertools import zip_longest
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import RedirectResponse

from app.kernel.form_requests import submitted_fields
from app.kernel.web import UserError, audit, check_csrf, render, require

from .dashboard import LabDashboardService


router = APIRouter()


def service(request: Request) -> LabDashboardService:
    return request.app.state.lab_service


def csrf(request: Request, csrf_token: Annotated[str, Form()] = "") -> None:
    check_csrf(request, csrf_token)


Service = Annotated[LabDashboardService, Depends(service)]
Csrf = Depends(csrf)


def case_redirect(case_id: UUID) -> RedirectResponse:
    return RedirectResponse(f"/lab?selected_id={case_id}", status_code=303)


@router.get("/lab")
def lab_dashboard(request: Request, service: Service, stage: str = "ALL", selected_id: UUID | None = None,
                  new: bool = False, resume: bool = False):
    if stage == "CRITICAL_PENDING":
        suffix = f"?selected_id={selected_id}" if selected_id else ""
        return RedirectResponse(f"/critical{suffix}", status_code=303)
    return dashboard_page(request, service, stage, selected_id, new=new, resume=resume)


@router.get("/critical")
def critical_dashboard(request: Request, service: Service, selected_id: UUID | None = None,
                       notice: str = "", resume: bool = False):
    return dashboard_page(request, service, "CRITICAL_PENDING", selected_id, critical_view=True, resume=resume,
                          notice="원장 보고 완료를 기록했습니다." if notice == "reported" else "")


def dashboard_page(request: Request, service: LabDashboardService, stage: str,
                   selected_id: UUID | None, *, critical_view: bool = False, notice: str = "", new: bool = False,
                   resume: bool = False):
    actor = require(request, "ledger.view")
    if resume:
        require(request, "lab.critical_mark")
        if new or selected_id or stage not in ("REVIEW_PENDING", "CRITICAL_PENDING"):
            raise UserError("재검토 목록에서 다시 선택해 주세요.", 422)
    context = service.snapshot(stage=stage, selected_id=selected_id)
    if resume:
        # 다른 장부의 링크에는 회차 식별자를 넣지 않는다. 권한을 확인한 뒤 현재 목록에서 선택한다.
        context["selected"] = next((case for case in context["cases"] if case.review_in_progress), None)
        if context["selected"] is None:
            raise UserError("이 목록의 재검토 미결 건이 없습니다. 다시 조회해 주세요.", 409)
    if critical_view and context["selected"] and context["selected"].stage != "CRITICAL_PENDING":
        raise UserError("원장 보고 대기 항목이 아닙니다. 위급치 보고 목록에서 다시 선택해 주세요.", 422)
    if new and actor.can("ledger.register"):
        context["intake_request"] = request.app.state.forms.issue(actor.staff_id, "LAB")
    context.update(critical_view=critical_view, notice=notice, new=new)
    audit(request, "LIST", "lab_list", subjects=[case.record.chart_no for case in context["cases"]])
    if context["selected"] is not None and not new:
        audit(request, "VIEW", "lab_entry", subjects=[context["selected"].record.chart_no])
    return render(request, "lab_dashboard.html", context)


@router.get("/lab/paper")
def lab_paper(request: Request, service: Service, start: str = "", end: str = ""):
    require(request, "ledger.view")
    context = service.paper_snapshot(form_date(start), form_date(end))
    audit(request, "LIST", "lab_paper", subjects=[case.record.chart_no for case in context["cases"]])
    return render(request, "lab_paper.html", context)


def form_date(value: str) -> date | None:
    try:
        return date.fromisoformat(value) if value else None
    except ValueError:
        raise UserError("날짜 형식을 확인해 주세요.", 422) from None


@router.post("/lab/cases", dependencies=[Csrf])
def register(request: Request, service: Service, fields: Annotated[dict, Depends(submitted_fields)],
             chart_no: Annotated[str, Form()] = "",
             patient_name: Annotated[str, Form()] = "", received_date: Annotated[str, Form()] = "",
             exam_kinds: Annotated[list[str], Form()] = (), sex: Annotated[str, Form()] = "",
             age: Annotated[str, Form()] = "", report_ref: Annotated[str, Form()] = "",
             intake_id: Annotated[UUID | None, Form()] = None):
    actor = require(request, "ledger.register")
    with service.transaction():
        submission = request.app.state.forms.begin(actor.staff_id, "LAB", fields)
        if submission.result_id:
            return case_redirect(submission.result_id)
        case_id = service.register(chart_no=chart_no, patient_name=patient_name, received_date=form_date(received_date),
                                   exam_kinds=list(exam_kinds), sex=sex, age=age, intake_id=intake_id,
                                   report_ref=report_ref, registered_by=actor.label, submission=submission)
        if case_id is not None:
            submission.complete(case_id)
            audit(request, "CREATE", "lab_entry", subjects=[service.subject_of(case_id)])
            return case_redirect(case_id)
    return submission.prompt(request, "/lab")


@router.post("/lab/cases/{case_id}/bind-order", dependencies=[Csrf])
def bind_order(request: Request, case_id: UUID, service: Service, report_ref: Annotated[str, Form()] = "",
               version: Annotated[int | None, Form()] = None):
    require(request, "ledger.result")
    with service.transaction():
        service.bind_order(case_id, report_ref, version)
        audit(request, "UPDATE", "lab_order", subjects=[service.subject_of(case_id)])
    return case_redirect(case_id)


@router.post("/lab/cases/{case_id}/result", dependencies=[Csrf])
def enter_result(request: Request, case_id: UUID, service: Service,
                 report_ref: Annotated[str, Form()] = "", report_date: Annotated[str, Form()] = "",
                 item_name: Annotated[list[str], Form()] = (), item_value: Annotated[list[str], Form()] = (),
                 item_flag: Annotated[list[str], Form()] = (), qual_name: Annotated[list[str], Form()] = (),
                 qual_value: Annotated[list[str], Form()] = (), no_flagged: Annotated[str, Form()] = "",
                 received_date: Annotated[str, Form()] = "", exam_kinds: Annotated[list[str], Form()] = (),
                 version: Annotated[int | None, Form()] = None, extra_confirmed: Annotated[str, Form()] = "",
                 entered_by: Annotated[str, Form()] = ""):
    actor = require(request, "ledger.result")
    if len(qual_name) != len(qual_value) or len(set(qual_name)) != len(qual_name):
        raise UserError("간염 항목과 결과를 다시 대조해 주세요.", 422)
    rows = [(name or "", value or "", flag or "") for name, value, flag in zip_longest(item_name, item_value, item_flag)]
    with service.transaction():
        record = service.case(case_id).record
        if form_date(received_date) != record.received_date or sorted(exam_kinds) != sorted(record.exam_kinds):
            raise UserError("접수일·분류가 일치하지 않습니다. 원의뢰 회차를 다시 선택해 주세요.", 422)
        service.enter_result(case_id, report_ref=report_ref, report_date=form_date(report_date), rows=rows,
                             qualitative=dict(zip(qual_name, qual_value)), no_flagged=no_flagged == "1",
                             version=version, extra_confirmed=extra_confirmed == "1",
                             entered_by=actor.label if service.persistent else entered_by)
        audit(request, "UPDATE", "lab_result", subjects=[service.subject_of(case_id)])
    return case_redirect(case_id)


@router.post("/lab/cases/{case_id}/mark-critical", dependencies=[Csrf])
def mark_critical(request: Request, case_id: UUID, service: Service,
                  version: Annotated[int | None, Form()] = None, no_critical: Annotated[str, Form()] = "",
                  critical_items: Annotated[list[str], Form()] = (), marked_by: Annotated[str, Form()] = ""):
    actor = require(request, "lab.critical_mark")
    name = actor.label if service.persistent else marked_by
    items = list(critical_items)
    # 추가 선택은 시작 감사와 함께 먼저 커밋한다. 실패하거나 중단되면 예전 검토로 종결하지 않는다.
    try:
        with service.transaction():
            started = service.start_re_review(case_id, items, name, version=version, none=no_critical == "1")
            if started is not None:
                audit(request, "UPDATE", "lab_review_start", count=len(items), subjects=[service.subject_of(case_id)])
    except UserError:
        raise
    except Exception:
        raise UserError("재검토 시작을 확인하지 못했습니다. 종결을 중지하고 다시 조회해 담당자에게 알려 주세요.", 500) from None
    try:
        with service.transaction():
            service.mark_critical(case_id, items, name, version=started if started is not None else version,
                                  none=no_critical == "1")
            audit(request, "UPDATE", "lab_critical_mark", count=len(items), subjects=[service.subject_of(case_id)])
    except UserError:
        raise
    except Exception:
        if started is None:
            raise
        raise UserError("재검토 확정을 확인하지 못했습니다. 장부에서 미결 항목을 다시 조회해 주세요.", 500) from None
    return case_redirect(case_id)


@router.post("/lab/cases/{case_id}/report-critical", dependencies=[Csrf])
def report_critical(request: Request, case_id: UUID, service: Service,
                    version: Annotated[int | None, Form()] = None, reported_items: Annotated[list[str], Form()] = (),
                    reported_by: Annotated[str, Form()] = "", back: Annotated[str, Form()] = ""):
    actor = require(request, "ledger.result")
    with service.transaction():
        service.report_critical(case_id, actor.label if service.persistent else reported_by,
                                version=version, item_names=list(reported_items))
        audit(request, "UPDATE", "lab_critical_report", count=len(reported_items), subjects=[service.subject_of(case_id)])
    if back == "critical":
        return RedirectResponse("/critical?notice=reported", status_code=303)
    return case_redirect(case_id)


@router.post("/lab/cases/{case_id}/check", dependencies=[Csrf])
def check(request: Request, case_id: UUID, service: Service, checked_by: Annotated[str, Form()] = "",
          followup_note: Annotated[str, Form()] = "", version: Annotated[int | None, Form()] = None):
    actor = require(request, "ledger.result")
    service.check(case_id, actor.label if service.persistent else checked_by, followup_note, version=version,
                  on_checked=lambda chart: audit(request, "UPDATE", "lab_check", subjects=[chart]))
    return case_redirect(case_id)


@router.post("/lab/reset", dependencies=[Csrf])
def reset(service: Service):
    service.reset()
    return RedirectResponse("/lab", status_code=303)
