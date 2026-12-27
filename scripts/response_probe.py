"""response_rehearsal의 별도 합성 클라이언트. 기대하는 회차와 표시는 응답이 아니라 아래 규칙으로 먼저 정한다."""

from concurrent.futures import ThreadPoolExecutor
from http.client import HTTPConnection, IncompleteRead
import json
from pathlib import Path
import re
import socket
import struct
import sys
import time

from sqlalchemy import create_engine


REPEAT = 5
SIZES = (42, 86, 600)  # 앞의 둘은 QA가 정상·잘림을 본 회차 수, 마지막은 더 큰 목록
# 접수 순서 i의 상태는 i % 4로 정한다. 같은 환자에 회차를 둘씩 둔다.
STATES = ("CRITICAL", "HELD", "CHECK", "DONE")
USER = "responseadmin"
PAPER = "/lab/paper?start=2026-11-01&end=2026-11-30"


def chart(number):
    return f"T-R{number // 2:04d}"


def tail(number):
    return f"R{number:04d}"


def guard():
    """실제 장부 서버의 main()을 그대로 실행하고 서버가 뜨기 직전에 발신을 시도한다. 망도 외부로 이어지지 않는다."""
    import os
    import app.ledger_server as server

    def denied(operation):
        try:
            operation()
        except PermissionError as error:
            assert str(error) == "DEMO_OUTBOUND_NETWORK_DISABLED"
        else:
            raise AssertionError("OUTBOUND_ALLOWED")

    def attempts(*_, host, port, **__):
        with create_engine("postgresql+psycopg://", hide_parameters=True).connect() as db:
            assert db.exec_driver_sql("SELECT current_user").scalar() == "nexus_app"
        for target in (("192.0.2.1", 443), ("192.0.2.1", port), ("127.0.0.1", port), (os.environ["PGHOST"], port)):
            denied(lambda: socket.socket().connect(target))
            denied(lambda: socket.socket().connect_ex(target))
            denied(lambda: socket.socket(type=socket.SOCK_DGRAM).sendto(b"x", target))
            denied(lambda: socket.socket(type=socket.SOCK_DGRAM).sendmsg([b"x"], [], 0, target))
            denied(lambda: socket.socket().sendmsg([b"x"], [], 0, target))
        denied(lambda: socket.getaddrinfo("example.invalid", 443))
        with socket.create_connection((os.environ["PGHOST"], 5432)) as database:
            denied(lambda: database.sendmsg([b"x"]))
        seen.append(port)

    seen = []
    server.uvicorn.run = attempts
    server.main()
    assert seen == [8000]


def fetch(host, cookie, path):
    connection = HTTPConnection(host, 8000, timeout=30)
    try:
        connection.request("GET", path, headers={"Host": "127.0.0.1", "Cookie": cookie})
        response = connection.getresponse()
        declared = int(response.headers["content-length"])
        try:
            body = response.read()
        except IncompleteRead as error:
            body = error.partial
        except ConnectionResetError:
            body = b""
        assert response.status == 200, (path, response.status)
        return declared, body
    finally:
        connection.close()


def open_raw(host, cookie, path):
    """수신 버퍼를 작게 두어 서버가 여러 번 나눠 쓰게 한다."""
    client = socket.socket()
    client.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4096)
    client.settimeout(30)
    client.connect((host, 8000))
    client.sendall(f"GET {path} HTTP/1.1\r\nHost: 127.0.0.1\r\nCookie: {cookie}\r\nConnection: close\r\n\r\n".encode())
    return client


def slow(host, cookie, path):
    with open_raw(host, cookie, path) as client:
        time.sleep(1)
        data = bytearray()
        while part := client.recv(2048):
            data += part
            time.sleep(0.002)
    head, _, body = bytes(data).partition(b"\r\n\r\n")
    assert head.startswith(b"HTTP/1.1 200")
    return int(re.search(rb"content-length: (\d+)", head, re.I)[1]), body


def abandon(host, cookie, path):
    with open_raw(host, cookie, path) as client:
        client.recv(1024)
        client.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))


def complete(result):
    declared, body = result
    assert declared == len(body) and body.rstrip().endswith(b"</html>"), ("TRUNCATED", declared, len(body))
    return body.decode()


def rows(page):
    """목록 표의 (회차, 접수번호, 위급 표시, 보류 표시)를 화면 순서대로 읽는다."""
    table = page.split("<tbody>")[1].split("</tbody>")[0]
    found = []
    for kind, row in re.findall(r'<tr class="([^"]*)">(.*?)</tr>', table, re.S):
        critical = '<span class="cell-sub alert-text danger">위급치</span>' in row
        assert critical == ("critical-row" in kind)
        found.append((re.search(r"회차 ([0-9a-f-]{36})", row)[1], re.search(r"TEST-LAB-3C\w+", row)[0],
                      critical, "회차 보류" in row))
    assert len(found) == table.count("<tr")
    return found


def grow(data, keys, size):
    """처음 네 회차는 실제 화면 요청으로 만들고, 나머지는 그 행을 새 회차·환자로 복제한다."""
    copy = """INSERT INTO {0} SELECT n.* FROM {0} t,
        jsonb_populate_record(NULL::{0}, to_jsonb(t) || %s::jsonb) n WHERE t.{1} = %s"""
    with data.owner.begin() as db:
        first = db.exec_driver_sql("SELECT max(created_at) FROM lab_cases WHERE id::text = ANY(%s)", (keys[:4],)).scalar()
        for number in range(len(keys), size):
            key, source = f"00000000-0000-4000-8000-{number:012d}", keys[number % 4]
            patient = f"00000000-0000-4000-9000-{number // 2:012d}"
            if number % 2 == 0:
                db.exec_driver_sql(copy.format("patients", "chart_no"),
                                   (json.dumps(dict(id=patient, chart_no=chart(number))), chart(0)))
            db.exec_driver_sql(copy.format("lab_orders", "id"), (json.dumps(dict(
                id=key, chart_no=chart(number), report_ref="TEST-LAB-3C" + tail(number))), source))
            created = db.exec_driver_sql("SELECT %s::timestamptz + %s * interval '1 ms'", (first, number)).scalar()
            db.exec_driver_sql(copy.format("lab_cases", "id"), (json.dumps(dict(
                id=key, patient_id=patient, report_ref="TEST-LAB-3C" + tail(number),
                created_at=created.isoformat())), source))
            if STATES[number % 4] == "HELD":
                db.exec_driver_sql(copy.format("lab_holds", "case_id"), (json.dumps(dict(id=key, case_id=key)), source))
            keys.append(key)


def main(hosts):
    from app.kernel.access_log import AccessLogger
    from app.kernel.auth import AuthService
    from scripts import hold_probe as probe
    from scripts.privacy_probe import sign_in
    import test_auth_access_log as auth

    data, keys, lines = probe.Database(), [], []
    auth.make_staff(AuthService(data.app), USER, ["ADMIN", "PRIVACY_OFFICER"])
    with probe.client(hosts[0]) as browser:
        sign_in(browser, USER)
        cookie = browser.headers["Cookie"]
        for number, state in enumerate(STATES):
            keys.append(probe.receipt(data, browser, tail(number), chart(number), critical=state == "CRITICAL"))
        assert probe.hold(browser, keys[1]).status_code == probe.check(browser, keys[3]).status_code == 303

    for size in SIZES:
        grow(data, keys, size)
        expected = [(key, "TEST-LAB-3C" + tail(i), STATES[i % 4] == "CRITICAL", STATES[i % 4] == "HELD")
                    for i, key in enumerate(keys)]
        saved = data.read("""SELECT l.id::text, l.report_ref, l.critical_marked_at IS NOT NULL, h.id IS NOT NULL
            FROM lab_cases l LEFT JOIN lab_holds h ON h.case_id=l.id ORDER BY l.created_at, l.id""")
        assert len(expected) == size and [tuple(row) for row in saved] == expected, "LEDGER_MISMATCH"
        for host in hosts:
            results = [fetch(host, cookie, "/lab") for _ in range(REPEAT)]
            if host == "ledger":
                assert all(rows(complete(result)) == expected for result in results), "ROWS_MISMATCH"
            short = [len(body) for declared, body in results if len(body) < declared]
            lines.append(f"{host} /lab {size}회차 {results[0][0]}바이트: 완전 {REPEAT - len(short)}회, 잘림 {len(short)}회"
                         + (f" (받은 길이 {min(short)}~{max(short)})" if short else ""))
            assert host == "ledger" or size < SIZES[-1] or len(short) == REPEAT, "BEFORE_NOT_REPRODUCED"

    ledger = "ledger"
    # 다른 큰 응답: 종이대장, 위급 대기, 보류 목록, 접속기록, 정적 파일
    others = {path: fetch(ledger, cookie, path) for path in (PAPER, "/critical", "/lab?stage=HELD", "/privacy/access-logs")}
    pages = {path: complete(result) for path, result in others.items()}
    ids = re.findall(r"/lab\?selected_id=([0-9a-f-]{36})", pages[PAPER].split("<tbody>")[1])
    assert ids == [key for _, key in sorted((chart(i), key) for i, key in enumerate(keys))], "PAPER_MISMATCH"
    assert rows(pages["/critical"]) == [row for row in expected if row[2]], "CRITICAL_MISMATCH"
    assert rows(pages["/lab?stage=HELD"]) == [row for row in expected if row[3]], "HELD_MISMATCH"
    assert len(re.findall(r"<tr><td>\d+</td>", pages["/privacy/access-logs"])) == 100, "LOG_PAGE_MISMATCH"
    style = fetch(ledger, cookie, "/static/dashboard.css")
    assert style[1] == Path("app/web/static/dashboard.css").read_bytes() and style[0] == len(style[1])
    lines.append("다른 응답: " + ", ".join(f"{path.split('?start')[0]} {size}" for path, (size, _) in others.items())
                 + f", dashboard.css {style[0]}바이트 모두 완전")

    # 느리게 읽는 세 명과 정상 조회를 겹치고, 중간에 끊은 요청 뒤에도 다음 조회가 정상인지 본다.
    with ThreadPoolExecutor(4) as pool:
        waiting = [pool.submit(slow, ledger, cookie, path) for path in ("/lab", "/lab", PAPER)]
        for _ in range(REPEAT):
            assert rows(complete(fetch(ledger, cookie, "/lab"))) == expected
        slowly = [complete(job.result()) for job in waiting]
    assert rows(slowly[0]) == rows(slowly[1]) == expected and re.findall(
        r"/lab\?selected_id=([0-9a-f-]{36})", slowly[2].split("<tbody>")[1]) == ids
    for _ in range(REPEAT):
        abandon(ledger, cookie, "/lab")
    assert rows(complete(fetch(ledger, cookie, "/lab"))) == expected
    lines.append(f"느린 읽기 3건, 동시 정상 조회 {REPEAT}회, 중간 종료 {REPEAT}회 뒤 재조회: 회차·마지막 행·위급·보류 일치")
    assert AccessLogger(data.reader).verify()["ok"]
    print(json.dumps(dict(lines=lines), ensure_ascii=False))


if __name__ == "__main__":
    if sys.argv[1:] == ["guard"]:
        guard()
    else:
        main(sys.argv[1:])
