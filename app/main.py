"""조직검체 장부 진입점.

CORIOPS_DATABASE_URL이 있으면 PostgreSQL에 저장하고 **개인 계정 로그인·접속기록이 항상 켜진다.**
없으면 합성 seed를 쓰는 메모리 시연이며 로그인 없이 '시연 사용자'로 동작한다.
원장 결재 전에는 실제 환자 자료를 넣지 않는다.
"""

from pathlib import Path
import os
import secrets
from time import monotonic

from anyio import CapacityLimiter
from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from starlette.concurrency import run_in_threadpool
from starlette.formparsers import MultiPartParser
from starlette.middleware.trustedhost import TrustedHostMiddleware

from app.modules.corrections.routes import router as correction_router
from app.modules.corrections.service import CorrectionService
from app.home import router as home_router
from app.routes_tasks import router as task_router
from app.task_dashboard import TaskDashboardService
from app.kernel.recall import RecallRegistry
from app.routes_recall import router as recall_router
from app.kernel.access_log import AccessLogger
from app.kernel.auth import AuthService
from app.kernel.database import track_outcome
from app.kernel.failures import Recovery, failure_page
from app.kernel.form_requests import FormJournal
from app.kernel.network import NetworkPolicy
from app.kernel.routes_auth import router as auth_router
from app.kernel.wait_limits import NotStarted, WaitLimit, limit, resolve_actor
from app.kernel.web import SESSION_COOKIE, UserError, demo_actor, same_origin
from app.kernel.tasks import PostgresTaskStore
from app.modules.endoscopy_pathology.ledger_db import PostgresStore
from app.modules.endoscopy_pathology.manual_dashboard import ManualDashboardService
from app.modules.endoscopy_pathology.routes_manual_dashboard import router
from app.modules.screening_lab.dashboard import LabDashboardService
from app.modules.screening_lab.store import PostgresLabStore
from app.modules.screening_lab.pdf_assist import PdfAssist
from app.modules.screening_lab.routes_pdf import router as pdf_router
from app.modules.screening_lab.routes_dashboard import router as lab_router


PUBLIC_PATHS = ("/login",)
PASSWORD_PATHS = ("/account/password", "/logout")


def default_service() -> ManualDashboardService:
    if os.environ.get("CORIOPS_DATABASE_URL"):
        store = PostgresStore()
        return ManualDashboardService(store=store, task_store=PostgresTaskStore(store._engine))
    return ManualDashboardService()


def create_app(service: ManualDashboardService | None = None, csrf_token: str | None = None,
               auth: AuthService | None = None, access_log: AccessLogger | None = None,
               lab_service: LabDashboardService | None = None, network: NetworkPolicy | None = None,
               *, synthetic_imports: bool = False) -> FastAPI:
    app = FastAPI(title="CoriOps Nexus · 조직검체 장부", docs_url=None, redoc_url=None, openapi_url=None)
    service = service or default_service()
    app.state.recovery = Recovery()
    app.add_api_route("/recovery/{key}", app.state.recovery.lookup, methods=["GET"])
    app.state.forms = FormJournal(service.engine if service.persistent else None, service.clock)
    app.state.dashboard_service = service
    output_auth = CapacityLimiter(service.maximum_outputs)
    manual_auth = CapacityLimiter(service.manual_writes["maximum_in_flight"])
    # 기본 기동·운영 설정에서는 저장용 엑셀 발급과 확정을 모두 닫는다. 격리 합성 시험만 명시적으로 연다.
    app.state.synthetic_imports = synthetic_imports and service.persistent
    app.state.task_service = TaskDashboardService(service.tasks, service.task_source, service.transaction)
    app.state.recalls = RecallRegistry(service.clock)
    app.state.recalls.register("ENDOSCOPY", service.recall_items)
    if service.persistent:
        # DB에 저장하는 한 로그인·접속기록을 끌 수 없다.
        engine = service.engine
        app.state.corrections = CorrectionService(app.state.forms)
        app.include_router(correction_router)
        app.state.auth = auth or AuthService(engine)
        app.state.access_log = access_log or AccessLogger(engine)
        # DB 모드에서는 허용 대역 밖의 접속을 끌 수 없다(고시 제6조①1호).
        app.state.network = network or NetworkPolicy.load()
    else:
        if os.environ.get("CORIOPS_NETWORK_MODE", "local") != "local" or (network and network.https_host):
            raise ValueError("HTTPS 리허설에는 로그인과 접속기록이 있는 DB 장부가 필요합니다.")
        app.state.auth, app.state.access_log, app.state.network = None, None, None
    # 환자·권한·접속기록과 같은 엔진을 써서 혈액 변경도 동일 트랜잭션에서 확정한다.
    app.state.lab_service = (LabDashboardService(clock=service.clock, store=PostgresLabStore(service.engine))
                             if service.persistent else (lab_service or LabDashboardService(clock=service.clock)))
    app.state.pdf_assist = PdfAssist(app.state.lab_service)
    # 업로드 엑셀이 임시 디스크 파일로 넘어가지 않게, 허용 크기까지 메모리에 둔다.
    MultiPartParser.spool_max_size = max(MultiPartParser.spool_max_size, service.max_upload_bytes + 64 * 1024)
    app.state.csrf_token = csrf_token or secrets.token_urlsafe(32)
    web = Path(__file__).parent / "web"
    app.state.templates = Jinja2Templates(directory=web / "templates")
    https_host = app.state.network.https_host if app.state.network else None
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=[https_host] if https_host else
                       ["127.0.0.1", "localhost", "testserver"])

    def error_page(request: Request, message: str, status_code: int):
        return app.state.templates.TemplateResponse(
            request=request, name="manual_error.html", context={"message": message, "status_code": status_code},
            status_code=status_code)

    @app.middleware("http")
    async def security(request: Request, call_next):
        network = app.state.network
        if network is not None:
            peer = request.client.host if request.client else "unknown"
            address, allowed = network.evaluate(peer, request.headers, request.method)
            request.state.client_ip = address
            if not allowed:
                # 거부도 접속기록에 남겨 유출 시도를 점검할 수 있게 한다(제6조①2호).
                await run_in_threadpool(app.state.access_log.record, actor_id=None, actor_label="anonymous",
                                        client_ip=address, action="DENIED", target_type="network",
                                        outcome="DENIED")
                if network.https_host:
                    return error_page(request, "업무 PC 또는 HTTPS 요청 출처를 확인할 수 없습니다.", 403)
                return error_page(request, "허용된 원내 업무 PC에서만 접속할 수 있습니다. 개인정보 책임자에게 문의하세요.", 403)
            if network.https_host:
                # 신뢰한 Caddy의 단일 HTTPS 요청임을 확인한 뒤에만 URL과 리다이렉트에 반영한다.
                request.scope["scheme"] = "https"
        if request.method == "POST" and not same_origin(request):
            return error_page(request, "다른 사이트에서 보낸 요청은 받지 않습니다.", 403)
        path = request.url.path
        if path.rstrip("/") in ("/ledger/excel", "/ledger/preview", "/ledger/reconcile") or path.startswith("/ledger/import/"):
            # 자동 슬래시 리다이렉트에도 이전 토큰이 반사되지 않게 먼저 거부한다.
            if "token" in request.query_params:
                return error_page(request, "이전 주소는 사용할 수 없습니다. 본인 세션에서 다시 대조하세요.", 410)
            if request.method == "POST" and path.rstrip("/") in ("/ledger/import/review", "/ledger/import/commit"):
                if request.headers.get("content-type", "").split(";")[0] != "application/x-www-form-urlencoded":
                    return error_page(request, "확인 양식을 다시 열어 주세요.", 422)
        if request.method == "POST" and path.startswith("/lab/pdf/"):
            # multipart이 파일을 임시 디스크로 넘기기 전에 요청 크기를 제한한다.
            length = request.headers.get("content-length", "")
            if not length.isdigit() or request.headers.get("transfer-encoding"):
                return error_page(request, "크기를 확인할 수 없는 PDF 요청입니다.", 411)
            limits = app.state.pdf_assist.limits
            if int(length) > limits["maximum_upload_bytes"] + limits["maximum_multipart_overhead_bytes"]:
                return error_page(request, "PDF 허용 크기를 초과했습니다.", 413)
        if app.state.auth is None:
            request.state.actor = demo_actor(app.state.csrf_token)
            return await call_next(request)
        token = request.cookies.get(SESSION_COOKIE, "")
        if token and request.method == "POST" and (request.state.manual_write or path == "/ledger/import/commit"):
            async with manual_auth:
                actor = await resolve_actor(app.state.auth.resolve, token)
        elif token and request.method == "POST" and path in ("/ledger/export", "/ledger/export/followups", "/ledger/paper/export"):
            # 출력 폭주 시 세션 갱신만으로 풀이 가득 차지 않게 한다. 인증 순번은 작업 스레드 밖에서 기다린다.
            async with output_auth:
                actor = await resolve_actor(app.state.auth.resolve, token)
        else:
            actor = await resolve_actor(app.state.auth.resolve, token) if token else None
        request.state.actor = actor
        if path.startswith("/static/") or path in PUBLIC_PATHS:
            return await call_next(request)
        if actor is None:
            if request.method == "GET":
                response = RedirectResponse("/login?notice=expired" if token else "/login", status_code=303)
                response.delete_cookie(SESSION_COOKIE, path="/", secure=True, httponly=True, samesite="strict")
                return response
            return error_page(request, "로그인이 필요합니다. 다시 로그인해 주세요.", 401)
        if actor.must_change_password and path not in PASSWORD_PATHS:
            return RedirectResponse("/account/password", status_code=303)
        return await call_next(request)

    @app.middleware("http")
    async def local_headers(request: Request, call_next):
        request.state.outcome = track_outcome()
        # 폼 파싱·인증·업무·감사에 같은 시한을 적용한다. 다른 요청은 기존 방식대로 기다린다.
        active = None
        path = request.scope["path"]
        request.state.manual_write = service.persistent and request.method == "POST" and (
            path in ("/ledger/register", "/ledger/handoff", "/ledger/bulk-decide") or path.startswith("/ledger/cases/"))
        if request.state.manual_write:
            waits = service.manual_writes
            # 수기 폼은 같은 세션에서 두 번 제출해도 완료 이력을 돌려준다. 인증 갱신도 제한 안에서 기다린다.
            active = WaitLimit(monotonic() + waits["request_ms"] / 1000, waits["lock_ms"], session_nowait=False)
        elif (service.persistent and request.method == "POST" and path.startswith("/lab/cases/")
                and path.rsplit("/", 1)[-1] in ("check", "mark-critical", "hold")):
            waits = app.state.lab_service.wait_ms
            active = WaitLimit(monotonic() + waits["request"] / 1000, waits["lock"])
        scope = limit.set(active)
        # ServerErrorMiddleware는 응답 후 예외를 다시 올린다. 그 안에서 인증·감사 실패까지 닫는다.
        try:
            response = await call_next(request)
        except NotStarted as error:
            outcome = request.state.outcome
            request.state.not_started = not (outcome.committed or outcome.unknown)
            response = failure_page(request, error, 503)
        except Exception as error:
            response = failure_page(request, error)
        finally:
            limit.reset(scope)
        response.headers["Cache-Control"] = "no-store"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "same-origin"  # no-referrer면 같은 사이트 POST의 Origin이 null이 된다
        response.headers["Content-Security-Policy"] = (
            "default-src 'none'; style-src 'self'; img-src 'self' data:; "
            "form-action 'self'; base-uri 'none'; frame-ancestors 'none'; connect-src 'none'"
        )
        if request.scope["path"] == "/lab":
            # 혈액 입력란 추가·삭제용 로컬 스크립트만 허용한다. 외부 통신은 계속 막는다.
            response.headers["Content-Security-Policy"] += "; script-src 'self'"
        return response

    @app.exception_handler(UserError)
    async def user_error(request: Request, error: UserError):
        if error.status_code >= 500:
            return failure_page(request, error, error.status_code)
        return error_page(request, error.message, error.status_code)

    @app.exception_handler(RequestValidationError)
    async def validation_error(request: Request, error: RequestValidationError):
        # 제출 내용을 에러 화면·로그에 되비추지 않는다.
        return error_page(request, "입력 형식을 확인해 주세요.", 422)

    app.mount("/static", StaticFiles(directory=web / "static"), name="static")
    app.include_router(auth_router)
    app.include_router(home_router)
    app.include_router(task_router)
    app.include_router(recall_router)
    app.include_router(router)
    if app.state.lab_service is not None:
        app.include_router(lab_router)
        app.include_router(pdf_router)
    return app


app = create_app()
