"""시험은 내부 PostgreSQL과 명시적으로 연 시험용 루프백 리스너만 허용한다."""

import os
import socket

import pytest

from app.demo_server import is_socketpair_loopback, scoped_socketpair
from db_safety import test_database_environment


def pytest_configure(config):
    # 수집 중 app.main을 import하기 전 검사한다. fixture 시점에는 이미 늦다.
    try:
        settings = test_database_environment(os.environ)
    except ValueError as error:
        raise pytest.UsageError(str(error)) from None
    for name, value in settings.items():
        if value is None:
            os.environ.pop(name, None)
        else:
            os.environ[name] = value



@pytest.fixture(scope="session")
def allowed_database():
    """허용된 DB 주소를 시험 세션마다 한 번만 미리 해석한다."""
    host = os.environ.get("PGHOST", "postgres-test")
    port = int(os.environ.get("PGPORT", "5432"))
    allowed = {host}
    try:
        allowed.update(entry[4][0] for entry in socket.getaddrinfo(host, port, type=socket.SOCK_STREAM))
    except socket.gaierror:
        # 시험 DB가 없는 PC에서도 DB 비의존 시험은 실행하고, DB 시험만 연결 실패로 남긴다.
        pass
    return frozenset(allowed), port


@pytest.fixture
def loopback_listener():
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        yield listener


@pytest.fixture(autouse=True)
def restrict_network(monkeypatch, allowed_database, request):
    """단일 서버 시험에서만 해당 fixture가 선점한 임시 포트를 추가한다."""
    allowed, port = allowed_database
    listener = request.getfixturevalue("loopback_listener") if "loopback_listener" in request.fixturenames else None

    def local(address):
        return listener is not None and listener.fileno() >= 0 and address == listener.getsockname()

    original_resolve = socket.getaddrinfo
    original_connect = socket.socket.connect
    original_connect_ex = socket.socket.connect_ex

    def check(sock, address):
        # Windows asyncio·TestClient의 socketpair 대체 구현과 선점한 TCP 소켓만 예외로 둔다.
        if is_socketpair_loopback(address) or (sock.type == socket.SOCK_STREAM and local(address)):
            return
        if not isinstance(address, tuple) or address[0] not in allowed or address[1] != port:
            raise PermissionError("EXTERNAL_NETWORK_DISABLED")

    def resolve(node, service, *args, **kwargs):
        if not local((node, service)) and (node not in allowed or int(service) != port):
            raise PermissionError("EXTERNAL_NETWORK_DISABLED")
        return original_resolve(node, service, *args, **kwargs)

    def connect(sock, address):
        check(sock, address)
        return original_connect(sock, address)

    def connect_ex(sock, address):
        check(sock, address)
        return original_connect_ex(sock, address)

    monkeypatch.setattr(socket, "socketpair", scoped_socketpair(socket.socketpair))
    monkeypatch.setattr(socket, "getaddrinfo", resolve)
    monkeypatch.setattr(socket.socket, "connect", connect)
    monkeypatch.setattr(socket.socket, "connect_ex", connect_ex)
