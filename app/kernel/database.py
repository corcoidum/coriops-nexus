"""동일 업무 안의 저장소·접속기록이 DB 연결과 commit/rollback을 공유한다."""

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field

from sqlalchemy.engine import Connection, Engine
from sqlalchemy.exc import DBAPIError

from .wait_limits import apply_limits, limit


@dataclass
class _Transaction:
    engine: Engine
    connection: Connection
    rollback_actions: list[Callable[[], None]] = field(default_factory=list)
    commit_actions: list[Callable[[], None]] = field(default_factory=list)


_current: ContextVar[_Transaction | None] = ContextVar("database_transaction", default=None)
# PostgreSQL이 COMMIT을 거부해 전부 취소했다고 볼 수 있는 응답만 둔다. 2B 엑셀 확정 판정과 같다.
COMMIT_REJECTED = frozenset({"P0001", "23503", "23505", "23514"})


@dataclass
class WriteOutcome:
    """요청 하나의 최상위 트랜잭션 결과. 증명하지 못하면 모두 결과 불명으로 둔다."""

    committed: bool = False
    unknown: bool = False
    rolled_back: bool = False

    @property
    def nothing_saved(self) -> bool:
        return self.rolled_back and not self.committed and not self.unknown


_outcome: ContextVar[WriteOutcome | None] = ContextVar("write_outcome", default=None)


def track_outcome() -> WriteOutcome:
    """요청 시작에서 한 번 부른다. 스레드풀에는 문맥이 복사되므로 같은 객체에 기록된다."""
    outcome = WriteOutcome()
    _outcome.set(outcome)
    return outcome


def _bound(engine: Engine) -> _Transaction | None:
    current = _current.get()
    if current is not None and current.engine is not engine:
        raise RuntimeError("TRANSACTION_ENGINE_MISMATCH")
    return current


def in_transaction(engine: Engine) -> bool:
    return _bound(engine) is not None


def on_rollback(action: Callable[[], None]) -> None:
    """DB와 함께 되돌려야 하는 이번 업무의 부수 효과만 등록한다."""
    current = _current.get()
    if current is not None:
        current.rollback_actions.append(action)


def after_commit(engine: Engine, action: Callable[[], None]) -> None:
    """최상위 커밋이 확인된 뒤에만 실행한다. 트랜잭션 밖에서는 등록할 수 없다."""
    current = _bound(engine)
    if current is None:
        raise RuntimeError("TRANSACTION_REQUIRED")
    current.commit_actions.append(action)


def _undo(current: _Transaction, start: int = 0) -> None:
    actions = current.rollback_actions[start:]
    del current.rollback_actions[start:]
    for action in reversed(actions):
        action()


@contextmanager
def transaction(engine: Engine) -> Iterator[Connection]:
    current = _bound(engine)
    if current is not None:
        start = len(current.rollback_actions)
        pending = len(current.commit_actions)
        try:
            # 규칙 실행 등에서 잡은 DB 오류가 바깥 업무까지 무효화하지 않도록 savepoint를 둔다.
            with current.connection.begin_nested():
                yield current.connection
        except BaseException:
            del current.commit_actions[pending:]
            _undo(current, start)
            raise
        return
    current = None
    body_error, connected, committing = None, False, False
    outcome = _outcome.get() or WriteOutcome()
    try:
        with engine.begin() as connection:
            current = _Transaction(engine, connection)
            token = _current.set(current)
            try:
                apply_limits(connection)
                yield connection
                if active := limit.get():
                    active.remaining_ms()
                committing = True
            except BaseException as error:
                body_error, connected = error, not connection.invalidated
                raise
            finally:
                _current.reset(token)
    except BaseException as error:
        if committing:
            # 연결 단절·서버 종료·분류 밖 오류는 COMMIT이 끝났는지 알 수 없다.
            rejected = (isinstance(error, DBAPIError) and not error.connection_invalidated
                        and getattr(error.orig, "sqlstate", None) in COMMIT_REJECTED)
        else:
            # COMMIT을 보내기 전이고 ROLLBACK까지 오류 없이 끝난 경우다. ROLLBACK이 실패하면 다른 예외로 바뀐다.
            rejected = current is None or (error is body_error and connected)
        outcome.rolled_back |= rejected
        outcome.unknown |= not rejected
        if current is not None:
            _undo(current)
        raise
    outcome.committed = True
    # 연결·ContextVar를 반환한 뒤 실행한다. 여기서 실패해도 확정된 업무를 되돌리지 않는다.
    for action in current.commit_actions:
        action()


@contextmanager
def connection(engine: Engine) -> Iterator[Connection]:
    current = _bound(engine)
    if current is not None:
        yield current.connection
    else:
        with engine.connect() as connected:
            apply_limits(connected)
            yield connected
