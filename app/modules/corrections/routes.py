"""DB 장부 전용. 기존 업무 권한으로만 요청·교대 사실을 기록한다."""

import logging
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import RedirectResponse

from app.kernel.form_requests import submitted_fields
from app.kernel.web import SESSION_COOKIE, UserError, audit, check_csrf, render, require
from app.modules.screening_lab.dashboard import KST
from .closing import snapshot
from .service import ACTIONS, EVIDENCE, KINDS, REASONS, actions


router = APIRouter()
Domain = Literal["lab", "exam"]
LABELS = dict(kinds=KINDS, actions=ACTIONS, reasons=REASONS, evidence=EVIDENCE, kst=KST)


def permission(domain):
    return "lab.critical_mark" if domain == "lab" else "ledger.result"


@router.get("/ledger/closing")
def closing(request: Request, start: str = "", end: str = "", prior: UUID | None = None):
    from app.modules.endoscopy_pathology.manual_dashboard import form_date

    actor = require(request, "ledger.view")
    service = request.app.state.corrections
    today = service.forms.clock.now().astimezone(KST).date().isoformat()
    if not start and not end:
        start = end = today
    if set(request.query_params) - {"start", "end", "prior"} or any(
            len(request.query_params.getlist(k)) > 1 for k in request.query_params):
        raise UserError("검색 조건 없이 기간 전체를 대조하세요.", 422)
    for day in (start, end):
        if not form_date(day) or form_date(day).isoformat() != day:
            raise UserError("시작일과 종료일을 확인하세요.", 422)
    try:
        data = snapshot(service, actor, start, end,
                        lambda subjects, key: audit(request, "LIST", "closing", subjects, outcome=key), prior)
        # REPEATABLE READ를 종료한 뒤 새 연결에서 대기 중 바뀐 세션과 권한을 본다.
        if not request.app.state.auth.still_authorized(request.cookies.get(SESSION_COOKIE, ""), actor, "ledger.view"):
            raise UserError("로그인 상태와 장부 조회 권한을 확인하세요.", 403)
        return render(request, "closing.html", dict(data, kst=KST))
    except UserError:
        raise
    except Exception as error:
        logging.getLogger(__name__).error("CLOSE_CHECK %s", type(error).__name__)
        raise UserError("마감 대조 기록을 확인할 수 없습니다. 마감 보류를 유지하세요.", 500) from None


@router.get("/corrections")
def queue(request: Request):
    actor = require(request, "ledger.view")
    rows = [(target, last) for target, last in request.app.state.corrections.queue()
            if actor.can(permission(target.domain))]
    audit(request, "LIST", "correction_list", subjects=[t.chart for t, _ in rows])
    restricted = not any(actor.can(permission(kind)) for kind in ("lab", "exam"))
    return render(request, "corrections.html", dict(LABELS, rows=rows, restricted=restricted))


@router.get("/corrections/{domain}/{key}")
def detail(request: Request, domain: Domain, key: UUID, prior: UUID | None = None):
    actor = require(request, "ledger.view")
    require(request, permission(domain))
    service = request.app.state.corrections
    version = service.recovery_version(actor, domain, key, prior) if prior else None
    if prior and version is None:
        raise UserError("이 계정과 원접수에서 제출 번호를 확인할 수 없습니다.", 409)
    target, history = service.read(domain, key)
    audit(request, "VIEW", "correction_entry", subjects=[target.chart])
    choices = actions(history, actor) if not prior and "INCOMPLETE" not in target.basis["flags"] else []
    form = service.issue(actor, target, history) if choices else None
    return render(request, "corrections.html", dict(LABELS, target=target, history=history,
                  prior=prior, prior_version=version, recorded=any(e.id == prior for e in history),
                  choices=choices, form=form))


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
    try:
        prior = UUID(fields["request_id"][0])
        version = service.recovery_version(actor, domain, key, prior)
        if version is not None:
            request.state.correction_path = f"{path}?prior={prior}"
            request.state.correction_ref = (key, version, prior)
    except Exception:
        pass
    raise failure from None
