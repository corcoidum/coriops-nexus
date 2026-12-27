"""오류 화면에는 서버가 만든 번호와 고정 안내만 전달한다."""

from collections import OrderedDict
from hashlib import sha256
import secrets
from time import monotonic

from fastapi import Request
from fastapi.responses import HTMLResponse, RedirectResponse

from .diagnostics import diagnostic
from .web import UserError, require


class Recovery:
    """같은 로그인에서 검증된 GET으로만 복귀한다. 재시작·만료 시에는 수기 대조를 유지한다."""

    def __init__(self):
        # 추가·조회는 이벤트 루프에서만 수행한다. 번호만 알아서는 원회차를 조회할 수 없다.
        self.links = OrderedDict()

    def remember(self, request: Request) -> str | None:
        # 업무 모듈이 원접수를 확인한 뒤에만 정한 주소다. 오류번호는 로그 찾기용이라 URL에 쓰지 않는다.
        state = request.state
        path = getattr(state, "recovery_path", None)
        if not path or not getattr(state, "actor", None) or state.actor.demo:
            return None
        key = secrets.token_hex(12)
        owner = sha256(state.actor.csrf_token.encode()).digest()
        expiry = monotonic() + request.app.state.auth.policy.idle_minutes * 60
        self.links[key] = (expiry, owner, path)
        while len(self.links) > 256:
            self.links.popitem(last=False)
        return key

    async def lookup(self, request: Request, key: str):
        actor = require(request, "ledger.view")
        entry = self.links.get(key)
        if (not entry or monotonic() >= entry[0] or
                entry[1] != sha256(actor.csrf_token.encode()).digest()):
            raise UserError("복귀 정보를 확인할 수 없습니다. 재전송을 중지하고 담당자와 원장부를 대조하세요.", 410)
        # 목적지에서도 기존 조회 권한·회차·제출 번호 소유 여부를 다시 검사한다.
        return RedirectResponse(entry[2], 303)


def failure_page(request: Request, error: Exception, status: int = 500):
    # URL이나 사용자가 넣은 작업명이 아닌 등록된 엔드포인트만 쓴다.
    endpoint = request.scope.get("endpoint")
    stage = getattr(request.state, "stage", getattr(endpoint, "__name__", "request").upper())
    message = None
    if isinstance(error, UserError):
        # 500대 UserError는 코드에 적힌 고정 안내다. 원인 예외의 문구는 화면으로 옮기지 않는다.
        message = error.message
        error = error.__cause__ or error.__context__ or error
    number = diagnostic(getattr(error, "_failed_stage", stage), error)
    recovery = request.app.state.recovery.remember(request)
    outcome = getattr(request.state, "outcome", None)
    try:
        return request.app.state.templates.TemplateResponse(
            request=request, name="failure.html", status_code=status,
            context={"number": number, "recovery": recovery, "message": message,
                     "nothing_saved": bool(outcome and outcome.nothing_saved)})
    except Exception:
        # 템플릿 자체가 실패하더라도 Uvicorn까지 예외를 보내지 않는다.
        return HTMLResponse(f'<h1>오류번호 {number}</h1><p>재전송 중지 · 담당자와 원기록을 재조회하세요.</p>'
                            '<a href="/">첫 화면</a>', status_code=status)
