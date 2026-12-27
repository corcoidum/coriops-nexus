"""시연 서버의 발신 제한은 별도 프로세스에서 시험한다."""

import importlib
import subprocess
import sys

import pytest
import yaml


def run_with_guard(body: str) -> subprocess.CompletedProcess:
    # audit hook은 제거할 수 없으므로 pytest·PostgreSQL 연결과 격리한다.
    script = (
        "import socket\n"
        "from app.demo_server import block_outbound_sockets\n"
        "block_outbound_sockets()\n"
        f"{body}"
    )
    return subprocess.run([sys.executable, "-c", script], capture_output=True, text=True)


@pytest.mark.parametrize("operation", [
    "socket.getaddrinfo('example.invalid', 443)",
    # 192.0.2.0/24는 문서용 주소이며 hook이 연결 전에 거부하므로 실제 발신은 없다.
    "socket.socket().connect(('192.0.2.1', 9))",
    "socket.socket().connect_ex(('192.0.2.1', 9))",
    "socket.socket().connect(('localhost', 9))",
    "socket.socket(socket.AF_INET, socket.SOCK_DGRAM).sendto(b'synthetic', ('127.0.0.1', 9))",
])
def test_demo_rejects_outbound_socket_apis(operation):
    result = run_with_guard(
        "try:\n"
        f"    {operation}\n"
        "except PermissionError as error:\n"
        "    assert str(error) == 'DEMO_OUTBOUND_NETWORK_DISABLED'\n"
        "else:\n"
        "    raise AssertionError('발신 API가 거부되지 않았습니다')\n"
    )
    assert result.returncode == 0, result.stderr


def test_demo_guard_allows_socketpair_but_not_other_loopback_connections():
    # Windows asyncio의 self-pipe는 socketpair(loopback 연결)로 만들어지므로 서버 시작에 필요하다.
    result = run_with_guard(
        "import asyncio\n"
        "asyncio.new_event_loop().close()\n"
        "first, second = socket.socketpair()\n"
        "first.close(); second.close()\n"
        "with socket.socket() as listener:\n"
        "    listener.bind(('127.0.0.1', 0))\n"
        "    listener.listen(1)\n"
        "    try:\n"
        "        socket.socket().connect(listener.getsockname())\n"
        "    except PermissionError as error:\n"
        "        assert str(error) == 'DEMO_OUTBOUND_NETWORK_DISABLED'\n"
        "    else:\n"
        "        raise AssertionError('socketpair 밖의 loopback 연결이 열렸습니다')\n"
    )
    assert result.returncode == 0, result.stderr


def test_dashboard_only_publishes_to_loopback_and_has_no_data_mount():
    with open("docker-compose.prototype.yml", encoding="utf-8") as source:
        compose = yaml.safe_load(source)
    dashboard = compose["services"]["dashboard"]
    assert dashboard["ports"] == ["127.0.0.1:8765:8000"]
    assert dashboard["command"] == ["python", "-m", "app.demo_server"]
    assert dashboard["read_only"] is True
    assert "volumes" not in dashboard
    assert "ports" not in compose["services"]["postgres-test"]


def test_db_allowance_only_opens_the_database_address():
    script = (
        "import socket\n"
        "from app.demo_server import block_outbound_sockets\n"
        "block_outbound_sockets(frozenset({'127.0.0.1'}), 9)\n"
        "try:\n"
        "    socket.socket().connect(('127.0.0.1', 9))\n"
        "except PermissionError:\n"
        "    raise AssertionError('DB 주소까지 막혔습니다')\n"
        "except OSError:\n"
        "    pass\n"
        "for target in [('127.0.0.1', 10), ('10.0.0.1', 9)]:\n"
        "    try:\n"
        "        socket.socket().connect(target)\n"
        "    except PermissionError as error:\n"
        "        assert str(error) == 'DEMO_OUTBOUND_NETWORK_DISABLED'\n"
        "    else:\n"
        "        raise AssertionError('DB 외 주소가 열렸습니다')\n"
    )
    result = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr


def test_db_allowance_lets_psycopg_reach_the_database():
    # psycopg는 이름 조회 때 포트를 문자열로 넘긴다. 실제 연결로 확인해야 장부 서버 로그인 실패를 막을 수 있다.
    script = (
        "import os, socket, psycopg\n"
        "from app.demo_server import block_outbound_sockets\n"
        "import ipaddress\n"
        "host, port = os.environ.get('PGHOST', 'postgres-test'), int(os.environ.get('PGPORT', '5432'))\n"
        "try:\n"
        "    ipaddress.ip_address(host)\n"
        "    host = 'localhost'  # IP로 주면 psycopg가 이름 조회를 건너뛰어 버그를 재현하지 못한다\n"
        "except ValueError:\n"
        "    pass\n"
        "hosts = {host, *(e[4][0] for e in socket.getaddrinfo(host, port, type=socket.SOCK_STREAM))}\n"
        "block_outbound_sockets(frozenset(hosts), port)\n"
        "with psycopg.connect(host=host) as connection:\n"
        "    assert connection.execute('SELECT 1').fetchone() == (1,)\n"
        "try:\n"
        "    socket.getaddrinfo('example.invalid', str(port))\n"
        "except PermissionError as error:\n"
        "    assert str(error) == 'DEMO_OUTBOUND_NETWORK_DISABLED'\n"
        "else:\n"
        "    raise AssertionError('DB 외 이름 조회가 열렸습니다')\n"
    )
    result = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr


def test_db_hostname_lookup_is_allowed_with_a_string_port():
    """psycopg는 DB 이름(예: Compose의 ledger-db)을 포트 문자열 '5432'로 조회한다. 숫자 포트와 같게 본다."""
    script = (
        "import socket\n"
        "from app.demo_server import block_outbound_sockets\n"
        "block_outbound_sockets(frozenset({'localhost'}), 9)\n"
        "socket.getaddrinfo('localhost', '9', type=socket.SOCK_STREAM)\n"
        "socket.getaddrinfo('localhost', 9, type=socket.SOCK_STREAM)\n"
        "for host, port in [('localhost', '10'), ('example.invalid', '9')]:\n"
        "    try:\n"
        "        socket.getaddrinfo(host, port)\n"
        "    except PermissionError as error:\n"
        "        assert str(error) == 'DEMO_OUTBOUND_NETWORK_DISABLED'\n"
        "    else:\n"
        "        raise AssertionError('DB 외 이름 조회가 열렸습니다')\n"
    )
    result = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr


def test_demo_compose_needs_no_secrets():
    """메모리 시연·시험 파일에는 DB 장부의 필수 비밀값이 섞이지 않는다(.env 없이 실행)."""
    with open("docker-compose.prototype.yml", encoding="utf-8") as source:
        text = source.read()
    assert "CORIOPS_DB_PASSWORD" not in text and ":?" not in text


def test_ledger_profile_keeps_db_internal_and_mounts_only_the_export_folder():
    with open("docker-compose.ledger.yml", encoding="utf-8") as source:
        compose = yaml.safe_load(source)
    ledger, database = compose["services"]["ledger"], compose["services"]["ledger-db"]
    assert ledger["ports"] == ["127.0.0.1:8766:8000"]
    assert ledger["command"] == ["python", "-m", "app.ledger_server"]
    assert ledger["read_only"] is True
    # 읽기 전용 컨테이너에서도 엑셀 출력이 되도록 임시 폴더는 메모리(tmpfs)로만 둔다.
    assert [t.split(":")[0] for t in ledger["tmpfs"]] == ["/tmp"]
    # 호스트 검증기를 통하지 않은 기본 compose에는 출력 마운트가 없다.
    assert "volumes" not in ledger
    assert "CORIOPS_EXPORT_DIR" not in ledger["environment"]
    assert "ports" not in database
    assert database["networks"] == ["ledger-internal"]
    assert compose["networks"]["ledger-internal"]["internal"] is True
    assert ledger["environment"]["PGUSER"] == "nexus_app"
    assert ledger["depends_on"]["prepare"]["condition"] == "service_completed_successfully"
    assert compose["services"]["prepare"]["networks"] == ["ledger-internal"]
    assert not any(key in str(ledger) for key in ("CORIOPS_DB_PASSWORD", "CORIOPS_BACKUP_PASSWORD"))
    # 비밀번호는 .env에서만 받고 compose 파일에 값을 쓰지 않는다.
    assert ledger["environment"]["PGPASSWORD"].startswith("${CORIOPS_APP_PASSWORD:?")


RESPONSE_GUARD = """
import socket
from app.demo_server import block_outbound_sockets

def denied(operation):
    try:
        operation()
    except PermissionError as error:
        assert str(error) == 'DEMO_OUTBOUND_NETWORK_DISABLED'
    else:
        raise AssertionError('발신 API가 거부되지 않았습니다')

listener, other = socket.create_server(('127.0.0.1', 0)), socket.create_server(('127.0.0.1', 0))
port = listener.getsockname()[1]
# 훅을 걸기 전에 만든 연결로 수신 쪽과 발신 쪽을 나눠 본다.
outgoing = socket.create_connection(('127.0.0.1', port))
accepted = listener.accept()[0]
elsewhere = socket.create_connection(other.getsockname())
other_accepted = other.accept()[0]
"""


def test_only_a_received_connection_on_the_server_port_may_continue_its_response():
    script = RESPONSE_GUARD + """
block_outbound_sockets(response_port=port)
assert accepted.sendmsg([b'synthetic', b'-response']) == 18
assert outgoing.recv(100) == b'synthetic-response'
# 서버가 건 연결, 다른 포트에서 받은 연결, 목적지를 적은 전송은 그대로 거부한다.
for sock in (outgoing, elsewhere, other_accepted):
    denied(lambda: sock.sendmsg([b'x']))
for target in (('192.0.2.1', 9), ('127.0.0.1', port), accepted.getpeername()):
    denied(lambda: accepted.sendmsg([b'x'], [], 0, target))
    denied(lambda: socket.socket().sendmsg([b'x'], [], 0, target))
    denied(lambda: accepted.connect(target))
# 같은 번호의 UDP와 내부 socketpair는 수신한 TCP 응답이 아니다.
with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as datagram:
    datagram.bind(('127.0.0.1', port))
    denied(lambda: datagram.sendmsg([b'x']))
    denied(lambda: datagram.sendmsg([b'x'], [], 0, ('192.0.2.1', 9)))
    denied(lambda: datagram.sendto(b'x', ('192.0.2.1', 9)))
denied(lambda: socket.socketpair()[0].sendmsg([b'x']))
denied(lambda: socket.socket().sendmsg([b'x']))
denied(lambda: socket.socket().connect(('192.0.2.1', 9)))
denied(lambda: socket.getaddrinfo('example.invalid', port))
"""
    result = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr


def test_sendmsg_stays_refused_where_no_server_port_is_given():
    # PDF 작업 프로세스처럼 응답을 보낼 일이 없는 곳은 종전과 같다.
    script = RESPONSE_GUARD + "block_outbound_sockets()\nfor sock in (accepted, outgoing):\n    denied(lambda: sock.sendmsg([b'x']))\n"
    result = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize("name", ["demo_server", "ledger_server"])
def test_servers_allow_responses_only_on_the_port_they_listen_on(name, monkeypatch):
    server, seen = importlib.import_module(f"app.{name}"), {}
    monkeypatch.setenv("CORIOPS_DATABASE_URL", "postgresql+psycopg://")
    monkeypatch.setattr("app.kernel.diagnostics.protect_server_logs", lambda: None)
    monkeypatch.setattr(server, "block_outbound_sockets", lambda *args, **options: seen.update(guard=(args, options)))
    monkeypatch.setattr(server.uvicorn, "run", lambda *args, **options: seen.update(port=options["port"]))
    if name == "ledger_server":
        monkeypatch.setattr(server, "database_address", lambda: (frozenset({"db"}), 5432))
        monkeypatch.setattr(server, "check_runtime", lambda: None)
    server.main()
    assert seen["guard"] == (((frozenset({"db"}), 5432) if name == "ledger_server" else ()),
                             {"response_port": seen["port"]})
