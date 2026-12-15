"""DB 없이 도는 PDF 추출 시험. Windows CI에서도 실행한다. 외부 연결은 모두 막는다."""

from pathlib import Path
import socket
import sys

import pytest


# 합성 PDF 생성기는 tests/prototype/pdf_helpers.py 하나만 둔다. 그 폴더의 conftest(DB 필수)는 불러오지 않는다.
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "prototype"))


@pytest.fixture(autouse=True)
def block_network(monkeypatch):
    def deny(*args, **kwargs):
        raise PermissionError("EXTERNAL_NETWORK_DISABLED")

    monkeypatch.setattr(socket, "getaddrinfo", deny)
    monkeypatch.setattr(socket.socket, "connect", deny)
    monkeypatch.setattr(socket.socket, "connect_ex", deny)
