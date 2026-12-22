"""DB 저장 장부 서버. 시작할 때 Alembic으로 스키마를 맞추고, DB 외 발신 연결은 막는다."""

import os
from pathlib import Path
import socket

from alembic import command
from alembic.config import Config
from sqlalchemy.engine import make_url
import uvicorn

from app.demo_server import block_outbound_sockets
from app.kernel.network import NetworkPolicy
from app.modules.endoscopy_pathology.ledger_db import database_url


ROOT = Path(__file__).resolve().parents[1]


def migrate() -> None:
    config = Config(str(ROOT / "alembic.ini"))
    config.set_main_option("script_location", str(ROOT / "migrations"))
    command.upgrade(config, "head")


def database_address() -> tuple[frozenset[str], int]:
    url = make_url(database_url())
    host = url.host or os.environ.get("PGHOST", "localhost")
    port = url.port or int(os.environ.get("PGPORT", "5432"))
    # 이름과 실제 IP를 모두 허용 목록에 넣은 뒤 차단을 건다.
    addresses = {host, *(entry[4][0] for entry in socket.getaddrinfo(host, port, type=socket.SOCK_STREAM))}
    return frozenset(addresses), port


def main() -> None:
    if not os.environ.get("CORIOPS_DATABASE_URL"):
        raise SystemExit("CORIOPS_DATABASE_URL이 없습니다. 메모리 시연은 app.demo_server를 사용하세요.")
    NetworkPolicy.load()  # 잘못된 리허설 설정으로 DB 변경부터 실행하지 않는다.
    migrate()
    hosts, port = database_address()
    block_outbound_sockets(hosts, port)
    # Uvicorn이 전달 헤더로 TCP 상대 주소를 먼저 바꾸지 않도록 앱 한 곳에서만 판정한다.
    uvicorn.run("app.main:app", host="0.0.0.0", port=8000, access_log=False, proxy_headers=False)


if __name__ == "__main__":
    main()
