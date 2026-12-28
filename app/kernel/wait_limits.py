"""선택한 요청만 작업·연결 대기열을 거부하고, DB 대기는 해당 트랜잭션에서만 제한한다."""

from contextvars import ContextVar
from dataclasses import dataclass
from functools import partial, wraps
from math import ceil
from time import monotonic

from anyio import CapacityLimiter, WouldBlock, to_thread
from sqlalchemy import create_engine, event
from sqlalchemy.engine import Connection, Engine
from sqlalchemy.exc import DBAPIError, TimeoutError as PoolTimeout
from sqlalchemy.pool import QueuePool
from sqlalchemy.util.queue import Queue
from starlette.concurrency import run_in_threadpool


@dataclass(frozen=True)
class WaitLimit:
    deadline: float
    lock_ms: int
    session_nowait: bool = True

    def remaining_ms(self) -> int:
        remaining = int((self.deadline - monotonic()) * 1000)
        if remaining <= 0:  # PostgreSQL의 0은 제한 해제다.
            raise TimeoutError("REQUEST_EXPIRED")
        return remaining


limit: ContextVar[WaitLimit | None] = ContextVar("wait_limit", default=None)


class _RequestQueue(Queue):
    def get(self, block=True, timeout=None):
        # SQLAlchemy 2.0.36 QueuePool이 초과 연결까지 소진한 경우에만 block=True다.
        # 가용량을 미리 세면 검사 직후 다른 요청이 마지막 연결을 가져갈 수 있다.
        if block and limit.get() is not None:
            timeout = 0
        return super().get(block, timeout)


class RequestPool(QueuePool):
    _queue_class = _RequestQueue


def request_engine(url: str) -> Engine:
    engine = create_engine(url, poolclass=RequestPool, pool_pre_ping=True, hide_parameters=True)

    @event.listens_for(engine, "do_connect")
    def bound_connect(dialect, record, args, params):
        if active := limit.get():
            # 공유 접속 인수는 바꾸지 않는다. libpq 접속 제한은 초 단위이며 더 짧은 기존 제한을 보존한다.
            seconds = ceil(active.remaining_ms() / 1000)
            existing = int(params.get("connect_timeout") or 0)
            return dialect.connect(*args, **dict(params, connect_timeout=min(existing, seconds) if existing else seconds))

    return engine


def apply_limits(db: Connection) -> None:
    if active := limit.get():
        remaining = active.remaining_ms()
        # 두 설정의 pg_settings 단위는 ms다. 더 짧은 기존 제한은 유지하고 트랜잭션 종료 시 복귀한다.
        db.exec_driver_sql("""
            SELECT set_config(name, least(NULLIF(setting::int, 0),
                CASE name WHEN 'lock_timeout' THEN %s ELSE %s END)::text, true)
            FROM pg_settings WHERE name IN ('lock_timeout', 'statement_timeout')
        """, (min(active.lock_ms, remaining), remaining))


class NotStarted(Exception):
    """인증 또는 작업 배정 단계에서 종료. 업무 함수는 실행하지 않았다."""


async def run_worker(func, *args, **kwargs):
    active = limit.get()
    if active is None:
        return await run_in_threadpool(func, *args, **kwargs)
    workers = to_thread.current_default_thread_limiter()
    try:
        active.remaining_ms()
        workers.acquire_nowait()
    except (TimeoutError, WouldBlock) as error:
        raise NotStarted from error
    try:
        # 공용 토큰을 이미 확보했다. 같은 토큰을 다시 기다리거나 실행 중인 작업을 버리지 않는다.
        return await to_thread.run_sync(partial(func, *args, **kwargs), limiter=CapacityLimiter(1))
    finally:
        workers.release()


async def resolve_actor(resolve, token):
    try:
        return await run_worker(resolve, token)
    except (TimeoutError, PoolTimeout, DBAPIError) as error:
        if limit.get() is None:
            raise
        raise NotStarted from error


def limited_worker(func):
    @wraps(func)
    async def endpoint(**kwargs):
        return await run_worker(func, **kwargs)

    return endpoint
