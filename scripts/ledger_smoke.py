"""격리된 장부 컨테이너에서 로그인·접수·엑셀 출력·접속기록을 확인한다."""

from datetime import datetime, timedelta, timezone
from http.client import HTTPConnection
from http.cookies import SimpleCookie
import os
from pathlib import Path
import re
import secrets
import subprocess
import sys
from tempfile import TemporaryDirectory
import time
from urllib.parse import urlencode
from uuid import uuid4
from zipfile import ZipFile


ROOT = Path(__file__).resolve().parents[1]
HOST, PORT = "127.0.0.1", 8766  # docker-compose.ledger.yml의 로컬 게시 주소
USERNAME = "ci-smoke"
CHART = "T-SMOKE0001"
KST = timezone(timedelta(hours=9))
CSRF = re.compile(r'name="csrf_token" value="([^"]+)"')


class Client:
    def __init__(self) -> None:
        self.cookies = SimpleCookie()

    def request(self, path: str, form: dict[str, str] | None = None) -> tuple[int, str, str]:
        headers = {}
        if "coriops_session" in self.cookies:
            # 실제 사용자 세션과 분리된 루프백 HTTP 시험에서만 Secure 쿠키를 직접 전달한다.
            headers["Cookie"] = self.cookies["coriops_session"].output(header="")
        if form is not None:
            headers.update({"Origin": f"http://{HOST}:{PORT}", "Content-Type": "application/x-www-form-urlencoded"})
        connection = HTTPConnection(HOST, PORT, timeout=5)
        try:
            connection.request("GET" if form is None else "POST", path,
                               body=None if form is None else urlencode(form), headers=headers)
            response = connection.getresponse()
            for name, value in response.getheaders():
                if name.lower() == "set-cookie":
                    self.cookies.load(value)
            return response.status, response.getheader("Location", ""), response.read().decode("utf-8")
        finally:
            connection.close()

    def check(self, path: str, expected: int, form: dict[str, str] | None = None) -> tuple[str, str]:
        status, location, page = self.request(path, form)
        if status != expected:
            raise RuntimeError(f"{path}: HTTP {expected}를 기대했지만 {status}을 받았습니다.")
        return location, page

    def csrf(self, path: str) -> str:
        _, page = self.check(path, 200)
        token = CSRF.search(page)
        if token is None:
            raise RuntimeError(f"{path}: CSRF 토큰 없음")
        return token.group(1)


def wait_for_login(client: Client) -> None:
    deadline = time.monotonic() + 60
    while time.monotonic() < deadline:
        try:
            if client.request("/login")[0] == 200:
                return
        except OSError:
            pass
        time.sleep(1)
    raise RuntimeError("합성 장부 컨테이너의 로그인 화면이 열리지 않았습니다.")


def verify(client: Client, password: str, export_dir: Path) -> None:
    redirect, _ = client.check("/login", 303, {"username": USERNAME, "password": password})
    if redirect != "/account/password" or "coriops_session" not in client.cookies:
        raise RuntimeError("첫 로그인에 세션 발급과 비밀번호 변경이 필요합니다.")
    new_password = secrets.token_hex(24)
    client.check("/account/password", 303, {"csrf_token": client.csrf("/account/password"),
                 "current": password, "new": new_password, "confirm": new_password})
    client.check("/", 200)

    today = datetime.now(KST).date().isoformat()
    _, intake = client.check("/dashboard?new=1", 200)
    form = intake.split('action="/ledger/register"')[1].split("</form>")[0]
    client.check("/ledger/register", 303, {"csrf_token": CSRF.search(form).group(1),
                 "request_id": re.search(r'name="request_id" value="([^"]+)"', form).group(1),
                 "kind": "BIOPSY", "chart_no": CHART, "patient_name": "테스트환자",
                 "exam_date": today, "procedure_type": "stomach", "specimen_count": "2"})
    _, page = client.check("/ledger/excel", 200)
    form = {"csrf_token": CSRF.search(page).group(1),
            "request_id": re.search(r'name="request_id" value="([^"]+)"', page).group(1)}
    redirect, _ = client.check("/ledger/export", 303, form)
    client.check("/ledger/export", 409, form)
    files = list(export_dir.glob("*.xlsx"))
    if "notice=exported" not in redirect or len(files) != 1:
        raise RuntimeError("합성 엑셀 파일 하나가 생성되어야 합니다.")
    with ZipFile(files[0]) as export:
        if "xl/workbook.xml" not in export.namelist() or export.testzip() is not None:
            raise RuntimeError("내보낸 엑셀 파일에 오류가 있습니다.")

    _, page = client.check(f"/privacy/access-logs?actor={USERNAME}", 200)
    rows = re.findall(r"<tr><td>\d+</td>(.*?)</tr>", page, re.S)
    cells = [re.findall(r"<td[^>]*>(.*?)</td>", row, re.S) for row in rows]
    actions = {(row[3], row[4]) for row in cells if len(row) == 8 and row[1] == USERNAME and row[7] == "OK"}
    prepared = [row[7].removeprefix("PREPARED:") for row in cells if len(row) == 8 and row[1] == USERNAME
                and row[3] == "엑셀 출력" and row[4] != CHART and row[7].startswith("PREPARED:")]
    published = [row[5] for row in cells if len(row) == 8 and row[1] == USERNAME
                 and row[3] == "파일 게시" and row[7] == "PUBLISHED"]
    _, history = client.check("/ledger/excel", 200)
    if (prepared != [form["request_id"]] or prepared != published or "게시 완료" not in history
            or "해시 체인 일치" not in page or ("등록", CHART) not in actions or ("로그인", "—") not in actions):
        raise RuntimeError("합성 계정의 로그인·접수·출력 기록 또는 해시 체인을 확인하지 못했습니다.")


def main() -> None:
    project = f"coriops-ledger-smoke-{uuid4().hex[:10]}"
    with TemporaryDirectory(prefix=project + "-") as temp:
        directory = Path(temp).resolve()
        exports = directory / "exports"
        exports.mkdir(mode=0o700)
        approval = directory / "approved.txt"
        approval.write_text(str(exports), encoding="utf-8")
        env = dict(os.environ, COMPOSE_PROJECT_NAME=project, CORIOPS_APP_PASSWORD=secrets.token_hex(24),
                   CORIOPS_BACKUP_PASSWORD=secrets.token_hex(24), CORIOPS_DB_PASSWORD=secrets.token_hex(24), CORIOPS_EXPORT_HOST_DIR=str(exports))
        empty_env = directory / "smoke.env"
        empty_env.touch()
        compose = ["docker", "compose", "--env-file", str(empty_env), "-p", project,
                   "-f", "docker-compose.ledger.yml"]
        try:
            subprocess.run([sys.executable, "-m", "scripts.ledger_start", "--approval", str(approval),
                            "--env-file", str(empty_env)],
                           cwd=ROOT, env=env, check=True)
            client = Client()
            wait_for_login(client)
            password = secrets.token_hex(24)
            subprocess.run([*compose, "exec", "-T", "ledger", "python", "-m", "app.manage", "create-staff",
                            "--username", USERNAME, "--display-name", "테스트 담당자", "--roles", "DOCTOR,PRIVACY_OFFICER"],
                           cwd=ROOT, env=env, input=f"{password}\n{password}\n", text=True, check=True)
            verify(client, password, exports)

            def checkpoint(action, baseline=""):
                return subprocess.run([*compose, "run", "--rm", "-T", "--no-deps", "audit", action],
                                      cwd=ROOT, env=env, text=True, input=baseline,
                                      capture_output=True, check=True).stdout.strip()

            baseline = checkpoint("issue")
            if checkpoint("compare", baseline) != "MATCH":
                raise RuntimeError("외부 기준 대조 실패")
            client.check("/dashboard", 200)
            if checkpoint("compare", baseline) != "APPENDED":
                raise RuntimeError("외부 기준 이후 정상 추가 대조 실패")
        except Exception:
            # 정리하면 컨테이너와 함께 서버 오류 기록도 사라지므로, 실패 원인을 먼저 남긴다.
            subprocess.run([*compose, "logs", "--no-color", "--tail", "200"], cwd=ROOT, env=env, check=False)
            raise
        finally:
            # 이번 실행이 만든 프로젝트의 합성 DB 볼륨과 네트워크만 정리한다.
            subprocess.run([*compose, "down", "-v", "--timeout", "5"], cwd=ROOT, env=env, check=True)
    print("합성 장부 스모크 테스트 통과")


if __name__ == "__main__":
    main()
    # 일반 pytest의 소유자 계정과 분리하여 실제 비소유 앱의 마감·출력 경합도 검사한다.
    subprocess.run([sys.executable, "scripts/close_rehearsal.py"], cwd=ROOT, check=True)
    # 기본 장부 서버의 실제 오류 응답·표준 출력·DB 로그와 읽기 전용 SQL을 대조한다.
    subprocess.run([sys.executable, "scripts/privacy_rehearsal.py"], cwd=ROOT, check=True)
    # 고정 문구가 아닌 실제 고유키·CHECK 오류를 새 DB에서 따로 일으킨다. DB DETAIL의 알려진 노출도 여기서만 본다.
    subprocess.run([sys.executable, "scripts/constraint_rehearsal.py"], cwd=ROOT, check=True)
    # 실제 서버에서 여러 번 나눠 나가는 큰 화면의 길이·끝·회차와 발신 차단 유지를 함께 확인한다.
    subprocess.run([sys.executable, "scripts/response_rehearsal.py"], cwd=ROOT, check=True)
