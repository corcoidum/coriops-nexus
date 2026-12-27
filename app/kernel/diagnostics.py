"""장부 서버의 오류 기록. 원문·예외 인수·traceback은 로거에 넘기지 않는다."""

from datetime import datetime, timezone
import logging
import secrets

from sqlalchemy.exc import DBAPIError


SQLSTATES = frozenset({"23502", "23503", "23505", "23514", "40001", "40P01", "42501", "55P03", "57014", "57P01",
                       "P0001"})
KINDS = frozenset({
    "RuntimeError", "ValueError", "TypeError", "KeyError", "AttributeError", "OSError", "ConnectionError",
    "TimeoutError", "OperationalError", "ProgrammingError", "IntegrityError", "InternalError", "DatabaseError",
    "DBAPIError", "DataError", "InterfaceError", "StatementError", "UserError", "DashboardError",
})
logger = logging.getLogger(__name__)


def kind(error: BaseException) -> str:
    name = type(error).__name__
    return name if name in KINDS else "Exception"


def diagnostic(stage: str, error: BaseException | None) -> str:
    number = secrets.token_hex(12)
    state = getattr(error.orig, "sqlstate", None) if isinstance(error, DBAPIError) else None
    logger.error("%s %s %s %s %s", datetime.now(timezone.utc).isoformat(), stage, kind(error) if error else "Exception",
                 state if type(state) is str and state in SQLSTATES else "-", number)
    return number


class ServerFilter(logging.Filter):
    """서버 전용. 프레임워크·파서·연결 풀 자체의 오류에도 요청이나 DB 상세가 섞일 수 있다."""

    def filter(self, record: logging.LogRecord) -> bool:
        if record.name == __name__:
            return True
        if record.levelno >= logging.WARNING:
            diagnostic("SERVER", record.exc_info[1] if record.exc_info else None)
        return False


def protect_server_logs() -> None:
    # 독립 서버 프로세스에서만 설치한다. Uvicorn의 기본 설정으로 덮어쓰지 않는다.
    handler = logging.StreamHandler()
    handler.addFilter(ServerFilter())
    logging.basicConfig(handlers=[handler], format="%(message)s", force=True)
    logging.captureWarnings(True)
