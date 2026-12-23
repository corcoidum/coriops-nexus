"""DB 장부 전용. 기존 업무 권한으로만 요청·교대 사실을 기록한다."""

from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import RedirectResponse

from app.kernel.form_requests import submitted_fields
from app.kernel.web import UserError, audit, check_csrf, render, require
from app.modules.screening_lab.dashboard import KST
from .service import ACTIONS, EVIDENCE, KINDS, REASONS, actions


router = APIRouter()
Domain = Literal["lab", "exam"]
LABELS = dict(kinds=KINDS, actions=ACTIONS, reasons=REASONS, evidence=EVIDENCE, kst=KST)


def permission(domain):
    return "lab.critical_mark" if domain == "lab" else "ledger.result"


@router.get("/corrections")
def queue(request: Request):
    require(request, "ledger.view")
    rows = request.app.state.corrections.queue()
    audit(request, "LIST", "correction_list", subjects=[t.chart for t, _ in rows])
    return render(request, "corrections.html", dict(LABELS, rows=rows))


@router.get("/corrections/{domain}/{key}")
def detail(request: Request, domain: Domain, key: UUID):
    actor = require(request, "ledger.view")
    service = request.app.state.corrections
    target, history = service.read(domain, key)
    audit(request, "VIEW", "correction_entry", subjects=[target.chart])
    permitted = actor.can(permission(domain))
    choices = actions(history, actor) if permitted else []
    form = service.issue(actor, target, history) if choices else None
    return render(request, "corrections.html", dict(LABELS, target=target, history=history,
                  permitted=permitted, choices=choices, form=form))


@router.post("/corrections/{domain}/{key}")
def submit(request: Request, domain: Domain, key: UUID, fields: Annotated[dict, Depends(submitted_fields)],
           csrf_token: Annotated[str, Form()] = ""):
    check_csrf(request, csrf_token)
    require(request, "ledger.view")
    actor = require(request, permission(domain))
    service = request.app.state.corrections
    path = f"/corrections/{domain}/{key}"
    try:
        service.submit(actor, domain, key, fields,
                       lambda chart, action, event: audit(request, "CREATE", "correction_" + action.lower(),
                                                          [chart], event_id=event))
        return RedirectResponse(path, 303)
    except UserError as error:
        failure = error
    except Exception:
        failure = UserError("미결 저장 여부를 확인할 수 없습니다.", 500)
    # 쓰기 트랜잭션 종료 후 실제 원접수만 재조회한다. 장애 중에는 수기 인계를 유지한다.
    request.state.correction_failure = True
    try:
        if service.recovery_target(actor, domain, key, fields):
            request.state.correction_path = path
    except Exception:
        pass
    raise failure from None
