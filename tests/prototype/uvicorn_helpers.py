"""단일 이벤트 루프에서 합성 HTTP 요청의 송신·ASGI 진입·응답 순서를 관찰한다."""

from contextlib import contextmanager
from http.client import HTTPConnection
from threading import Thread
import time
from urllib.parse import urlencode

import httpx
import uvicorn

from app.kernel.web import SESSION_COOKIE


@contextmanager
def loopback_server(app, times, listener):
    async def observed(scope, receive, send):
        if scope["type"] == "http":
            if scope["path"].endswith("/check"):
                times.setdefault("check_asgi", time.monotonic_ns())
            if scope["path"] == "/login" and scope["method"] == "GET":
                times.setdefault("login_asgi", time.monotonic_ns())
        await app(scope, receive, send)

    config = uvicorn.Config(observed, lifespan="off", access_log=False, log_config=None, proxy_headers=False)
    server = uvicorn.Server(config)
    port = listener.getsockname()[1]
    thread = Thread(target=server.run, kwargs={"sockets": [listener]}, daemon=True)
    thread.start()
    try:
        deadline = time.monotonic() + 10
        while not server.started:
            assert thread.is_alive() and time.monotonic() < deadline
            time.sleep(0.01)
        yield f"http://127.0.0.1:{port}"
    finally:
        server.should_exit = True
        thread.join(timeout=10)
        assert not thread.is_alive()


@contextmanager
def loopback_client(url, username=None, password=None):
    with httpx.Client(base_url=url, trust_env=False, timeout=20) as client:
        if username:
            response = client.post("/login", data={"username": username, "password": password})
            assert response.status_code == 303
            # 합성 루프백 HTTP에만 실제 로그인으로 받은 Secure 쿠키를 전달한다. 앱 설정은 유지한다.
            client.headers["Cookie"] = f"{SESSION_COOKIE}={response.cookies[SESSION_COOKIE]}"
        yield client


def check_once(client, path, form, times):
    """리다이렉트·재전송 없이 요청 본문까지 한 번에 송신한다."""
    connection = HTTPConnection("127.0.0.1", client.base_url.port, timeout=15)
    try:
        connection.connect()
        times["send"] = time.monotonic_ns()
        connection.request("POST", path, body=urlencode(form),
                           headers={"Cookie": client.headers["Cookie"],
                                    "Content-Type": "application/x-www-form-urlencoded"})
        times["sent"] = time.monotonic_ns()
        response = connection.getresponse()
        body = response.read().decode()
        times["check_response"] = time.monotonic_ns()
        return response.status, body
    finally:
        connection.close()
