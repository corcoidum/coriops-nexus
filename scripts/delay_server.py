"""4C 합성 시험 서버. 표준 입력으로만 대기 원인을 만들고 ASGI 도착·자원 반환을 계측한다."""

import asyncio
import json
import os
import re
import sys
from threading import Event
from time import monotonic_ns, sleep

import anyio
from sqlalchemy import event
import uvicorn

from app.kernel.diagnostics import protect_server_logs
from app.ledger_server import block_outbound_sockets, check_runtime, database_address


async def main():
    if (not re.fullmatch("nx-close-[a-f0-9]{12}", os.getenv("SYNTHETIC_PROBE", ""))
            or [os.getenv(k) for k in ("PGHOST", "PGDATABASE", "PGUSER")] != ["db", "rehearsal", "nexus_app"]):
        raise RuntimeError("SYNTHETIC_ONLY")
    block_outbound_sockets(*database_address())
    check_runtime()
    from app.main import app as default_app, create_app
    imports = sys.argv[2:] == ["imports"]
    app = create_app(synthetic_imports=True) if imports else default_app

    pool = app.state.dashboard_service.engine.pool
    limiter = anyio.to_thread.current_default_thread_limiter()
    times = {}
    if imports:
        from scripts.ledger_wait_probe import instrument
        instrument(app.state.dashboard_service, times)
    get = pool._pool.get
    service = app.state.lab_service
    check = service.check
    record = app.state.access_log.record

    def lose_result_reply(**kwargs):
        from app.kernel.database import after_commit

        def lost():
            raise ConnectionError("SYNTHETIC_AFTER_RESULT")

        record(**kwargs)
        if kwargs["target_type"] == "ledger_result":
            after_commit(app.state.dashboard_service.engine, lost)

    def lose_publication_reply(**kwargs):
        record(**kwargs)
        if kwargs["action"] == "EXPORT_FILE":
            raise ConnectionError("SYNTHETIC_AFTER_PUBLICATION")

    @event.listens_for(app.state.dashboard_service.engine, "handle_error")
    def observe_session_conflict(context):
        # SQL 원문과 인수는 내보내지 않는다. 시간 초과로 같은 503을 받은 경우와 구별한다.
        if (context.statement == "LOCK TABLE auth_sessions IN ROW EXCLUSIVE MODE NOWAIT"
                and getattr(context.original_exception, "sqlstate", None) == "55P03"):
            times["session_nowait"] = monotonic_ns()

    def after_commit(*args, **kwargs):
        check(*args, **kwargs)
        raise ConnectionError("SYNTHETIC_AFTER_COMMIT")

    def expired(*args, **kwargs):
        # 감사까지 마친 뒤 COMMIT 직전에 합성 시한을 넘긴다.
        audit = kwargs["on_checked"]

        def slow(chart):
            audit(chart)
            sleep(service.wait_ms["request"] / 1000)

        kwargs["on_checked"] = slow
        return check(*args, **kwargs)

    def observed_get(block=True, timeout=None):
        if block and pool._pool.empty():
            times.setdefault("pool_full", monotonic_ns())
        return get(block, timeout)

    pool._pool.get = observed_get

    async def observed(scope, receive, send):
        if scope["type"] == "http" and scope["path"].endswith("/check"):
            times["arrival"] = monotonic_ns()
        await app(scope, receive, send)

    server = uvicorn.Server(uvicorn.Config(observed, host="127.0.0.1", port=int(sys.argv[1]), access_log=False,
                                           log_config=None, proxy_headers=False))
    task = asyncio.create_task(server.serve())
    while not server.started:
        assert not task.done()
        await asyncio.sleep(.01)
    print("READY", flush=True)
    workers, connections = [], []
    done = Event()
    locked = False

    async def release():
        nonlocal locked
        if locked:
            service._lock.release()
            locked = False
        while connections:
            connections.pop().close()
        done.set()
        await asyncio.gather(*workers)
        workers.clear()

    try:
        while command := (await asyncio.to_thread(sys.stdin.readline)).strip():
            if command in ("pool", "worker", "control"):
                times.clear()
                if command == "pool":
                    while pool.checkedout() < pool.size() + pool._max_overflow:
                        connections.append(app.state.dashboard_service.engine.connect())
                if command == "worker":
                    done.clear()
                    for _ in range(limiter.total_tokens):
                        workers.append(asyncio.create_task(anyio.to_thread.run_sync(done.wait)))
                    while limiter.available_tokens:
                        await asyncio.sleep(.001)
            elif command == "service":
                locked = service._lock.acquire(blocking=False)
                assert locked
            elif command == "expired":
                service.check = expired
            elif command == "unknown":
                service.check = after_commit
            elif command == "result_unknown" and imports:
                app.state.access_log.record = lose_result_reply
            elif command == "output_unknown":
                app.state.access_log.record = lose_publication_reply
            elif command == "release":
                app.state.access_log.record = record
                service.check = check
                await release()
            else:
                assert command == "status"
            stats = limiter.statistics()
            print(json.dumps(dict(times=times, queued=stats.tasks_waiting, borrowed=stats.borrowed_tokens,
                                  held=len(connections), reserved=len(workers), used=pool.checkedout())), flush=True)
    finally:
        await release()
        server.should_exit = True
        await task


if __name__ == "__main__":
    protect_server_logs()
    asyncio.run(main())
