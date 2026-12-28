"""혈액검체 탭의 HTTP 입력을 검증하고 업무 변경을 서비스에 위임한다.

시연·DB 모드에 조립된다(app/main.py). 권한·접속기록은 공통 경계를 사용한다.
"""

from contextlib import contextmanager
from datetime import date
from itertools import zip_longest
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import RedirectResponse

from app.kernel.auth import Actor
from app.kernel.form_requests import submitted_fields
from app.kernel.wait_limits import NotStarted, limited_worker
from app.kernel.web import UserError, audit, check_csrf, render, require

from .dashboard import LabDashboardService


router = APIRouter()


async def service(request: Request) -> LabDashboardService:
    return request.app.state.lab_service


async def csrf(request: Request, csrf_token: Annotated[str, Form()] = "") -> None:
    check_csrf(request, csrf_token)


Service = Annotated[LabDashboardService, Depends(service)]
Csrf = Depends(csrf)
UNKNOWN_GUIDE = (
    "500·무응답은 미저장으로 단정할 수 없습니다. 자동 재전송하지 말고 종결을 중지하세요. "
    "담당자와 공유하고 수기 중지대장에 인수를 확인하세요. 최신 회차·버전·이력, 독립 원본과 권한자의 감사 기록을 대조하세요. "
)
STOP_GUIDE = (
    UNKNOWN_GUIDE + "재검토 시작 기록이 없을 때만 대조 후 권한자가 재제출하고, 시작만 저장됐다면 기존 미결에서 재개하세요. "
    "불명 상태가 계속되면 회차 보류를 등록하세요. 저장되지 않은 의도는 앱이 차단할 수 없습니다."
)


@contextmanager
def case_action(request: Request, service: Service, actor: Actor, case_id: UUID | None = None, *,
                preview_token: str | None = None):
    """업무 권한 확인 뒤에만 사용한다. 실패한 쓰기와 감사 트랜잭션이 먼저 닫혀야 한다."""
    try:
        yield
        return
    except NotStarted:
        raise
    except UserError as error:
        if error.status_code in (401, 403, 404, 410):
            raise
        failure = error
    except Exception as cause:
        failure = UserError("저장 여부를 확인하지 못했습니다. " + UNKNOWN_GUIDE, 500)
        failure.__cause__ = cause

    # 검증 전 입력이나 Referer를 링크로 쓰지 않는다. 종결 선점보다 먼저 조회하면 안 된다.
    request.state.lab_failure = failure.status_code
    if actor.can("ledger.view"):
        try:
            if preview_token is not None:
                # 토큰을 회차로 간주하지 않는다. 이 세션의 유효한 미리보기만 다시 대조한다.
                case_id = request.app.state.pdf_assist.get(preview_token, actor).case_id
            if case_id is not None:
                request.state.lab_case_id = service.known_id(case_id)
                request.state.recovery_path = f"/lab?selected_id={request.state.lab_case_id}"
        except Exception:
            # DB 장애가 계속되면 원래 오류와 중지 지침만 보여 준다.
            pass
    raise failure


def case_redirect(case_id: UUID) -> RedirectResponse:
    return RedirectResponse(f"/lab?selected_id={case_id}", status_code=303)


@router.get("/lab")
def lab_dashboard(request: Request, service: Service, stage: str = "ALL", selected_id: UUID | None = None,
                  new: bool = False, resume: bool = False):
    if stage == "CRITICAL_PENDING":
        require(request, "ledger.view")
        if selected_id is not None and service.known_id(selected_id) is None:
            raise UserError("접수 항목을 찾을 수 없습니다.", 404)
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
    if selected_id is not None and context["selected"] is None:
        # snapshot이 존재를 확인한 회차다. 필터의 첫 행이나 다른 단계의 폼을 대신 열지 않는다.
        return render(request, "manual_error.html", {
            "message": "선택한 회차가 현재 목록에 없습니다. 같은 회차의 최신 상태를 다시 조회해 주세요.",
            "lab_case_id": selected_id,
        }, status_code=422)
    if new and actor.can("ledger.register"):
        context["intake_request"] = request.app.state.forms.issue(actor.staff_id, "LAB")
    context.update(critical_view=critical_view, notice=notice, new=new, stop_guide=STOP_GUIDE)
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
    require(request, "ledger.view")  # 기존 후보를 표시하거나 확인하려면 조회 권한도 필요하다.
    with service.transaction():
        submission = request.app.state.forms.begin(actor.staff_id, "LAB", fields)
        if submission.result_id:
            return case_redirect(submission.result_id)
        # 구버전 완료 요청은 위에서 그대로 조회한다. 신규 HTTP 접수는 원의뢰 회차가 필요하다.
        if intake_id is None or intake_id.int == 0:
            raise UserError("원의뢰 회차 UUID를 확인해 주세요.", 422)
        day = form_date(received_date)
        case_id = service.register(chart_no=chart_no, patient_name=patient_name, received_date=day,
                                   exam_kinds=list(exam_kinds), sex=sex, age=age, intake_id=intake_id,
                                   report_ref=report_ref, registered_by=actor.label, submission=submission)
        if case_id is not None:
            submission.complete(case_id)
            audit(request, "CREATE", "lab_entry", subjects=[service.subject_of(case_id)])
            return case_redirect(case_id)
    summary = " · ".join(dict.fromkeys(exam_kinds)) + (" · 번호 대조 완료" if report_ref.strip() else " · 번호 대조 전")
    return submission.prompt(request, "/lab", ledger="혈액 장부", chart_no=chart_no, day=day,
                             summary=summary, audit_target="lab_list", reference=intake_id)


@router.post("/lab/cases/{case_id}/bind-order", dependencies=[Csrf])
def bind_order(request: Request, case_id: UUID, service: Service, report_ref: Annotated[str, Form()] = "",
               version: Annotated[int | None, Form()] = None):
    actor = require(request, "ledger.result")
    with case_action(request, service, actor, case_id), service.result_transaction(case_id):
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
    with case_action(request, service, actor, case_id):
        if len(qual_name) != len(qual_value) or len(set(qual_name)) != len(qual_name):
            raise UserError("간염 항목과 결과를 다시 대조해 주세요.", 422)
        rows = [(name or "", value or "", flag or "") for name, value, flag in zip_longest(item_name, item_value, item_flag)]
        with service.result_transaction(case_id):
            record = service.case(case_id).record
            if form_date(received_date) != record.received_date or sorted(exam_kinds) != sorted(record.exam_kinds):
                raise UserError("원의뢰의 원내 접수일·분류가 일치하지 않습니다. 원의뢰 회차를 다시 선택해 주세요.", 422)
            service.enter_result(case_id, report_ref=report_ref, report_date=form_date(report_date), rows=rows,
                                 qualitative=dict(zip(qual_name, qual_value)), no_flagged=no_flagged == "1",
                                 version=version, extra_confirmed=extra_confirmed == "1",
                                 entered_by=actor.label if service.persistent else entered_by)
            audit(request, "UPDATE", "lab_result", subjects=[service.subject_of(case_id)])
    return case_redirect(case_id)


@router.post("/lab/cases/{case_id}/mark-critical", dependencies=[Csrf])
@limited_worker
def mark_critical(request: Request, case_id: UUID, service: Service,
                  version: Annotated[int | None, Form()] = None, no_critical: Annotated[str, Form()] = "",
                  critical_items: Annotated[list[str], Form()] = (), marked_by: Annotated[str, Form()] = ""):
    actor = require(request, "lab.critical_mark")
    with case_action(request, service, actor, case_id):
        name = actor.label if service.persistent else marked_by
        items = list(critical_items)
        # 추가 선택은 시작 감사와 함께 먼저 커밋한다. 실패하거나 중단되면 예전 검토로 종결하지 않는다.
        try:
            with service.transaction():
                started = service.start_re_review(case_id, items, name, version=version, none=no_critical == "1")
                if started is not None and started != version:
                    audit(request, "UPDATE", "lab_review_start", count=len(items), subjects=[service.subject_of(case_id)])
        except (NotStarted, UserError):
            raise
        except Exception:
            raise UserError("재검토 시작을 확인하지 못했습니다. " + STOP_GUIDE, 500) from None
        try:
            with service.transaction():
                service.mark_critical(case_id, items, name, version=started if started is not None else version,
                                      none=no_critical == "1")
                audit(request, "UPDATE", "lab_critical_mark", count=len(items), subjects=[service.subject_of(case_id)])
        except UserError:
            raise
        except Exception:
            if started is None:
                raise UserError("최초 검토 확정을 확인하지 못했습니다. " + UNKNOWN_GUIDE
                                + "미검토 상태와 확정 기록이 없음을 확인한 뒤에만 권한자가 다시 검토하세요.", 500) from None
            raise UserError("재검토 확정을 확인하지 못했습니다. " + STOP_GUIDE, 500) from None
    return case_redirect(case_id)


@router.post("/lab/cases/{case_id}/hold", dependencies=[Csrf])
@limited_worker
def place_hold(request: Request, case_id: UUID, service: Service, reason: Annotated[str, Form()] = "",
               confirmed: Annotated[str, Form()] = "", version: Annotated[int | None, Form()] = None):
    actor = require(request, "lab.critical_mark")
    with case_action(request, service, actor, case_id):
        try:
            with service.transaction():
                service.place_hold(case_id, reason, actor.label, version=version, confirmed=confirmed == "1",
                                   on_saved=lambda chart, key, outcome: audit(
                                       request, "CREATE", "lab_hold", subjects=[chart], outcome=outcome, event_id=key))
        except (NotStarted, UserError):
            raise
        except Exception:
            raise UserError("보류 저장 여부가 불명확합니다. " + UNKNOWN_GUIDE, 500) from None
    return case_redirect(case_id)


@router.post("/lab/cases/{case_id}/report-critical", dependencies=[Csrf])
def report_critical(request: Request, case_id: UUID, service: Service,
                    version: Annotated[int | None, Form()] = None, reported_items: Annotated[list[str], Form()] = (),
                    reported_by: Annotated[str, Form()] = "", back: Annotated[str, Form()] = ""):
    actor = require(request, "ledger.result")
    with case_action(request, service, actor, case_id):
        with service.transaction():
            service.report_critical(case_id, actor.label if service.persistent else reported_by,
                                    version=version, item_names=list(reported_items))
            audit(request, "UPDATE", "lab_critical_report", count=len(reported_items), subjects=[service.subject_of(case_id)])
        if back == "critical":
            return RedirectResponse("/critical?notice=reported", status_code=303)
    return case_redirect(case_id)


@router.post("/lab/cases/{case_id}/check", dependencies=[Csrf])
@limited_worker
def check(request: Request, case_id: UUID, service: Service, checked_by: Annotated[str, Form()] = "",
          followup_note: Annotated[str, Form()] = "", version: Annotated[int | None, Form()] = None):
    actor = require(request, "ledger.result")
    with case_action(request, service, actor, case_id):
        service.check(case_id, actor.label if service.persistent else checked_by, followup_note, version=version,
                      on_checked=lambda chart: audit(request, "UPDATE", "lab_check", subjects=[chart]))
    return case_redirect(case_id)


@router.post("/lab/reset", dependencies=[Csrf])
def reset(service: Service):
    service.reset()
    return RedirectResponse("/lab", status_code=303)
