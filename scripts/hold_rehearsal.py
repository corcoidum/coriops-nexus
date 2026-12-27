"""3C 전용. 일회용 PG16 세 개에서 main·#35·현재 앱을 실제 서버로 띄워 이관, 종결 차단, 복귀를 대조한다.

구버전 이미지는 이 저장소의 고정 커밋에서 만든다. 호스트 포트·기존 컨테이너·볼륨은 쓰지 않는다. 값과 행은 출력하지 않는다.
"""

from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import secrets
import subprocess
from uuid import uuid4

from privacy_rehearsal import server_errors


ROOT = Path(__file__).resolve().parents[1]
MAIN = "800ba1661bf7e5ca43aa470a2a1649673cf1b789"  # 0005_lab_cases
PREVIOUS = "e5b93726519b5537af68cb2392d9133b3a16318c"  # Draft #35, 0010_corrections
CLUSTERS = ("fresh", "legacy", "restored")
BYPASS = ["python", "-m", "uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000", "--no-access-log"]


def stack(project, env):
    """앱은 비소유 nexus_app만, main의 원래 서버만 종전처럼 소유 계정을 쓴다."""
    safe = dict(networks={"database": None}, read_only=True, cap_drop=["ALL"],
                security_opt=["no-new-privileges:true"], tmpfs=["/tmp:size=64m,mode=1777,noexec,nosuid"])
    app = dict(PGUSER="nexus_app", PGPASSWORD=env["CORIOPS_APP_PASSWORD"])
    owner = dict(PGUSER="rehearsal", PGPASSWORD=env["REHEARSAL_PASSWORD"])
    base = dict(PGPORT="5432", PGDATABASE="rehearsal", CORIOPS_DATABASE_URL="postgresql+psycopg://")
    services = {}
    for name in CLUSTERS:
        services["db-" + name] = dict(
            image="postgres:16.14-alpine", networks={"database": None}, tmpfs=["/var/lib/postgresql/data"],
            environment=dict(POSTGRES_DB="rehearsal", POSTGRES_USER="rehearsal",
                             POSTGRES_PASSWORD=env["REHEARSAL_PASSWORD"]),
            healthcheck=dict(test=["CMD", "pg_isready", "-h", "127.0.0.1", "-U", "rehearsal", "-d", "rehearsal"],
                             interval="1s", timeout="3s", retries=60))
        for version in ("now", "previous"):
            services[f"prepare-{version}-{name}"] = dict(
                safe, image=f"{project}-{version}", command=["python", "-m", "scripts.prepare_db"],
                environment=dict(base, **owner, PGHOST="db-" + name, CORIOPS_APP_PASSWORD=env["CORIOPS_APP_PASSWORD"],
                                 CORIOPS_BACKUP_PASSWORD=env["CORIOPS_BACKUP_PASSWORD"],
                                 PYTHONPATH="/workspace/tests/prototype", SYNTHETIC_PROBE=project))

    def server(name, version, cluster, command=("python", "-m", "app.ledger_server"), account=app):
        services[name] = dict(
            safe, image=f"{project}-{version}", command=list(command),
            environment=dict(base, **account, PGHOST="db-" + cluster),
            healthcheck=dict(test=["CMD", "python", "-c",
                                   "import socket; socket.create_connection(('127.0.0.1', 8000), 2).close()"],
                             interval="1s", timeout="3s", retries=60))

    server("previous-fresh", "previous", "fresh")
    server("main-legacy", "main", "legacy", account=owner)
    server("previous-restored", "previous", "restored")
    for cluster in ("fresh", "legacy"):
        server("now-" + cluster, "now", cluster)
        # 구버전의 기동 검사는 0011을 거부한다. 이미 떠 있거나 검사를 우회한 구버전 앱의 업무 요청을 따로 시험한다.
        server("bypass-previous-" + cluster, "previous", cluster, BYPASS)
        server("bypass-main-" + cluster, "main", cluster, BYPASS)
    return json.dumps(dict(services=services, networks={"database": {"internal": True}}))


def build(project):
    def one(version, sha):
        cmd = ["docker", "build", "-q", "-f", "Dockerfile.prototype", "-t", f"{project}-{version}"]
        if sha is None:
            subprocess.run([*cmd, "."], cwd=ROOT, check=True, stdout=subprocess.DEVNULL)
        else:
            source = subprocess.run(["git", "archive", sha], cwd=ROOT, check=True, stdout=subprocess.PIPE).stdout
            subprocess.run([*cmd, "-"], input=source, check=True, stdout=subprocess.DEVNULL)

    with ThreadPoolExecutor(3) as pool:
        list(pool.map(one, ("now", "previous", "main"), (None, PREVIOUS, MAIN)))


def main():
    endpoint = os.environ.get("DOCKER_HOST") or subprocess.check_output(
        ["docker", "context", "inspect", "--format", "{{.Endpoints.docker.Host}}"], text=True).strip()
    if not endpoint.startswith(("unix://", "npipe://")) or (
            os.environ.get("DOCKER_HOST") and os.environ.get("DOCKER_CONTEXT")):
        raise SystemExit("LOCAL_DOCKER_REQUIRED")
    project = "nx-hold-" + uuid4().hex[:12]
    secret = {name: secrets.token_hex(24) for name in
              ("CORIOPS_APP_PASSWORD", "CORIOPS_BACKUP_PASSWORD", "REHEARSAL_PASSWORD")}
    env = {k: v for k, v in os.environ.items() if not k.startswith(("CORIOPS_", "PG", "COMPOSE_"))}
    cmd = ["docker", "compose", "--env-file", os.devnull, "-p", project, "-f"]
    build(project)
    config = stack(project, secret)

    def compose(*args, capture=False, check=True, **options):
        result = subprocess.run([*cmd, "-", *args], cwd=ROOT, env=env, input=config, text=True,
                                stdout=subprocess.PIPE if capture else subprocess.DEVNULL,
                                stderr=subprocess.PIPE if capture else subprocess.DEVNULL, **options)
        if check and result.returncode:
            # 합성 자료라도 예외 원문은 옮기지 않는다. 시험 클라이언트가 정한 위치 표시만 보여 준다.
            safe = [line for line in (result.stderr or "").splitlines() if line.startswith("HOLD_PROBE_FAILED ")]
            raise RuntimeError("HOLD_REHEARSAL_STEP_FAILED: " + " ".join([args[-1], *safe]))
        return result

    def up(*names):
        compose("up", "-d", "--no-deps", "--wait", *names)

    def prepare(version, cluster, probe=None, context=None):
        extra = ["-e", "PROBE_CONTEXT=" + json.dumps(context)] if context is not None else []
        command = ["python", "-m", "scripts.hold_probe", probe] if probe else []
        out = compose("run", "--rm", "--no-deps", "-T", *extra, f"prepare-{version}-{cluster}", *command, capture=True)
        return json.loads(out.stdout) if probe else None

    def database(name, *args, **options):
        # 덤프는 이 프로세스의 메모리에만 둔다. 암호화 복원은 verify_backup이 따로 확인한다.
        container = compose("ps", "-q", "db-" + name, capture=True).stdout.strip()
        return subprocess.run(["docker", "exec", "-i", container, *args], check=True, stdout=subprocess.PIPE,
                              stderr=subprocess.DEVNULL, **options).stdout

    try:
        up(*("db-" + name for name in CLUSTERS))
        # 1. 새 DB는 #35의 준비로, 다른 하나는 main의 서버로 만든다. 업무는 각 버전의 실제 HTTP로 넣는다.
        with ThreadPoolExecutor(2) as pool:
            jobs = [pool.submit(prepare, "previous", "fresh"), pool.submit(up, "main-legacy")]
            [job.result() for job in jobs]
        up("previous-fresh")
        with ThreadPoolExecutor(2) as pool:
            fresh, legacy = (pool.submit(prepare, "now", name, "seed-" + name) for name in ("fresh", "legacy"))
            fresh, legacy = fresh.result(), legacy.result()
        compose("stop", "-t", "2", "previous-fresh", "main-legacy")
        prepare("previous", "legacy")
        reached = {name: prepare("now", name, "state", context) for name, context in
                   (("fresh", fresh), ("legacy", legacy))}
        for name, state in reached.items():
            assert state["versions"] == ["0010_corrections"], "SINGLE_0010_REQUIRED"
        assert reached["legacy"]["original"] == legacy["original"], "0005_ROWS_CHANGED"
        assert reached["fresh"]["rows"] == fresh["rows"], "PREPARED_ROWS_CHANGED"
        print("0010: 새 DB와 main 0005 사본이 각각 단일 버전에 도달, 기존 행 동일")

        # 2. 변경 전 백업을 떠 두고 0011만 적용한다.
        dump = database("fresh", "pg_dump", "-U", "rehearsal", "-d", "rehearsal", "-Fc", "--no-owner", "--no-privileges")
        with ThreadPoolExecutor(2) as pool:
            list(pool.map(lambda name: prepare("now", name), ("fresh", "legacy")))
        for name in ("fresh", "legacy"):
            after = prepare("now", name, "state", {})
            assert after["versions"] == ["0011_lab_hold_guard"] and after["rows"] == reached[name]["rows"], "ROWS_CHANGED"
            added = [item for item in after["catalog"] if item not in reached[name]["catalog"]]
            assert sorted(added) == [
                ["function", "coriops_held_no_close", "nexus_migrator"], ["function", "coriops_hold_locks_case", "nexus_migrator"],
                ["trigger", "lab_cases_held_no_close", "lab_cases"], ["trigger", "lab_holds_lock_case", "lab_holds"]]
            assert not [item for item in reached[name]["catalog"] if item not in after["catalog"]], "CATALOG_REMOVED"
        print("0011: 업무·감사 전체 행 동일, 늘어난 것은 함수 2개와 트리거 2개")
        refused = compose("run", "--rm", "--no-deps", "-T", "previous-fresh", capture=True, check=False)
        assert refused.returncode and "UNSAFE_LEDGER_DB_ROLE_OR_SCHEMA" in refused.stderr, "PREVIOUS_STARTED"

        # 3. 세 버전의 앱이 같은 0011 DB에 쓴다.
        up(*(kind + name for name in ("fresh", "legacy") for kind in ("now-", "bypass-previous-", "bypass-main-")))
        with ThreadPoolExecutor(2) as pool:
            proofs = list(pool.map(lambda pair: prepare("now", pair[0], "guard", pair[1]),
                                   (("fresh", fresh), ("legacy", legacy))))
        for name, proof in zip(("fresh", "legacy"), proofs):
            print(f"0011 {name}:", json.dumps(proof["summary"], ensure_ascii=False))
        for name, proof in zip(("fresh", "legacy"), proofs):
            seen = server_errors(compose("logs", "--no-color", "--no-log-prefix", "now-" + name, capture=True).stdout)
            for number, expected in proof["errors"].items():
                assert seen.pop(number) == tuple(expected), "SERVER_LOG_MISMATCH"
            assert {stage for stage, _ in seen.values()} <= {"SERVER"}, "UNEXPECTED_SERVER_LOG"
            pg = compose("logs", "--no-color", "--no-log-prefix", "db-" + name, capture=True)
            pg = pg.stdout + pg.stderr
            assert pg.count("LAB_CASE_HELD") == proof["summary"]["database_refusals"], "DATABASE_REFUSALS_CHANGED"
            assert "DETAIL:" not in pg, "DATABASE_LOG_CHANGED"
            assert not any(word in pg for word in proof["markers"]), "VALUE_IN_DATABASE_LOG"
        print("로그: 앱은 허용 형식만, DB의 LAB_CASE_HELD에는 DETAIL과 합성 식별자 없음")

        # 4. 변경 전 백업을 다른 클러스터에 복원해 #35로 되돌아간다.
        subprocess.run(["docker", "exec", "-i", compose("ps", "-q", "db-restored", capture=True).stdout.strip(),
                        "pg_restore", "-U", "rehearsal", "-d", "rehearsal", "--no-owner", "--no-privileges",
                        "--exit-on-error"], input=dump, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        prepare("previous", "restored")
        restored = prepare("now", "restored", "state", {})
        assert restored["versions"] == ["0010_corrections"] and restored["rows"] == reached["fresh"]["rows"], "RESTORE_CHANGED"
        assert sorted(restored["catalog"]) == sorted(reached["fresh"]["catalog"]), "RESTORE_CATALOG_CHANGED"
        up("previous-restored")
        prepare("now", "restored", "rollback", fresh)
        compose("stop", "-t", "2", "previous-restored")
        print("복귀: 변경 전 백업의 별도 복원본에서 #35 기동·로그인·보류 거부·정상 종결 확인")

        # 5. 복원본을 하나씩 망가뜨려 이관과 기동이 쓰기 전에 멈추는지 본다.
        print("중지 원인:", json.dumps(prepare("now", "restored", "damage", {})["codes"]))
    finally:
        compose("down", "--timeout", "2", check=False)
        subprocess.run(["docker", "image", "rm", *(f"{project}-{v}" for v in ("now", "previous", "main"))],
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


if __name__ == "__main__":
    main()
