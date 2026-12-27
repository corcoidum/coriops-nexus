"""CI 장부 시험용. 새 PG16 tmpfs에 준비한 합성 원장을 복제하고 앱과 대조 계정을 분리한다."""

from contextlib import contextmanager
import json
import os
from pathlib import Path
import secrets
import subprocess
import sys
from uuid import uuid4


ROOT = Path(__file__).resolve().parents[1]


@contextmanager
def isolated_stack(*, server=False, before=None):
    """before에 커밋을 주면 그 버전의 같은 서버를 `before` 서비스로 더한다. 현재 앱과 같은 구조의 DB만 함께 쓸 수 있다."""
    endpoint = os.environ.get("DOCKER_HOST") or subprocess.check_output(
        ["docker", "context", "inspect", "--format", "{{.Endpoints.docker.Host}}"], text=True).strip()
    if not endpoint.startswith(("unix://", "npipe://")) or (
            os.environ.get("DOCKER_HOST") and os.environ.get("DOCKER_CONTEXT")):
        raise SystemExit("LOCAL_DOCKER_REQUIRED")
    project = "nx-close-" + uuid4().hex[:12]
    env = {k: v for k, v in os.environ.items() if not k.startswith(("CORIOPS_", "PG", "COMPOSE_"))}
    env.update(CORIOPS_APP_PASSWORD=secrets.token_hex(24), CORIOPS_BACKUP_PASSWORD=secrets.token_hex(24),
               REHEARSAL_PASSWORD=secrets.token_hex(24))
    cmd = ["docker", "compose", "--env-file", os.devnull, "-p", project, "-f"]
    # 기존 일회용 DB·준비·앱 이미지만 사용한다. 로컬 포트와 고정 주소의 리허설 망은 만들지 않는다.
    config = json.loads(subprocess.check_output([*cmd, "docker-compose.https-test.yml", "config", "--format", "json"],
                                                cwd=ROOT, env=env))
    services = {name: config["services"][name] for name in ("db", "prepare", "ledger")}
    services["ledger"]["networks"] = {"database": None}
    settings = services["ledger"]["environment"]
    settings.pop("CORIOPS_NETWORK_MODE")
    if server:
        # 실제 서버에는 앱 역할만 전달한다. 별도 합성 시험 프로세스에서만 장애를 준비한다.
        services["prepare"]["tmpfs"] = services["ledger"]["tmpfs"]
        services["prepare"]["environment"].update(PYTHONPATH="/workspace/tests/prototype", SYNTHETIC_PROBE=project)
    else:
        settings.update(PYTHONPATH="/workspace/tests/prototype", CORIOPS_CLOSE_TEST=project,
                        CORIOPS_BACKUP_PASSWORD=env["CORIOPS_BACKUP_PASSWORD"])
    if before:
        services["before"] = {k: v for k, v in services["ledger"].items() if k != "build"} | {"image": project + "-before"}
    stack = json.dumps(dict(services=services, networks={"database": {"internal": True}}))

    def compose(*args, capture=False):
        return subprocess.run([*cmd, "-", *args], env=env, cwd=ROOT, input=stack, text=True, check=True,
                              stdout=subprocess.PIPE if capture else None).stdout

    try:
        compose("build", "ledger")
        if before:
            source = subprocess.run(["git", "archive", before], cwd=ROOT, check=True, stdout=subprocess.PIPE).stdout
            subprocess.run(["docker", "build", "-q", "-f", "Dockerfile.prototype", "-t", project + "-before", "-"],
                           input=source, check=True, stdout=subprocess.DEVNULL)
        compose("up", "-d", "--wait", "db")
        compose("run", "--rm", "--no-deps", "-T", "prepare")
        yield compose
    finally:
        compose("down", "--timeout", "5")
        if before:
            subprocess.run(["docker", "image", "rm", project + "-before"], stdout=subprocess.DEVNULL,
                           stderr=subprocess.DEVNULL)


def main(selection=""):
    with isolated_stack() as compose:
        tests = ["run", "--rm", "--no-deps", "-T", "ledger", "python", "-m", "pytest",
                 "-p", "no:cacheprovider", "-q", "tests/ledger"]
        if selection:
            tests.extend(["-k", selection])
        count = sum(s.startswith("tests/ledger/") for s in compose(*tests, "--collect-only", capture=True).splitlines())
        if not 0 < count <= 100:
            raise RuntimeError("UNEXPECTED_CASE_COUNT")
        # 앱에는 원의뢰 입력 권한이 없다. 비어 있는 템플릿에 합성 원의뢰만 먼저 둔다.
        sql = ["""INSERT INTO lab_orders(id,chart_no,patient_name,received_date,exam_kinds,report_ref,created_at,updated_at)
                  VALUES ('00000000-0000-4000-8000-000000001101','T-L0101','테스트혈액','2026-11-05',
                          '["일반검진6종"]','TEST-LAB-0101',now(),now())"""]
        for i in range(count):
            # CREATE DATABASE는 템플릿의 DB 단위 ACL을 복제하지 않으므로 최초 준비와 같은 제한을 둔다.
            name = f"close_test_{i}"
            sql.extend([f"CREATE DATABASE {name} TEMPLATE rehearsal",
                        f"REVOKE ALL ON DATABASE {name} FROM PUBLIC",
                        f"GRANT CONNECT ON DATABASE {name} TO nexus_app, nexus_backup"])
        compose("exec", "-T", "db", "psql", "-U", "rehearsal", "-d", "rehearsal", "-v", "ON_ERROR_STOP=1",
                *(arg for statement in sql for arg in ("-c", statement)), capture=True)
        compose(*tests)


if __name__ == "__main__":
    main(*sys.argv[1:])
