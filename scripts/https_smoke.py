"""격리된 합성 PC 두 대에서 Caddy 내부 TLS와 DB 장부의 접속 경계를 확인한다."""

from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import re
import secrets
import socket
import ssl
import subprocess
import sys
from tempfile import TemporaryDirectory
from uuid import uuid4


ROOT = Path(__file__).resolve().parents[1]
ORIGIN = "https://nexus.test"
USERNAME = "https-smoke"
HSTS = "Strict-Transport-Security"
RECEIPTS = 600  # Caddy 뒤에서도 한 번에 나가지 못하는 크기의 합성 혈액 목록
SEED = f"""
    INSERT INTO patients SELECT n.* FROM patients p, generate_series(1, {RECEIPTS}) i,
        jsonb_populate_record(p, jsonb_build_object('id', '00000000-0000-4000-9000-' || lpad(i::text, 12, '0'),
            'chart_no', 'T-HTTPS1' || lpad(i::text, 3, '0'))) n WHERE p.chart_no = 'T-HTTPS0001';
    INSERT INTO lab_cases SELECT n.* FROM generate_series(1, {RECEIPTS}) i,
        jsonb_populate_record(NULL::lab_cases, jsonb_build_object(
            'id', '00000000-0000-4000-8000-' || lpad(i::text, 12, '0'),
            'patient_id', '00000000-0000-4000-9000-' || lpad(i::text, 12, '0'),
            'received_date', current_date, 'report_ref', '', 'exam_kinds', '["일반검진6종"]'::jsonb, 'items', '[]'::jsonb,
            'review_history', '[]'::jsonb, 'result_received', false, 'critical_marked_by', '',
            'critical_reported_by', '', 'result_entered_by', '', 'checked_by', '', 'registered_by', 'https-smoke',
            'created_at', now() + i * interval '1 ms', 'updated_at', now(), 'version', 1)) n;
"""


def require(ok: bool, message: str) -> None:
    if not ok:
        raise RuntimeError(message)


def check_client(role: str) -> None:
    # httpx는 기존 시험 이미지 안에서만 사용한다. 호스트의 인증서 저장소와 프록시는 사용하지 않는다.
    import httpx

    payload = json.load(sys.stdin)
    context = ssl.create_default_context(cadata=payload["root"])
    if role == "large":
        with httpx.Client(base_url=ORIGIN, verify=context, trust_env=False, timeout=15,
                          headers={"Origin": ORIGIN}) as client:
            login = client.post("/login", data={"username": USERNAME, "password": payload["password"]})
            require(login.status_code == 303, "큰 목록 확인용 로그인 실패")
            for _ in range(5):
                # httpx는 표시된 길이보다 짧은 본문을 오류로 처리한다. 마지막 행과 화면 끝도 따로 본다.
                page = client.get("/lab")
                keys = re.findall(r"회차 ([0-9a-f-]{36})</span>", page.text)
                require(page.status_code == 200 and page.text.rstrip().endswith("</html>")
                        and keys == [f"00000000-0000-4000-8000-{i:012d}" for i in range(1, RECEIPTS + 1)],
                        "HTTPS 큰 목록의 회차 또는 끝이 다름")
        print(f"HTTPS /lab {RECEIPTS}회차 {len(page.content)}바이트 5회 완전")
        return
    with httpx.Client(base_url=ORIGIN, verify=context, trust_env=False, timeout=5) as client:
        spoof = {"X-Forwarded-For": "192.0.2.20", "X-Forwarded-Proto": "http",
                 "X-Forwarded-Host": "other.test", "Forwarded": "for=192.0.2.20", "X-Real-IP": "192.0.2.20"}
        if role == "denied":
            for method in ("GET", "POST"):
                response = client.request(method, "/login", headers=spoof | {"Origin": ORIGIN})
                require(response.status_code == 403 and "set-cookie" not in response.headers, "비허용 PC 차단 실패")
                require(response.headers.get_list(HSTS) == ["max-age=300"], "HTTPS 거부 응답의 HSTS 오류")
            return

        redirect = client.get("http://nexus.test/login")
        require(redirect.status_code == 308 and redirect.headers["location"] == ORIGIN + "/login", "HTTPS 전환 실패")
        require(HSTS not in redirect.headers, "HTTP 리다이렉트에 HSTS 포함")
        page = client.get("/login")
        require(page.status_code == 200 and page.headers.get_list(HSTS) == ["max-age=300"], "HTTPS 로그인 HSTS 오류")
        for host in ("other.test", "nexus.test:8000"):
            invalid = client.get("/login", headers={"Host": host})
            require(invalid.status_code in (403, 421) and HSTS not in invalid.headers, "잘못된 Host 처리 오류")
        # 공개 루트가 없는 클라이언트에서 TLS 검증을 건너뛰지 않는지 확인한다.
        untrusted = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        with socket.create_connection(("nexus.test", 443), timeout=3) as raw:
            try:
                untrusted.wrap_socket(raw, server_hostname="nexus.test").close()
            except ssl.SSLCertVerificationError:
                pass
            else:
                raise RuntimeError("신뢰하지 않은 인증서를 허용함")
        with socket.socket() as probe:
            probe.settimeout(3)
            require(probe.connect_ex(("nexus.test", 2019)) != 0, "Caddy 관리 API 노출")
        for headers in ({}, {"Origin": "null"}, {"Origin": "https://other.test"}):
            require(client.post("/login", headers=headers).status_code == 403, "Origin 검사 실패")

        def csrf(path: str) -> str:
            page = client.get(path)
            token = re.search(r'name="csrf_token" value="([^"]+)"', page.text)
            if page.status_code != 200 or not token:
                raise RuntimeError("CSRF 토큰 확인 실패")
            return token.group(1)

        password = payload["password"]
        client.headers["Origin"] = ORIGIN
        login = client.post("/login", data={"username": USERNAME, "password": password},
                            headers=spoof | {"X-Forwarded-For": "192.0.2.42"})
        require(login.status_code == 303 and login.headers["location"] == "/account/password", "첫 로그인 실패")
        cookie = login.headers["set-cookie"].lower()
        require(all(flag in cookie for flag in ("secure", "httponly", "samesite=strict")), "세션 쿠키 속성 오류")
        new = payload["new"]
        changed = client.post("/account/password", data={"current": password, "new": new, "confirm": new,
                                                         "csrf_token": csrf("/account/password")})
        require(changed.status_code == 303, "첫 비밀번호 변경 실패")
        today = datetime.now(timezone(timedelta(hours=9))).date().isoformat()
        form = {"kind": "BIOPSY", "chart_no": "T-HTTPS0001", "patient_name": "테스트환자", "exam_date": today,
                "procedure_type": "stomach", "specimen_count": "2"}
        require(client.post("/ledger/register", data=form).status_code == 403, "CSRF 누락을 허용함")
        intake = client.get("/dashboard?new=1").text.split('action="/ledger/register"')[1].split("</form>")[0]
        for key in ("csrf_token", "request_id"):
            form[key] = re.search(fr'name="{key}" value="([^"]+)"', intake).group(1)
        require(client.post("/ledger/register", data=form).status_code == 303, "합성 접수 실패")


def main() -> None:
    project = f"nexus-https-{uuid4().hex[:12]}"
    env = dict(os.environ, CORIOPS_APP_PASSWORD=secrets.token_hex(24), CORIOPS_BACKUP_PASSWORD=secrets.token_hex(24),
               REHEARSAL_PASSWORD=secrets.token_hex(24))
    with TemporaryDirectory(prefix=project) as temp:
        empty = Path(temp) / "empty.env"
        empty.touch()
        command = ["docker", "compose", "--env-file", str(empty), "-p", project, "-f", "docker-compose.https-test.yml"]

        def compose(*args: str, stdin: str | None = None, capture: bool = False) -> str:
            return subprocess.run([*command, *args], cwd=ROOT, env=env, text=True, input=stdin, check=True,
                                  stdout=subprocess.PIPE if capture else None).stdout or ""

        built = False
        try:
            # 잘못된 구성은 서비스 시작 전에 거부한다. 렌더링된 설정에는 일회용 암호가 있어 출력하지 않는다.
            config = json.loads(compose("config", "--format", "json", capture=True))
            require(all(n.get("internal") for n in config["networks"].values()), "외부 네트워크 연결 금지")
            services = config["services"]
            require(all(not s.get("ports") and not s.get("network_mode") for s in services.values()),
                    "호스트 포트 공개 또는 네트워크 공유 금지")
            require(services["ledger"]["environment"].get("CORIOPS_NETWORK_MODE") == "https-rehearsal",
                    "리허설 모드 누락")
            topology = {"allowed": {"clients"}, "denied": {"clients"}, "caddy": {"clients", "backend"},
                        "ledger": {"backend", "database"}, "db": {"database"}, "prepare": {"database"}}
            require({name: set(s["networks"]) for name, s in services.items()} == topology, "망 분리 오류")
            compose("build", "ledger")
            built = True
            compose("up", "-d", "--no-build", "--wait", "--wait-timeout", "120")
            # Caddy의 공개 루트만 읽는다. 개인키와 DB는 컨테이너 tmpfs에서만 유지한다.
            root = compose("exec", "-T", "caddy", "cat", "/data/caddy/pki/authorities/local/root.crt", capture=True)
            password = secrets.token_hex(24)
            compose("exec", "-T", "ledger", "python", "-m", "app.manage", "create-staff", "--username", USERNAME,
                    "--display-name", "테스트 담당자", "--roles", "DOCTOR", stdin=f"{password}\n{password}\n")
            for role in ("denied", "allowed"):
                values = {"root": root}
                if role == "allowed":
                    values.update(password=password, new=secrets.token_hex(24))
                compose("exec", "-T", role, "python", "scripts/https_smoke.py", role, stdin=json.dumps(values))
            result = compose("exec", "-T", "db", "psql", "-U", "rehearsal", "-d", "rehearsal", "-At",
                             "-v", "ON_ERROR_STOP=1", "-c", """
                SELECT count(*) FROM exams JOIN patients ON patients.id = exams.patient_id
                    WHERE chart_no = 'T-HTTPS0001' AND kind = 'BIOPSY';
                SELECT action, client_ip, outcome, count(*) FROM access_logs
                    WHERE action IN ('LOGIN','CREATE','DENIED','LOGIN_FAIL')
                    GROUP BY action, client_ip, outcome ORDER BY action, client_ip;
            """, capture=True)
            # 다른 포트의 Host 1건과 유효하지 않은 Origin 3건이 앱에서 거부된다.
            require(result.splitlines() == ["1", "CREATE|192.0.2.20|OK|1", "DENIED|192.0.2.20|DENIED|4",
                                            "DENIED|192.0.2.42|DENIED|2", "LOGIN|192.0.2.20|OK|1"],
                    "합성 저장 건수 또는 접속기록의 주소·결과 불일치")
            print(result)
            compose("exec", "-T", "db", "psql", "-q", "-U", "rehearsal", "-d", "rehearsal", "-v", "ON_ERROR_STOP=1",
                    "-c", SEED)
            compose("exec", "-T", "allowed", "python", "scripts/https_smoke.py", "large",
                    stdin=json.dumps({"root": root, "password": values["new"]}))
        finally:
            compose("down", "-v", "--timeout", "5")
            if built:
                subprocess.run(["docker", "image", "rm", f"{project}-https:local"], check=True)
    print("격리 HTTPS 합성 리허설 통과")


if __name__ == "__main__":
    if len(sys.argv) == 1:
        main()
    elif sys.argv[1:] in (["allowed"], ["denied"], ["large"]):
        check_client(sys.argv[1])
    else:
        raise SystemExit("python scripts/https_smoke.py")
