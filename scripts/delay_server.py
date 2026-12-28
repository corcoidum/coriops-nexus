"""4C 합성 시험 서버. 표준 입력으로만 대기 원인을 만들고 ASGI 도착·자원 반환을 계측한다."""

import asyncio
import json
import os
import re
import sys
from time import monotonic_ns

import anyio
import uvicorn

from app.kernel.diagnostics import protect_server_logs
from app.ledger_server import block_outbound_sockets, check_runtime, database_address


async def main():
    if (not re.fullmatch("nx-close-[a-f0-9]{12}", os.getenv("SYNTHETIC_PROBE", ""))
            or [os.getenv(k) for k in ("PGHOST", "PGDATABASE", "PGUSER")] != ["db", "rehearsal", "nexus_app"]):
        raise RuntimeError("SYNTHETIC_ONLY")
    block_outbound_sockets(*database_address())
    check_runtime()
    from app.main import app

    pool = app.state.dashboard_service.engine.pool
    limiter = anyio.to_thread.current_default_thread_limiter()
    times = {}
    get = pool._pool.get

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
    tokens, connections = [], []

    def release():
        while connections:
            connections.pop().close()
        while tokens:
            limiter.release_on_behalf_of(tokens.pop())

    try:
        while command := (await asyncio.to_thread(sys.stdin.readline)).strip():
            if command in ("pool", "worker", "control"):
                times.clear()
                if command == "pool":
                    while pool.checkedout() < pool.size() + pool._max_overflow:
                        connections.append(app.state.dashboard_service.engine.connect())
                if command == "worker":
                    while limiter.available_tokens:
                        tokens.append(object())
                        limiter.acquire_on_behalf_of_nowait(tokens[-1])
            elif command == "release":
                release()
            else:
                assert command == "status"
            stats = limiter.statistics()
            print(json.dumps(dict(times=times, queued=stats.tasks_waiting, borrowed=stats.borrowed_tokens,
                                  held=len(connections), reserved=len(tokens), used=pool.checkedout())), flush=True)
    finally:
        release()
        server.should_exit = True
        await task


if __name__ == "__main__":
    protect_server_logs()
    asyncio.run(main())
