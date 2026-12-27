"""한 번에 나가지 못한 응답도 끝까지 도착하는지 확인한다. DB 없이 Linux와 Windows에서 같은 시험을 돌린다."""

from contextlib import contextmanager
from http.client import HTTPConnection
from pathlib import Path
from queue import Queue
import subprocess
import sys
from threading import Thread

import pytest

from guarded_server import line


@pytest.fixture
def server():
    process = subprocess.Popen([sys.executable, str(Path(__file__).with_name("guarded_server.py"))],
                               stdout=subprocess.PIPE, text=True)
    lines = Queue()
    Thread(target=lambda: [lines.put(text.split()) for text in process.stdout], daemon=True).start()

    def expect(word):
        found = lines.get(timeout=30)
        assert found[0] == word
        return int(found[1]) if len(found) > 1 else None

    try:
        yield expect("PORT"), expect
    finally:
        process.kill()
        process.wait(timeout=10)


@contextmanager
def request(port, path):
    connection = HTTPConnection("127.0.0.1", port, timeout=30)
    try:
        connection.request("GET", path)
        response = connection.getresponse()
        assert response.status == 200
        yield response
    finally:
        connection.close()


def test_response_resumes_after_the_reader_falls_behind(server):
    port, expect = server
    with request(port, "/stream") as response:
        count = expect("BLOCKED")  # 이때까지 본문을 읽지 않았으므로 나머지는 반드시 후속 쓰기로 나간다.
        body = response.read()
    assert body == b"".join(map(line, range(count))) + b"END\n"

    # 이 컴퓨터에서 실제로 밀린 양의 몇 배를 한 덩어리로 보낸다. 장부 화면과 같은 길이 표시 응답이다.
    for _ in range(3):
        with request(port, f"/once/{count * 3}") as response:
            expect("SENT")
            assert int(response.headers["content-length"]) == len(line(0)) * count * 3
            assert response.read() == b"".join(map(line, range(count * 3)))
    with request(port, "/once/1") as response:
        assert response.read() == line(0)
