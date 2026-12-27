"""test_large_response가 따로 띄우는 합성 서버. 발신 차단 훅은 제거할 수 없어 pytest 프로세스와 나눈다.

실제 서버와 같은 차단·이벤트 루프를 쓰고 업무 앱 대신 번호가 붙은 줄만 보낸다. 외부 주소로는 연결하지 않는다.
"""

import asyncio
import socket
import sys

import uvicorn

from app.demo_server import block_outbound_sockets


def line(number: int) -> bytes:
    return b"%015d\n" % number


async def app(scope, receive, send):
    """`/stream`은 상대가 읽지 않아 전송이 밀릴 때까지, `/once/<줄 수>`는 그만큼을 한 번에 보낸다."""
    assert scope["type"] == "http"
    kind, _, count = scope["path"].strip("/").partition("/")
    headers = [(b"content-type", b"text/plain")]
    if kind == "once":
        body = b"".join(map(line, range(int(count))))
        headers.append((b"content-length", str(len(body)).encode()))
        await send({"type": "http.response.start", "status": 200, "headers": headers})
        await send({"type": "http.response.body", "body": body})
        print("SENT", flush=True)
        return
    await send({"type": "http.response.start", "status": 200, "headers": headers})
    number = 0
    while True:
        chunk = b"".join(map(line, range(number, number + 256)))
        number += 256
        pending = asyncio.ensure_future(send({"type": "http.response.body", "body": chunk, "more_body": True}))
        done, _ = await asyncio.wait({pending}, timeout=1)
        if not done:
            break
    # 운영체제 버퍼와 서버의 대기열이 모두 찼다. 크기를 가정하지 않고 실제로 밀린 때를 알린다.
    print("BLOCKED", number, flush=True)
    await pending
    await send({"type": "http.response.body", "body": b"END\n"})


def main():
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        port = listener.getsockname()[1]
        block_outbound_sockets(response_port=port)
        print("PORT", port, flush=True)
        config = uvicorn.Config(app, lifespan="off", access_log=False, log_config=None)
        uvicorn.Server(config).run(sockets=[listener])


if __name__ == "__main__":
    sys.exit(main())
