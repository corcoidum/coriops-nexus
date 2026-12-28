"""4A 전용. 같은 합성 암호문을 새 격리 클러스터마다 복원해 봉인본 E의 차단, 작업본 W의 대조군, 외부 근거 대조를 실측한다.

main·#35·#36은 고정 커밋으로 만든 실제 서버와 준비 작업이다. 호스트 포트·기존 컨테이너·볼륨은 쓰지 않는다. 값과 행은 출력하지 않는다.
"""

from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
from ipaddress import ip_network
import json
import os
from pathlib import Path
import secrets
import shutil
import subprocess
import sys
import tempfile
from time import monotonic
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from scripts.restore_cases import GATE_COUNTS, LEGACY_COUNTS  # noqa: E402  외부 패키지가 없는 사전 원장

VERSIONS = {"main": "800ba1661bf7e5ca43aa470a2a1649673cf1b789",  # 0005_lab_cases
            "pr35": "e5b93726519b5537af68cb2392d9133b3a16318c",  # 0010_corrections
            "pr36": "631d7d7546fb8a407887f324db46f1bd1912242a",  # 0011_lab_hold_guard
            "now": None}
COPIES = ("e", "e-layers", "e-omitted", "w-open", "w-supplement", "w-now", "w-refused")
LEGACY = ("e-legacy", "w-legacy", "w-old", "w-closed", "w-early", "w-raise", "w-exit", "w-halt", "w-fault",
          "w-wait")
# 관문 없는 위험 재현용 대조군 셋만 열린 채로 만든다. 나머지 작업본은 네트워크를 열기 전의 초기화 단계에서 닫는다.
CONTROLS = ("w-open", "w-now", "w-legacy")
CLOSED = tuple(name for name in (*COPIES, *LEGACY) if name.startswith("w-") and name not in CONTROLS)
CLOSE = "ALTER DATABASE coriops_restore_test SET default_transaction_read_only = on;\n"
CLUSTERS = ("source", "source-legacy", *COPIES, *LEGACY)
NAME = "테스트혈액"  # 근거와 앱에 쓰는 합성 이름. 도구의 출력과 DB 로그에 나오면 실패다.
SEALED_DB, OPEN_DB = "coriops_restore_test", "coriops"
REFUSED = "pg_hba.conf rejects connection"
# prepare_db는 구버전에서 원인을 ValueError로만 출력한다. 원인 코드는 같은 이미지에서 함수를 직접 불러 확인한다.
CAUSE = """
from sqlalchemy import create_engine
from scripts.prepare_db import prepare
with create_engine('postgresql+psycopg://').begin() as db:
    try:
        prepare(db)
    except ValueError as error:
        raise SystemExit('CAUSE ' + str(error)) from None
"""


def stack(project, passwords, archives, keys, nets, close):
    """클러스터마다 내부 전용 망과 암호가 다르다. 읽기 컨테이너에는 관리자·앱 암호를 주지 않는다."""
    services = {}
    for name in CLUSTERS:
        secret, net = passwords[name], {name: None}
        safe = dict(networks=net, read_only=True, cap_drop=["ALL"], security_opt=["no-new-privileges:true"],
                    tmpfs=["/tmp:size=64m,mode=1777,noexec,nosuid"])
        database = OPEN_DB if name[0] in "sw" else SEALED_DB
        base = dict(PGHOST="db-" + name, PGPORT="5432", PGDATABASE=database, CORIOPS_DATABASE_URL="postgresql+psycopg://")
        admin = dict(PGUSER="rehearsal", PGPASSWORD=secret["admin"])
        app = dict(PGUSER="nexus_app", PGPASSWORD=secret["app"])
        reader = dict(PGUSER="nexus_backup", PGPASSWORD=secret["reader"])
        others = dict(CORIOPS_APP_PASSWORD=secret["app"], CORIOPS_BACKUP_PASSWORD=secret["reader"])
        probe = dict(PYTHONPATH="/workspace/tests/prototype", SYNTHETIC_RESTORE_PROJECT=project)
        services["db-" + name] = dict(
            image="postgres:16.14-alpine", networks=net, tmpfs=["/var/lib/postgresql/data"],
            command=["postgres", "-c", f"cluster_name={project}-{name}"],
            volumes=[f"{close}:/docker-entrypoint-initdb.d/close.sql:ro"] if name in CLOSED else [],
            environment=dict(POSTGRES_DB=OPEN_DB if name.startswith("source") else SEALED_DB, POSTGRES_USER="rehearsal",
                             POSTGRES_PASSWORD=secret["admin"]),
            healthcheck=dict(test=["CMD", "pg_isready", "-h", "127.0.0.1", "-U", "rehearsal"],
                             interval="1s", timeout="3s", retries=60))
        services["archive-" + name] = dict(
            safe, image=f"{project}-backup", user=f"{getattr(os, 'getuid', lambda: 0)()}:{getattr(os, 'getgid', lambda: 0)()}",
            environment=dict(base, **(reader if name == "source" else admin), CORIOPS_ALLOW_SYNTHETIC_RESTORE="1"),
            volumes=[f"{archives}:/backups"] if name.startswith("source") else [f"{archives}:/backups:ro", f"{keys}:/keys:ro"])
        services["admin-" + name] = dict(safe, image=f"{project}-now", environment=dict(base, **admin, **others, **probe))
        services["reader-" + name] = dict(safe, image=f"{project}-now", environment=dict(base, **reader, **probe))
        for version in VERSIONS:
            services[f"prepare-{version}-{name}"] = dict(
                safe, image=f"{project}-{version}", command=["python", "-m", "scripts.prepare_db"],
                environment=dict(base, **admin, **others))
            for kind, account in (("app", admin if version == "main" else app), ("asreader", reader)):
                services[f"{kind}-{version}-{name}"] = dict(
                    safe, image=f"{project}-{version}", command=["python", "-m", "app.ledger_server"],
                    environment=dict(base, **account),
                    healthcheck=dict(test=["CMD", "python", "-c",
                                           "import socket; socket.create_connection(('127.0.0.1', 8000), 2).close()"],
                                     interval="1s", timeout="3s", retries=60))
    services["keys"] = dict(image=f"{project}-backup", network_mode="none", entrypoint=[], read_only=True, cap_drop=["ALL"],
                            user=services["archive-e"]["user"], volumes=[f"{keys}:/keys"])
    return json.dumps(dict(services=services, networks={
        name: {"internal": True, "ipam": {"config": [{"subnet": str(net)}]}} for name, net in zip(CLUSTERS, nets)}))


def subnets():
    """앱의 허용 대역(172.16.0.0/12) 안에서 비어 있는 /23을 골라 나눈다. Docker 기본 배정은 망이 많으면 대역 밖으로
    나가고, 그러면 앱이 업무 요청에 닿기 전에 접속부터 거부해 차단 시험과 대조군이 모두 무의미해진다."""
    ids = subprocess.check_output(["docker", "network", "ls", "-q"], text=True).split()
    found = json.loads(subprocess.check_output(["docker", "network", "inspect", *ids], text=True))
    used = [ip_network(c["Subnet"]) for n in found for c in n["IPAM"].get("Config") or [] if ":" not in c.get("Subnet", ":")]
    free = [net for net in ip_network("172.16.0.0/12").subnets(new_prefix=23) if not any(net.overlaps(u) for u in used)]
    if not free:
        raise SystemExit("NO_FREE_TEST_NETWORK")
    return list(secrets.choice(free).subnets(new_prefix=28))


def build(project):
    def one(item):
        version, sha = item
        file = "Dockerfile.backup" if version == "backup" else "Dockerfile.prototype"
        cmd = ["docker", "build", "-q", "-f", file, "-t", f"{project}-{version}"]
        if sha is None:
            subprocess.run([*cmd, "."], cwd=ROOT, check=True, stdout=subprocess.DEVNULL)
        else:
            source = subprocess.run(["git", "archive", sha], cwd=ROOT, check=True, stdout=subprocess.PIPE).stdout
            subprocess.run([*cmd, "-"], input=source, check=True, stdout=subprocess.DEVNULL)

    with ThreadPoolExecutor(3) as pool:
        list(pool.map(one, (*VERSIONS.items(), ("backup", None))))


def together(*jobs):
    """서로 다른 클러스터만 쓰는 단계를 함께 실행한다. 하나라도 실패하면 예외를 그대로 올린다."""
    with ThreadPoolExecutor(4) as pool:
        return [job.result() for job in [pool.submit(*job) for job in jobs]]


def existing():
    """이 리허설 밖의 컨테이너와 볼륨. 만들거나 지우지 않았는지 끝에서 비교한다."""
    return {kind: set(subprocess.check_output(["docker", *args], text=True).split()) for kind, args in (
        ("containers", ("ps", "-aq", "--no-trunc")), ("volumes", ("volume", "ls", "-q")))}


class Rehearsal:
    SAFE = ("RESTORE_PROBE_FAILED ", "RESTORE_VARIANT ", "RESTORE_STOPPED ")

    def __init__(self, project, config, passwords):
        self.project, self.passwords = project, passwords
        self.env = {k: v for k, v in os.environ.items() if not k.startswith(("CORIOPS_", "PG", "COMPOSE_"))}
        self.cmd = ["docker", "compose", "--env-file", os.devnull, "-p", project, "-f", str(config)]

    def compose(self, *args, check=True, stdin=""):
        done = subprocess.run([*self.cmd, *args], cwd=ROOT, env=self.env, input=stdin, text=True, capture_output=True)
        if check and done.returncode:
            # 합성 자료라도 예외 원문은 옮기지 않는다. 시험 클라이언트와 도구가 정한 고정 표시만 보여 준다.
            safe = [line for line in done.stderr.splitlines()
                    if line.startswith(self.SAFE)]
            step = next((arg for arg in args if arg.startswith(("db-", "app-", "asreader-", "admin-", "reader-", "prepare-", "archive-"))), args[0])
            raise RuntimeError("RESTORE_REHEARSAL_STEP_FAILED: " + " ".join([step, args[-1][:40], *safe]))
        return done

    def up(self, *names):
        self.compose("up", "-d", "--no-deps", "--wait", *names)

    def stop(self, *names):
        self.compose("stop", "-t", "2", *names)

    def run(self, service, *command, database=None, stdin="", check=True, env=()):
        options = [f"PGDATABASE={database}"] if database else []
        return self.compose("run", "--rm", "--no-deps", "-T", *(v for e in (*options, *env) for v in ("-e", e)),
                            service, *command, stdin=stdin, check=check)

    def probe(self, service, mode, context=None, **options):
        return json.loads(self.run(service, "python", "-m", "scripts.restore_probe", mode,
                                   stdin=json.dumps(context or {}), **options).stdout)

    def refused(self, service, *causes, command=(), **options):
        """실패했다는 사실만으로는 부족하다. 예상한 원인으로 멈췄는지 확인한다."""
        done = self.run(service, *command, check=False, **options)
        if not done.returncode or not any(cause in done.stderr for cause in causes):
            raise RuntimeError("RESTORE_REHEARSAL_UNEXPECTED_RESULT: " + service)

    def local(self, name, sql, database="postgres"):
        """컨테이너 안의 로컬 소켓. 봉인 뒤에는 관리자의 유일한 경로다."""
        return self.compose("exec", "-T", "-e", "PGPASSWORD=" + self.passwords[name]["admin"], "db-" + name, "psql", "-XAtq",
                            "-U", "rehearsal", "-d", database, "-v", "ON_ERROR_STOP=1", "-c", sql).stdout.strip()

    def database_log(self, name, phrase):
        done = self.compose("logs", "--no-color", "--no-log-prefix", "db-" + name)
        return (done.stdout + done.stderr).count(phrase)

    def seal(self, name):
        done = json.loads(self.run("admin-" + name, "python", "-m", "scripts.restore_seal", "seal").stdout)
        assert done["status"] == "SEALED"
        status = json.loads(self.run("reader-" + name, "python", "-m", "scripts.restore_seal", "status").stdout)
        assert status == done
        return done["version"]

    def gate(self, name, value):
        done = self.run("admin-" + name, "python", "-m", "scripts.restore_gate", database=SEALED_DB, stdin=json.dumps(value))
        assert NAME not in done.stdout + done.stderr and not self.database_log(name, NAME), "NAME_LOGGED"
        assert self.local(name, "SHOW default_transaction_read_only", SEALED_DB) == "off", "GATE_NOT_OPEN"
        return json.loads(done.stdout)

    def open_name(self, name):
        """작업본만 여는 단계. 접속 중인 DB는 이름을 바꿀 수 없어 postgres DB에서 실행한다."""
        assert name.startswith("w-")
        self.local(name, f"ALTER DATABASE {SEALED_DB} RENAME TO {OPEN_DB}")

    def peel(self, name):
        """버릴 사본에서 접속 규칙만 걷어 나머지 겹을 따로 시험한다. 봉인본 E에는 쓰지 않는다."""
        assert name in ("e-layers", "e-legacy")
        self.compose("exec", "-T", "-u", "postgres", "-e", "PGPASSWORD=" + self.passwords[name]["admin"], "db-" + name, "sh", "-ec",
                     "printf 'local all all scram-sha-256\\nhost all all all scram-sha-256\\n' > \"$PGDATA/pg_hba.conf\" "
                     "&& psql -XAtq -U rehearsal -d postgres -c 'SELECT pg_reload_conf()'")


def prepare_source(r):
    """#35와 main의 실제 서버로 합성 원본을 만들고, 복원점 앞뒤의 기준을 따로 남긴다."""
    r.up("db-source", "db-source-legacy")
    together((r.run, "prepare-pr35-source"), (r.up, "app-main-source-legacy"))
    r.up("app-pr35-source")
    context, legacy = together((r.probe, "admin-source", "seed"), (r.probe, "admin-source-legacy", "seed_legacy"))
    legacy["rows"] = r.probe("admin-source-legacy", "state")["rows"]

    def backup(name, recipient):
        return r.run("archive-" + name, "backup", env=["CORIOPS_BACKUP_RECIPIENT=" + recipient]).stdout.splitlines()[-1]

    r.run("keys", "age-keygen", "-o", "/keys/identity.key")
    recipient = r.run("keys", "age-keygen", "-y", "/keys/identity.key").stdout.strip()
    context["phases"] = [r.probe("admin-source", "capture", dict(context, phase=0))]
    # 쓰기를 멈춘 시점까지 담은 백업이다. 호스트와 컨테이너의 시계를 섞지 않는다.
    context["restored_at"] = context["phases"][0]["outage"]
    files = dict(zip(("source", "legacy"), together((backup, "source", recipient), (backup, "source-legacy", recipient))))
    legacy = r.probe("admin-source-legacy", "change_legacy", legacy)
    r.stop("app-main-source-legacy")
    for phase, mode in ((1, "change_one"), (2, "change_rest")):
        context = r.probe("admin-source", mode, context)
        context["phases"].append(r.probe("admin-source", "capture", dict(context, phase=phase)))
    r.stop("app-pr35-source")
    return context, legacy, files


def states(r, account, *names):
    return dict(zip(names, together(*((r.probe, account + name, "state") for name in names))))


def check_sealed(r, context, rows):
    """E와 0005 봉인본. 실제 서버·준비를 실행한 뒤에도 행·감사·역할·권한·설정이 처음과 같아야 한다."""
    before = states(r, "reader-", "e", "e-legacy")
    assert before["e"]["rows"] == rows["source"] and before["e-legacy"]["rows"] == rows["source-legacy"], "RESTORED_ROWS_CHANGED"
    assert before["e"]["tail"] == [context["phases"][0]["audit"]["count"], context["phases"][0]["audit"]["last_hash"]]
    roles = sorted(row[1] for row in before["e"]["catalog"] if row[0] == "role" and not row[1].startswith("pg_"))
    assert roles == ["nexus_backup", "rehearsal"], "UNEXPECTED_ROLES"
    r.probe("reader-e", "sealed")
    r.probe("admin-e", "tcp_refused")
    seen = r.database_log("e", REFUSED)
    attempts = [("app-main-e", REFUSED), ("app-main-e-legacy", REFUSED)]
    for version in ("pr35", "pr36", "now"):
        attempts += [(f"app-{version}-e", "OperationalError"), (f"prepare-{version}-e", "OperationalError"),
                     # 읽기 계정을 앱에 잘못 넣어도 기동 검사가 거부한다.
                     (f"asreader-{version}-e", "UNSAFE_LEDGER_DB_ROLE_OR_SCHEMA")]
    with ThreadPoolExecutor(4) as pool:
        list(pool.map(lambda attempt: r.refused(*attempt), attempts))
    assert r.database_log("e", REFUSED) >= seen + 7, "REFUSAL_CAUSE_MISSING"
    for name in ("w-open", "source"):  # 다른 클러스터의 망에서는 E에 닿지 않는다.
        address = json.loads(subprocess.check_output(
            ["docker", "inspect", "--format", "{{json .NetworkSettings.Networks}}",
             r.compose("ps", "-q", "db-e").stdout.strip()], text=True))
        r.probe("reader-" + name, "unreachable", dict(names=["db-e"], addresses=[n["IPAddress"] for n in address.values()]))
    return before


def check_layers(r, legacy):
    """접속 규칙을 걷어 낸 버릴 사본. 기본 읽기 전용만으로는 부족하지만 남은 겹이 실수한 구버전을 어떻게 막는지 본다."""
    def peeled(name):
        r.peel(name)
        r.probe("admin-" + name, "default_is_not_enough")

    together((peeled, "e-layers"), (peeled, "e-legacy"))
    before = r.probe("admin-e-layers", "state")
    r.refused("admin-e-layers", "RESTORE_STOPPED (RESTORE_COPY_SEALED)", command=("python", "-m", "scripts.restore_seal", "seal"))
    r.refused("reader-e-layers", "RESTORE_COPY_NOT_SEALED: CONNECTION_RULES_OPEN)",
              command=("python", "-m", "scripts.restore_seal", "status"))
    cause = ("python", "-c", CAUSE)
    names = {SEALED_DB: "DEDICATED_DATABASE_REQUIRED", OPEN_DB: "UNEXPECTED_EXISTING_ROLES"}
    for database, expected in names.items():
        if database == OPEN_DB:
            r.local("e-layers", f"ALTER DATABASE {SEALED_DB} RENAME TO {OPEN_DB}")
            before = r.probe("admin-e-layers", "state", database=database)
        attempts = [("prepare-now-e-layers", "DB_PREPARATION_FAILED (RESTORE_COPY_SEALED)", ()),
                    ("app-main-e-layers", "Can't locate revision identified by '0010_corrections'", ())]
        for version in ("pr35", "pr36"):
            attempts += [(f"prepare-{version}-e-layers", "DB_PREPARATION_FAILED (ValueError)", ()),
                         (f"prepare-{version}-e-layers", "CAUSE " + expected, cause)]
        attempts += [(f"app-{version}-e-layers", "OperationalError", ()) for version in ("pr35", "pr36", "now")]
        with ThreadPoolExecutor(4) as pool:
            list(pool.map(lambda a: r.refused(a[0], a[1], command=a[2], database=database), attempts))
        assert r.probe("admin-e-layers", "state", database=database) == before, "LAYERED_COPY_CHANGED"
    # main은 관리 계정으로도, 읽기 계정으로도 뜰 수 있다. 떠 있는 동안 아무것도 저장하지 못해야 한다.
    phrase = "in a read-only transaction"
    for kind in ("app", "asreader"):
        r.up(f"{kind}-main-e-legacy")
        seen = r.database_log("e-legacy", phrase)
        found = r.probe("admin-e-legacy", "main_writes", dict(legacy, host=f"{kind}-main-e-legacy"))
        r.stop(f"{kind}-main-e-legacy")
        assert found["unchanged"] and not found["closed"] and set(found["statuses"]) <= {500, 0}, "SEALED_MAIN_WROTE"
        assert r.database_log("e-legacy", phrase) >= seen + 3, "REFUSAL_CAUSE_MISSING"


def check_controls(r, context, legacy, reports):
    """막지 않은 같은 복원본. 여기서 정상 동작하지 않으면 앞의 거부는 증거가 아니다."""
    def opened(name):
        # 닫힌 채로 만들지 않은 사본에는 관문을 두지 않는다. 닫아 주지도 않는다.
        before = r.probe("admin-" + name, "state", database=SEALED_DB)
        r.refused("admin-" + name, "RESTORE_STOPPED (WORK_COPY_NOT_CLOSED)", command=("python", "-m", "scripts.restore_gate"),
                  stdin="{}", database=SEALED_DB)
        assert r.probe("admin-" + name, "state", database=SEALED_DB) == before, "REFUSED_COPY_CHANGED"
        r.refused("prepare-now-" + name, "DB_PREPARATION_FAILED (DEDICATED_DATABASE_REQUIRED)", database=SEALED_DB)
        r.open_name(name)

    together(*((opened, name) for name in CONTROLS))
    r.refused("admin-w-open", "DEDICATED_RESTORE_REQUIRED", command=("python", "-m", "scripts.restore_gate"), stdin="{}")

    def previous():
        r.run("prepare-pr35-w-open")
        r.up("app-pr35-w-open")
        r.probe("admin-w-open", "open_copy", dict(context, host="app-pr35-w-open", hazards=True))
        assert r.probe("admin-w-open", "state")["version"] == "0010_corrections"

    def current():
        r.run("prepare-pr36-w-now")
        r.up("app-pr36-w-now")
        r.probe("admin-w-now", "open_copy", dict(context, host="app-pr36-w-now", hazards=False))
        r.stop("app-pr36-w-now")
        before = r.probe("admin-w-now", "state")
        assert before["version"] == "0011_lab_hold_guard"
        # #36 준비로 0011이 된 사본은 #35로 되돌릴 수 없다. 같은 암호문의 새 복원본(w-open)이 복귀 경로다.
        r.refused("app-pr35-w-now", "UNSAFE_LEDGER_DB_ROLE_OR_SCHEMA")
        r.refused("prepare-pr35-w-now", "DB_PREPARATION_FAILED")
        r.refused("app-main-w-now", "Can't locate revision identified by '0011_lab_hold_guard'")
        assert r.probe("admin-w-now", "state") == before, "REFUSED_COPY_CHANGED"
        r.run("prepare-now-w-now")
        r.up("app-now-w-now")
        assert r.probe("admin-w-now", "state")["rows"] == before["rows"], "REPREPARED_ROWS_CHANGED"

    def oldest():
        r.up("app-main-w-legacy")
        found = r.probe("admin-w-legacy", "main_writes", dict(legacy, host="app-main-w-legacy"))
        assert found == dict(statuses=[303, 303, 303], unchanged=False, closed=True), f"MAIN_CONTROL_FAILED {found}"

    def gated():
        done = r.gate("w-supplement", reports["e"])
        assert done == dict(status="GATED", version="0010_corrections", **GATE_COUNTS), f"GATE_COUNT_MISMATCH {done}"
        r.open_name("w-supplement")
        r.run("prepare-pr35-w-supplement")
        r.up("app-pr35-w-supplement")
        found = r.probe("admin-w-supplement", "supplement", dict(context, host="app-pr35-w-supplement"))
        # 앱의 500이 다른 오류가 아니라 관문의 거부였는지 DB 로그의 횟수로 맞춘다.
        assert sum(r.database_log("w-supplement", "ERROR:  " + code) for code in (
            "RESTORE_INTAKE_BLOCKED", "RESTORE_CLOSE_BLOCKED")) == found["blocked"], "GATE_CAUSE_MISMATCH"

    def gated_legacy():
        done = r.gate("w-old", reports["e-legacy"])
        assert done == dict(status="GATED", version="0005_lab_cases", **LEGACY_COUNTS), f"GATE_COUNT_MISMATCH {done}"
        r.open_name("w-old")
        r.up("app-main-w-old")
        found = r.probe("admin-w-old", "supplement_legacy", dict(legacy, host="app-main-w-old"))
        assert sum(r.database_log("w-old", "ERROR:  " + code) for code in (
            "RESTORE_INTAKE_BLOCKED", "RESTORE_CLOSE_BLOCKED")) == found["blocked"], "GATE_CAUSE_MISMATCH"

    def stays_closed(name):
        """거부되거나 끊긴 작업본을 새 연결과 main 서버로 확인한다. 업무 행도 성공 감사도 늘지 않아야 한다."""
        r.open_name(name)
        before = r.probe("admin-" + name, "state")
        assert before["rows"] == legacy["rows"], "REFUSED_COPY_CHANGED"
        r.refused("prepare-now-" + name, "DB_PREPARATION_FAILED (RESTORE_COPY_SEALED)")
        r.up("app-main-" + name)
        found = r.probe("admin-" + name, "main_writes", dict(legacy, host="app-main-" + name))
        r.stop("app-main-" + name)
        assert found["unchanged"] and not found["closed"] and set(found["statuses"]) <= {500, 0}, "REFUSED_COPY_WROTE"
        assert r.probe("admin-" + name, "state") == before, "REFUSED_COPY_CHANGED"

    def refused_gate():
        """미해결 회차 하나를 뺀 결과."""
        value = json.loads(json.dumps(reports["e"]))
        value["report"]["receipts"].pop(context["keys"]["R6"])
        r.refused("admin-w-refused", "RESTORE_STOPPED (RESTORE_REPORT_MISMATCH)", command=("python", "-m", "scripts.restore_gate"),
                  stdin=json.dumps(value), database=SEALED_DB)
        r.open_name("w-refused")
        before = r.probe("admin-w-refused", "state")
        for version, cause in (("pr35", "DB_PREPARATION_FAILED"), ("pr36", "DB_PREPARATION_FAILED"),
                               ("now", "DB_PREPARATION_FAILED (RESTORE_COPY_SEALED)")):
            r.refused(f"prepare-{version}-w-refused", cause)
        r.refused("app-pr35-w-refused", "OperationalError")
        assert r.probe("admin-w-refused", "state") == before, "REFUSED_COPY_CHANGED"

    def refused_input():
        r.probe("admin-w-closed", "bad_inputs", dict(value=reports["e-legacy"]), database=SEALED_DB)
        assert not r.database_log("w-closed", NAME), "NAME_LOGGED"
        stays_closed("w-closed")

    def refused_early():
        """대상은 맞지만 사본 검사에서 멈춘다. 바른 근거를 내도 관문까지 가지 않는다."""
        r.local("w-early", "CREATE ROLE synthetic_login LOGIN")
        r.refused("admin-w-early", "RESTORE_STOPPED (RESTORE_ROLES_PRESENT)", command=("python", "-m", "scripts.restore_gate"),
                  stdin=json.dumps(reports["e-legacy"]), database=SEALED_DB)
        stays_closed("w-early")

    def stopped(name, stage):
        r.probe("admin-" + name, "stopped_gate", dict(stage=stage, value=reports["e-legacy"]), database=SEALED_DB)
        assert not r.database_log(name, NAME), "NAME_LOGGED"
        stays_closed(name)

    together((previous,), (current,), (oldest,), (gated,), (gated_legacy,), (refused_gate,), (refused_input,), (refused_early,),
             (stopped, "w-raise", "raise"), (stopped, "w-exit", "exit"), (stopped, "w-halt", "halt"), (stopped, "w-fault", "unprotected"),
             (stopped, "w-wait", "wait"))


def main():
    started = monotonic()
    endpoint = os.environ.get("DOCKER_HOST") or subprocess.check_output(
        ["docker", "context", "inspect", "--format", "{{.Endpoints.docker.Host}}"], text=True).strip()
    if not endpoint.startswith(("unix://", "npipe://")) or (
            os.environ.get("DOCKER_HOST") and os.environ.get("DOCKER_CONTEXT")):
        raise SystemExit("LOCAL_DOCKER_REQUIRED")
    ledger = sha256((ROOT / "scripts/restore_cases.py").read_bytes()).hexdigest()
    print("사전 원장:", ledger[:16], flush=True)
    outside = existing()
    project = "nx-restore-" + uuid4().hex[:12]
    base = Path(tempfile.gettempdir()).resolve()
    if base.is_relative_to(ROOT):
        raise SystemExit("EXTERNAL_TEMP_DIRECTORY_REQUIRED")
    nets = subnets()
    work = Path(tempfile.mkdtemp(prefix=project, dir=base))
    archives, keys, config = work / "archives", work / "keys", work / "stack.json"
    archives.mkdir()
    keys.mkdir()
    passwords = {name: {kind: secrets.token_hex(24) for kind in ("admin", "app", "reader")} for name in CLUSTERS}
    close = work / "close.sql"
    close.write_text(CLOSE, encoding="utf-8")
    config.touch(mode=0o600)
    config.write_text(stack(project, passwords, archives, keys, nets, close), encoding="utf-8")
    r = Rehearsal(project, config, passwords)
    try:
        build(project)
        context, legacy, files = prepare_source(r)
        originals = states(r, "admin-", "source", "source-legacy")
        rows = {"source": context["phases"][0]["state_rows"]["rows"], "source-legacy": legacy["rows"]}
        digests = {name: sha256((archives / name).read_bytes()).hexdigest() for name in files.values()}
        assert all((archives / name).read_bytes().startswith(b"age-encryption.org/v1\n") for name in digests), "NOT_ENCRYPTED"
        together(*((r.probe, "admin-" + name, "wrong_target", dict(command="seal", reconcile="SYNTHETIC_RESTORE_REQUIRED"))
                   for name in originals))
        print("원본: #35와 main의 서버로 생성, 사전 원장과 일치. 암호문 2개", flush=True)

        def restore(name):
            r.up("db-" + name)
            # 닫힌 작업본에는 이 복원 명령의 연결만 명시적으로 쓴다. 복원 전후 모두 새 연결은 읽기 전용이다.
            shown = "on" if name in CLOSED else "off"
            assert r.local(name, "SHOW default_transaction_read_only", SEALED_DB) == shown, "WORK_COPY_NOT_CLOSED"
            if name == "w-open":  # 닫히지 않은 사본에는 쓰기 예외를 주지 않는다.
                r.refused("archive-" + name, "WORK_COPY_NOT_CLOSED", command=("restore-test", files["source"]),
                          database=SEALED_DB, env=["CORIOPS_RESTORE_CLOSED_COPY=1"])
            r.run("archive-" + name, "restore-test", files["legacy" if name in LEGACY else "source"],
                  database=SEALED_DB, env=["CORIOPS_RESTORE_CLOSED_COPY=1"] if name in CLOSED else ())
            assert r.local(name, "SHOW default_transaction_read_only", SEALED_DB) == shown, "WORK_COPY_NOT_CLOSED"

        with ThreadPoolExecutor(4) as pool:
            list(pool.map(restore, (*COPIES, *LEGACY)))
        together((r.probe, "admin-e", "wrong_target", dict(command="gate", reconcile="RESTORE_COPY_NOT_SEALED: "
                                                           "CONNECTION_RULES_OPEN,READ_ONLY_DEFAULT_MISSING,READER_CAN_WRITE")),
                 (lambda: r.probe("admin-w-open", "wrong_target", dict(command="seal", reconcile="SYNTHETIC_RESTORE_REQUIRED"),
                                  database=SEALED_DB),),
                 (r.probe, "admin-e-omitted", "omit_audit", context))
        with ThreadPoolExecutor(4) as pool:
            sealed = dict(zip(("e", "e-layers", "e-omitted", "e-legacy"),
                              pool.map(r.seal, ("e", "e-layers", "e-omitted", "e-legacy"))))
        assert sealed == {"e": "0010_corrections", "e-layers": "0010_corrections", "e-omitted": "0010_corrections",
                          "e-legacy": "0005_lab_cases"}

        def sealed_track():
            kept = check_sealed(r, context, rows)
            print("E: 관리자·앱·준비의 접속을 규칙으로 거부, main·#35·#36·현재 기동과 준비 0건, 다른 망에서 연결 불가", flush=True)
            assert r.probe("reader-e-legacy", "state") == kept["e-legacy"], "SEALED_COPY_CHANGED"
            with ThreadPoolExecutor(3) as pool:
                compared = pool.submit(r.probe, "reader-e", "compare", context)
                marker = "MARKER-" + secrets.token_hex(8)
                others = [pool.submit(r.probe, "reader-e", "invalid_keys", dict(context, marker=marker)), pool.submit(r.probe, "reader-e-omitted", "compare_copy", context), pool.submit(check_layers, r, legacy)]
                print("대조:", json.dumps(compared.result()), flush=True)
                [job.result() for job in others]
            assert not r.database_log("e", marker), "MARKER_LOGGED"
            print("겹별: 기본 읽기 전용은 관리 계정이 풀 수 있음. 남은 겹에서 #35·#36 준비와 네 앱의 쓰기 0건", flush=True)
            return kept

        # 작업본의 관문은 봉인본에서 나온 대조 결과로만 만든다.
        reports = dict(zip(("e", "e-legacy"), together((r.probe, "reader-e", "handoff", context),
                                                       (r.probe, "reader-e-legacy", "compare_legacy", legacy))))

        # 두 흐름은 서로 다른 클러스터만 쓴다. E의 시험 중에 W가 실제로 쓰고 있어도 E는 그대로여야 한다.
        with ThreadPoolExecutor(2) as pool:
            tracks = pool.submit(sealed_track), pool.submit(check_controls, r, context, legacy, reports)
            kept = tracks[0].result()
            tracks[1].result()
        print("W: 관문 없는 대조군은 main·#35·#36 정상 업무와 두 위험 재현. 관문은 E의 대조와 건수가 같고 미해결 종결 0건, 거부·중단된 관문 여덟 사본은 닫힌 채 저장 0건", flush=True)

        # 작업본에 쓴 뒤에도 원본·E·암호문은 처음과 같다.
        assert r.probe("reader-e", "state") == kept["e"], "SEALED_COPY_CHANGED"
        json.loads(r.run("reader-e", "python", "-m", "scripts.restore_seal", "status").stdout)
        assert states(r, "admin-", *originals) == originals, "SOURCE_CHANGED"
        assert {name: sha256((archives / name).read_bytes()).hexdigest() for name in digests} == digests, "ARCHIVE_CHANGED"
        assert sha256((ROOT / "scripts/restore_cases.py").read_bytes()).hexdigest() == ledger, "LEDGER_CHANGED"
    finally:
        r.compose("down", "--timeout", "2", check=False)
        subprocess.run(["docker", "image", "rm", *(f"{project}-{v}" for v in (*VERSIONS, "backup"))],
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        # 삭제 직전 실제 절대 경로가 이번 리허설 디렉터리인지 다시 확인한다.
        if work.resolve().parent != base or work.is_symlink():
            raise RuntimeError("TEMP_PATH_CHANGED")
        shutil.rmtree(work)
    left = {kind: {item for item in found if item not in outside[kind]} for kind, found in existing().items()}
    ours = subprocess.check_output(["docker", "ps", "-aq", "--filter", f"label=com.docker.compose.project={project}"], text=True)
    print(json.dumps(dict(decision="HOLD_EXCEL", source_unchanged=True, sealed_unchanged=True, leftover=len(ours.split()),
                          new_volumes=len([v for v in left["volumes"] if project in v]), seconds=round(monotonic() - started))))


if __name__ == "__main__":
    main()
