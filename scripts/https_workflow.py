"""4D 합성 시험. https_smoke의 새 격리망에서 정상 요청과 별도 읽기 SQL을 대조한다."""

from datetime import datetime, timedelta, timezone
import json
import re
import secrets
import ssl
import sys
from urllib.parse import parse_qs, urlsplit
from uuid import UUID

from https_smoke import HSTS, ORIGIN, require


CHART, NAME = "T-4D01", "테스트사디"
DOCTOR, NURSE = "test-4d-doctor", "test-4d-nurse"


def client_check(data: dict) -> None:
    import httpx

    context = ssl.create_default_context(cadata=data["root"])
    with httpx.Client(base_url=ORIGIN, verify=context, trust_env=False, timeout=10,
                      headers={"Origin": ORIGIN}) as client:
        def request(path, status, form=None):
            response = client.get(path) if form is None else client.post(path, data=form)
            require(response.status_code == status and response.headers.get_list(HSTS) == ["max-age=300"],
                    f"HTTPS 기대 {status}, 수신 {response.status_code} 또는 HSTS 오류")
            if status == 403:
                require("set-cookie" not in response.headers and all(value not in response.text for value in
                        (CHART, NAME, data["user"], data["password"], data["new"])), "거부 응답 원문 노출")
            return response

        credentials = {"username": data["user"], "password": data["password"]}
        if data["denied"]:
            request("/login", 403)
            request("/login", 403, credentials)
            request("/dashboard", 403)
            return

        request("/login", 200)
        login = request("/login", 303, credentials)
        require(login.headers["location"] == "/account/password", "첫 로그인 경로 오류")

        def field(html, key):
            match = re.search(fr'name="{key}" value="([^"]+)"', html)
            require(match is not None, "필수 폼 항목 누락")
            return match.group(1)

        csrf = field(request("/account/password", 200).text, "csrf_token")
        request("/account/password", 303, {"current": data["password"], "new": data["new"],
                                           "confirm": data["new"], "csrf_token": csrf})
        if data["user"] == NURSE:
            require(request("/clo", 200).text.rstrip().endswith("</html>"), "CLO 응답 미완료")
            request("/admin/staff", 403)
            return

        form = request("/dashboard?new=1", 200).text.split('action="/ledger/register"')[1].split("</form>")[0]
        key = field(form, "request_id")
        saved = request("/ledger/register", 303, {
            "csrf_token": field(form, "csrf_token"), "request_id": key, "kind": "BIOPSY",
            "chart_no": CHART, "patient_name": NAME, "exam_date": data["day"],
            "procedure_type": "stomach", "specimen_count": "2"})
        location = urlsplit(saved.headers["location"])
        require(not location.scheme and not location.netloc and location.path == "/dashboard", "상세 경로 오류")
        exam = parse_qs(location.query)["selected_id"][0]
        page = request(location.geturl(), 200).text
        require(CHART in page and exam in page and page.rstrip().endswith("</html>"), "상세 확인 실패")
        # 호스트의 SQL 대조에만 쓰고 실행 결과에는 남기지 않는다.
        print(UUID(key), UUID(exam))


def check_workflow(compose, root: str) -> None:
    def read(sql):
        return compose("exec", "-T", "db", "psql", "-XqAt", "-v", "ON_ERROR_STOP=1", "-U", "nexus_backup",
                       "-d", "rehearsal", stdin="BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY;\n" + sql +
                       "\nCOMMIT;\n", capture=True).splitlines()

    def snapshot(include_auth):
        # 표 전체의 정렬된 행을 DB 안에서 요약한다. 인증 갱신은 허용 PC에서만 제외한다.
        skip = "" if include_auth else "AND tablename NOT IN ('staff','auth_sessions')"
        return read(fr"""
            SELECT format('SELECT %L, count(*), md5(coalesce(jsonb_agg(to_jsonb(t) ORDER BY to_jsonb(t))::text, ''''))
                           FROM public.%I t', tablename, tablename)
            FROM pg_tables WHERE schemaname='public' AND tablename NOT IN ('access_logs','alembic_version')
            {skip} ORDER BY tablename
            \gexec
        """)

    day = datetime.now(timezone(timedelta(hours=9))).date().isoformat()
    accounts = {}
    for user, role in ((DOCTOR, "DOCTOR"), (NURSE, "NURSE")):
        password = secrets.token_hex(24)
        accounts[user] = dict(root=root, user=user, password=password, new=secrets.token_hex(24), day=day)
        compose("exec", "-T", "ledger", "python", "-m", "app.manage", "create-staff", "--username", user,
                "--display-name", "테스트" + role, "--roles", role, stdin=f"{password}\n{password}\n", capture=True)

    def run(user, denied=False):
        return compose("exec", "-T", "denied" if denied else "allowed", "python", "scripts/https_workflow.py",
                       stdin=json.dumps(dict(accounts[user], denied=denied)), capture=True)

    before = snapshot(True)
    run(NURSE, denied=True)
    require(before and snapshot(True) == before, "비허용 PC 요청으로 상태 변경")
    key, exam = map(UUID, run(DOCTOR).split())
    require(read(f"""
        SELECT count(*) FROM exams e JOIN patients p ON p.id=e.patient_id JOIN specimens sp ON sp.exam_id=e.id
          JOIN form_events d ON d.result_id=e.id AND d.phase='DONE' AND d.operation='BIOPSY'
          JOIN form_events i ON i.request_id=d.request_id AND i.phase='ISSUED' AND i.actor_id=d.actor_id
          JOIN staff s ON s.id=d.actor_id JOIN access_logs a ON a.actor_id=s.id AND a.subject_ref=p.chart_no
        WHERE e.id='{exam}' AND d.request_id='{key}' AND e.exam_date='{day}' AND e.kind='BIOPSY'
          AND e.procedure_type='stomach' AND sp.specimen_count=2 AND p.chart_no='{CHART}' AND p.name='{NAME}'
          AND s.username='{DOCTOR}' AND a.action='CREATE' AND (SELECT count(*) FROM exams)=1;
    """) == ["1"], "접수·폼·감사 불일치")
    before = snapshot(False)
    run(NURSE)
    require(before and snapshot(False) == before, "간호사 조회·거부 중 업무 변경")
    audit = read("""
        SELECT a.client_ip, CASE WHEN a.actor_id IS NULL THEN a.actor_label ELSE s.username END, a.action, a.target_type, a.outcome,
               coalesce(a.subject_ref,'-') FROM access_logs a LEFT JOIN staff s ON s.id=a.actor_id
        WHERE a.client_ip <> 'local' ORDER BY a.sequence_no;
    """)
    expected = ["192.0.2.42|anonymous|DENIED|network|DENIED|-"] * 3
    for user in (DOCTOR, NURSE):
        prefix = f"192.0.2.20|{user}|"
        expected.extend([prefix + "LOGIN|login|OK|-", prefix + f"ACCOUNT|password:{user}|OK|-",
                         prefix + "LIST|ledger_list|OK|-"])
        if user == DOCTOR:
            expected.extend([prefix + f"{action}|{target}|OK|{CHART}" for action, target in
                             (("CREATE", "ledger_entry"), ("LIST", "ledger_list"), ("VIEW", "ledger_entry"))])
        else:
            expected.append(prefix + "DENIED|admin.staff|DENIED|-")
    require(audit == expected, "직원·IP·업무별 접속기록 불일치")
    logs = compose("logs", "--no-color", "ledger", "caddy", "db", capture=True)
    markers = [CHART, NAME, DOCTOR, NURSE, str(key), str(exam), "csrf_token", "coriops_session"]
    markers.extend(account[k] for account in accounts.values() for k in ("password", "new"))
    require(all(value not in logs for value in markers), "서비스 로그에 시험 원문 포함")
    print(f"4D HTTPS 통과 · 접수 1 · IP 거부 3 · 역할 거부 1 · 업무 변화 0 · 웹 감사 {len(audit)} · 로그 표식 0")


if __name__ == "__main__":
    client_check(json.load(sys.stdin))
