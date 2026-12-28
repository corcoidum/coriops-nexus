"""4B 전용. 새 합성 PG16에서 앱 중지·닫기·이관·새 앱 기동을 각 세대의 실제 서버로 실측한다.

고정 커밋의 이미지를 쓰고 호스트 포트·기존 컨테이너·볼륨은 쓰지 않는다. 연결을 강제로 끊지 않는다. 값과 행은 출력하지 않는다.
"""

from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
import json
import os
from pathlib import Path
import secrets
import shutil
import subprocess
import sys
import tempfile
from time import monotonic, sleep
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from scripts import cutover_cases as cases  # noqa: E402  외부 패키지가 없는 사전 원장
from scripts.cutover_guard import OLD, NEW, check_guard  # noqa: E402
from scripts.restore_rehearsal import Rehearsal, existing, subnets, together  # noqa: E402


VERSIONS = {"main": "800ba1661bf7e5ca43aa470a2a1649673cf1b789",  # 0005. 관리 계정으로 뜨는 앱
            "pr29": "970ec76fe02a3fd9e9093ab48e36f77b5debc05c",  # 0008_lab_holds
            "pr30": "a10464da45436a1cd04fdaa616da926dad8c7e09",  # 0009_form_events
            "pr31": "99638c6c9631062d8a38317752e068c58a995859",  # 0010_corrections
            "pr35": "e5b93726519b5537af68cb2392d9133b3a16318c",  # 0010_corrections
            "now": None}
# chain: 세대를 차례로 이관, stall: 중단·경합, fresh: 새 DB, native: 각 세대의 기존 준비가 만든 비교 기준
CLUSTERS = ("chain", "stall", "fresh", "native", "guard")
APPS = {f"app-{version}-chain-{n}": (version, "chain", n) for n, (version, _) in enumerate(cases.STAGES)}
APPS |= {f"idle-{version}-chain-{n}": (version, "chain", n) for n, (version, _) in enumerate(cases.STAGES[:-1])}
APPS |= {"reuse-pr31-chain-3": ("pr31", "chain", 3), "app-pr35-stall-0": ("pr35", "stall", 0),
         "app-pr35-stall-1": ("pr35", "stall", 1), "app-now-stall-2": ("now", "stall", 2),
         "app-now-stall-1": ("now", "stall", 1), "app-now-fresh-1": ("now", "fresh", 1), "app-now-fresh-2": ("now", "fresh", 2)}
APPS |= {OLD: ("pr31", "guard", 0), NEW: ("pr35", "guard", 1)}
KEYS = 5
NO_LOGIN, BAD_PASSWORD = 'role "nexus_app" is not permitted to log in', 'password authentication failed for user "nexus_app"'
TOOL = ("python", "-m", "scripts.migration_cutover")


def stack(project, passwords, exports, nets):
    services = {}
    user = f"{getattr(os, 'getuid', lambda: 0)()}:{getattr(os, 'getgid', lambda: 0)()}"
    health = dict(test=["CMD", "python", "-c", "import socket; socket.create_connection(('127.0.0.1', 8000), 2).close()"],
                  interval="1s", timeout="3s", retries=60)
    for name in CLUSTERS:
        secret = passwords[name]
        safe = dict(networks={name: None}, read_only=True, cap_drop=["ALL"], security_opt=["no-new-privileges:true"],
                    tmpfs=["/tmp:size=64m,mode=1777,noexec,nosuid"])
        base = dict(PGHOST="db-" + name, PGPORT="5432", PGDATABASE="rehearsal", CORIOPS_DATABASE_URL="postgresql+psycopg://")
        admin = dict(PGUSER="rehearsal", PGPASSWORD=secret["admin"])
        reader = dict(PGUSER="nexus_backup", PGPASSWORD=secret["reader"])
        others = dict(CORIOPS_APP_PASSWORD=secret["app"][0], CORIOPS_BACKUP_PASSWORD=secret["reader"])
        probe = dict(PYTHONPATH="/workspace/tests/prototype", SYNTHETIC_CUTOVER_PROJECT=project)
        services["db-" + name] = dict(
            image="postgres:16.14-alpine", networks={name: None}, tmpfs=["/var/lib/postgresql/data"],
            # 준비된 트랜잭션 시험에만 필요한 설정이다. 기본값은 0이다.
            command=["postgres", "-c", f"cluster_name={project}-{name}", "-c", "max_prepared_transactions=2"],
            environment=dict(POSTGRES_DB="rehearsal", POSTGRES_USER="rehearsal", POSTGRES_PASSWORD=secret["admin"]),
            healthcheck=dict(test=["CMD", "pg_isready", "-h", "127.0.0.1", "-U", "rehearsal"],
                             interval="1s", timeout="3s", retries=60))
        # 두 시험 컨테이너는 떠 있기만 하고 명령을 실행할 때만 접속한다. 읽기 쪽에는 관리자·앱 암호가 없다.
        safe_idle = dict(safe, command=["sleep", "infinity"], init=True)
        services["admin-" + name] = dict(safe_idle, image=f"{project}-now", environment=dict(base, **admin, **others, **probe))
        services["reader-" + name] = dict(safe_idle, image=f"{project}-now", environment=dict(base, **reader, **probe))
        for version in VERSIONS:
            services[f"prepare-{version}-{name}"] = dict(
                safe, image=f"{project}-{version}", command=["python", "-m", "scripts.prepare_db"],
                environment=dict(base, **admin, **others))
        server = dict(safe, user=user, volumes=[f"{exports / name}:/exports"], healthcheck=health)
        for app, (version, cluster, number) in APPS.items():
            if cluster == name:
                services[app] = dict(server, image=f"{project}-{version}", command=["python", "-m", "app.ledger_server"],
                                     environment=dict(base, PGUSER="nexus_app", PGPASSWORD=secret["app"][number],
                                                      CORIOPS_EXPORT_DIR="/exports"))
                if app == NEW:
                    # 사전 검사 전에는 새 앱에 전달할 설정이 없다. 통과 뒤 고정한 ID만 사용한다.
                    services[app].update(image="${GUARD_IMAGE:-unselected}", pull_policy="never")
                    services[app]["environment"]["PGPASSWORD"] = "${GUARD_PASSWORD:-}"
        # main은 0008 이후 DB에서 새로 뜨지 못한다. 이미 떠 있던 상태만 기동 검사를 건너뛰어 만든다.
        services["idle-main-" + name] = dict(
            server, image=f"{project}-main", environment=dict(base, **admin),
            command=["python", "-m", "uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000", "--no-access-log"])
    return json.dumps(dict(services=services, networks={
        name: {"internal": True, "ipam": {"config": [{"subnet": str(net)}]}} for name, net in zip(CLUSTERS, nets)}))


def build(project):
    """고정 커밋마다 이미지를 만들고 그 식별값을 돌려준다. 기동한 컨테이너가 지정한 이미지인지 확인할 때 쓴다."""
    def one(item):
        version, sha = item
        cmd = ["docker", "build", "-q", "-f", "Dockerfile.prototype", "-t", f"{project}-{version}"]
        if version in ("pr31", "pr35"):
            cmd.extend(["--label", f"org.opencontainers.image.revision={sha}"])
        source = None if sha is None else subprocess.run(["git", "archive", sha], cwd=ROOT, check=True, stdout=subprocess.PIPE).stdout
        subprocess.run([*cmd, "." if sha is None else "-"], cwd=ROOT, input=source, check=True, stdout=subprocess.DEVNULL)
        return version, subprocess.check_output(["docker", "image", "inspect", "-f", "{{.Id}}", f"{project}-{version}"], text=True).strip()

    with ThreadPoolExecutor(3) as pool:
        images = dict(pool.map(one, VERSIONS.items()))
    assert len({*images.values()}) == len(VERSIONS), "IMAGES_NOT_DISTINCT"
    return images


class Cutover(Rehearsal):
    SAFE = ("CUTOVER_PROBE_FAILED ", "CUTOVER_STEP ", "CUTOVER_STOPPED ", "DB_PREPARATION_FAILED ")

    def __init__(self, project, config, passwords, images, exports):
        super().__init__(project, config, passwords)
        self.images, self.exports = images, exports

    def run(self, service, *command, stdin="", check=True, env=()):
        if not service.startswith(("admin-", "reader-")):
            return super().run(service, *command, stdin=stdin, check=check, env=env)
        return self.compose("exec", "-T", *(v for e in env for v in ("-e", e)), service, *command, stdin=stdin, check=check)

    def probe(self, service, mode, context=None, **options):
        return json.loads(self.run(service, "python", "-m", "scripts.cutover_probe", mode,
                                   stdin=json.dumps(context or {}), **options).stdout)

    def state(self, name, account="admin"):
        return self.probe(f"{account}-{name}", "state")

    def files(self, name):
        return sorted((path.name, sha256(path.read_bytes()).hexdigest()) for path in (self.exports / name).iterdir())

    def tool(self, name, step, *args, value=None, key=None, service=None):
        env = [f"CORIOPS_NEW_APP_PASSWORD={self.passwords[name]['app'][key]}"] if key is not None else ()
        return self.run(service or "admin-" + name, *TOOL, step, *args, stdin=json.dumps(value) if value else "",
                        env=env, check=False)

    def done(self, name, step, *args, **options):
        out = self.tool(name, step, *args, **options)
        if out.returncode:
            raise RuntimeError(f"CUTOVER_STEP_FAILED: {name} {step} " + out.stderr.strip().splitlines()[-1][:120])
        found = json.loads(out.stdout)
        assert found["decision"] == "HOLD_EXCEL"
        return found

    def stopped(self, name, code, step, *args, unchanged=True, **options):
        """고정 원인으로 멈추고, 업무 행·감사·버전·역할·권한·설정이 멈추기 전과 같은지 본다."""
        before = self.state(name) if unchanged else None
        out = self.tool(name, step, *args, **options)
        lines = out.stderr.strip().splitlines()
        assert out.returncode == 1 and not out.stdout and lines[-1:] == [f"CUTOVER_STOPPED ({code})"], \
            f"UNEXPECTED_STOP {name} {step} {code} {lines[-1:] or out.stdout[:80]}"
        assert "Traceback" not in out.stderr
        if unchanged:
            assert self.state(name) == before, f"REFUSED_STEP_CHANGED {code}"

    def start_refused(self, name, service, phrase):
        """앱이나 준비의 기동 실패. DB 로그의 거부 횟수로 원인을 확인한다."""
        seen = self.database_log(name, phrase)
        out = self.run(service, check=False)
        assert out.returncode and self.database_log(name, phrase) > seen, f"UNEXPECTED_START {service}"

    def started(self, service, version):
        """지정한 이미지로 떴는지. 화면이 열렸다는 사실만으로는 어느 버전인지 알 수 없다."""
        self.up(service)
        container = self.compose("ps", "-q", service).stdout.strip()
        found = subprocess.check_output(["docker", "inspect", "-f", "{{.Image}} {{.State.Running}}", container], text=True).split()
        assert found == [self.images[version], "true"], "WRONG_IMAGE"


def check_chain(r, pending_native):
    """0008(#29) → 0009(#30) → 0010(#31) → 같은 0010(#35) → 0011(현재). 업무는 매번 그 세대의 서버로 넣는다."""
    context, name, native = {}, "chain", None
    r.run("prepare-pr29-chain")
    r.started("app-pr29-chain-0", "pr29")
    for stage in range(cases.LAST):
        (version, start), (following, target) = cases.STAGES[stage], cases.STAGES[stage + 1]
        app, idle, new = f"app-{version}-chain-{stage}", f"idle-{version}-chain-{stage}", f"app-{following}-chain-{stage + 1}"
        context = r.probe("admin-chain", "seed", dict(context, stage=stage, host=app))
        r.probe("reader-chain", "compare", dict(stage=stage, resumed=False))
        r.started(idle, version)  # 떠 있지만 아직 DB에 접속하지 않은 같은 버전
        path = ("--from", start, "--to", target)

        # 앱이 붙어 있으면 아무것도 바꾸지 않고 거부한다. 앱은 끊기지 않고 계속 일한다.
        r.stopped(name, "APP_CONNECTED", "close", *path, "--wait", "1")
        r.compose("stop", "-t", "5", app)
        before, files = r.state(name), r.files(name)
        closed = r.done(name, "close", *path)
        shut = r.state(name)
        assert (shut["rows"], shut["tail"], shut["version"]) == (before["rows"], before["tail"], [start]), "CLOSE_CHANGED_ROWS"
        assert closed["audit"] == before["tail"], "AUDIT_TAIL_MISMATCH"

        def refused_while_closed(at):
            def prepare_refused(image):
                out = r.run(f"prepare-{image}-chain", check=False)
                assert out.returncode and "DB_PREPARATION_FAILED" in out.stderr, "PREPARED_WHILE_CLOSED"

            # 새 앱의 암호는 아직 없다. 각 세대의 기존 준비가 자동으로 다시 돌아도 열지 못한다.
            together((r.start_refused, name, app, NO_LOGIN), (r.start_refused, name, new, BAD_PASSWORD),
                     *((prepare_refused, image) for image in {version, following}))
            seen = r.database_log(name, NO_LOGIN)
            r.probe("admin-chain", "late_writes", dict(context, host=idle))
            assert r.database_log(name, NO_LOGIN) > seen, "REFUSAL_CAUSE_MISSING"
            assert r.probe("reader-chain", "closed_reader")["code"] == "25006"
            assert r.state(name) == at and r.files(name) == files, "CHANGED_WHILE_CLOSED"

        refused_while_closed(shut)
        ready = closed
        if start != target:
            r.stopped(name, "VERSION_MISMATCH", "open", "--version", target, value=closed, key=stage + 1)
            ready = r.done(name, "migrate", value=closed)
            moved = r.state(name)
            assert moved["version"] == [target] and moved["tail"] == before["tail"], "VERSION_OR_TAIL"
            kept = {table: value for table, value in moved["rows"].items() if table in before["rows"] and table != "alembic_version"}
            assert kept == {k: v for k, v in before["rows"].items() if k != "alembic_version"}, "MIGRATION_CHANGED_ROWS"
            assert all(moved["rows"][table][0] == 0 for table in moved["rows"].keys() - before["rows"].keys()), "NEW_TABLE_NOT_EMPTY"
            # 확정된 뒤 출력을 잃고 다시 실행한 경우. 다시 이관하지 않고 같은 근거를 낸다.
            assert r.done(name, "migrate", value=closed) == ready and r.state(name) == moved, "REPEAT_CHANGED"
            refused_while_closed(moved)
        else:
            r.stopped(name, "NOTHING_TO_MIGRATE", "migrate", value=closed)
        r.stopped(name, "APP_PASSWORD_REUSED", "open", "--version", target, value=ready, key=stage)
        at = r.state(name)
        opened = r.done(name, "open", "--version", target, value=ready, key=stage + 1)
        assert opened["status"] == "OPENED_FOR_CHECK"
        after = r.state(name)
        native = native or pending_native.result()
        assert (after["rows"], after["tail"]) == (at["rows"], at["tail"]), "OPEN_CHANGED_ROWS"
        assert after["catalog"] == native[target]["catalog"], "CATALOG_DIFFERS_FROM_NATIVE_PREPARE"

        # 옛 암호의 구앱: 재기동, 이미 떠 있던 것, DB 버전이 같은 경우 모두 저장하지 못한다.
        r.start_refused(name, app, BAD_PASSWORD)
        seen = r.database_log(name, BAD_PASSWORD)
        r.probe("admin-chain", "late_writes", dict(context, host=idle))
        assert r.database_log(name, BAD_PASSWORD) > seen and r.state(name) == after and r.files(name) == files, "OLD_APP_WROTE"
        r.started(new, following)
        found = r.probe("admin-chain", "resume", dict(context, host=new))
        # 새 앱이 저장하는 동안에도 떠 있던 구앱의 제출은 들어가지 않는다.
        settled = r.state(name)
        r.probe("admin-chain", "late_writes", dict(context, host=idle))
        assert r.state(name) == settled, "OLD_APP_WROTE"
        totals = r.probe("reader-chain", "compare", dict(stage=stage, resumed=True))
        assert len(r.files(name)) == totals["exports"], "EXPORT_FILES"
        last = before["tail"][0]
        prefix = r.probe("reader-chain", "audit_prefix", dict(last=last))["digest"]
        assert prefix == before["rows"]["access_logs"][1], "AUDIT_PREFIX_CHANGED"
        r.compose("stop", "-t", "2", idle)
        print(f"{start[:4]}→{target[:4]} (#{version}→{following}):", json.dumps(dict(totals, stale=found["statuses"], audit_tail=last)), flush=True)

        if start == target:
            # 한계의 실측: 새 암호를 구앱에 잘못 넣으면 DB 버전이 같은 구앱은 뜬다. 이미지는 사람이 확인해야 한다.
            r.started("reuse-pr31-chain-3", "pr31")
            r.compose("stop", "-t", "2", "reuse-pr31-chain-3")

    context = r.probe("admin-chain", "seed", dict(context, stage=cases.LAST, host=new))
    r.probe("reader-chain", "compare", dict(stage=cases.LAST, resumed=False))
    r.probe("admin-chain", "excel_blocked", dict(context, host=new))


def check_native(r):
    """각 세대가 원래 쓰던 준비를 차례로 돌린 역할·권한·표·트리거. 이 도구의 결과와 비교한다."""
    found = {}
    for version, target in cases.STAGES:
        r.run(f"prepare-{version}-native")
        found[target] = r.state("native")
        assert found[target]["version"] == [target]
    return found


def check_fresh(r):
    """빈 새 DB. 앱 계정을 만드는 순간부터 닫혀 있고 지정한 앱만 연다."""
    name, path = "fresh", ("--from", "EMPTY", "--to", cases.STAGES[cases.LAST][1])
    closed = r.done(name, "close", *path)
    out = r.run("prepare-now-fresh", check=False)
    assert out.returncode and "RESTORE_COPY_SEALED" in out.stderr, "PREPARED_WHILE_CLOSED"
    ready = r.done(name, "migrate", value=closed)
    assert ready["audit"] == [0, None] and not any(row[0] for row in ready["rows"].values()), "FRESH_NOT_EMPTY"
    r.start_refused(name, "app-now-fresh-1", BAD_PASSWORD)
    r.stopped(name, "APP_PASSWORD_REUSED", "open", "--version", ready["to"], value=ready, key=0)
    r.done(name, "open", "--version", ready["to"], value=ready, key=1)
    r.started("app-now-fresh-1", "now")
    context = r.probe("admin-fresh", "seed", dict(stage=0, host="app-now-fresh-1"))
    r.probe("reader-fresh", "compare", dict(stage=0, resumed=False, fresh=True))
    r.probe("admin-fresh", "excel_blocked", dict(context, host="app-now-fresh-1"))
    print("새 DB→0011: 닫힌 채 생성, 지정한 앱만 기동, 접수·결과·보류·종결 대조", flush=True)
    # 연 뒤에 앱을 다시 막아야 할 때. 버전은 그대로 두고 닫은 뒤 다음 암호로만 연다.
    same = ("--from", ready["to"], "--to", ready["to"])
    r.stopped(name, "APP_CONNECTED", "close", *same, "--wait", "1")
    r.compose("stop", "-t", "5", "app-now-fresh-1")
    before = r.state(name)
    closed = r.done(name, "close", *same)
    r.start_refused(name, "app-now-fresh-1", NO_LOGIN)
    r.done(name, "open", "--version", ready["to"], value=closed, key=2)
    assert r.state(name) == before, "RECLOSE_CHANGED"
    r.start_refused(name, "app-now-fresh-1", BAD_PASSWORD)
    r.started("app-now-fresh-2", "now")
    r.probe("reader-fresh", "compare", dict(stage=0, resumed=False, fresh=True))
    print("같은 0011에서 다시 닫고 새 암호로 재기동", flush=True)


def check_stall(r):
    """0010의 #35 서버로 중단·경합·실패·복구를 하나씩 일으킨다."""
    name, start, target = "stall", "0010_corrections", "0011_lab_hold_guard"
    path, old, probe = ("--from", start, "--to", target), "app-pr35-stall-0", "admin-stall"
    r.run("prepare-pr35-stall")
    r.started(old, "pr35")
    context = r.probe(probe, "seed", dict(stage=0, host=old))

    def gate(mode=None):
        r.probe(probe, "gate", dict(mode=mode))

    def paused():
        """이관이 거래 안에서 멈춰 있을 때까지 기다린다. postgres DB에서 보므로 대상 DB의 연결로 세지 않는다."""
        for _ in range(150):
            if r.local(name, "SELECT count(*) FROM pg_stat_activity WHERE datname='rehearsal' AND wait_event='PgSleep'") == "1":
                return
            sleep(0.1)
        raise AssertionError("NOT_PAUSED")

    def lock_waiter():
        for _ in range(100):
            if r.local(name, "SELECT count(*) FROM pg_stat_activity WHERE datname='rehearsal' AND wait_event_type='Lock'") != "0":
                return
            sleep(0.1)
        raise AssertionError("NOT_WAITING")

    def while_role_changes(check):
        """다른 DB의 관리 연결이 역할을 바꾸는 중이면 이 DB의 연결 수로는 보이지 않는다. 기다림은 정해진 시간에 끝난다."""
        at = r.state(name)
        with ThreadPoolExecutor(1) as pool:
            holding = pool.submit(r.local, name, "BEGIN; ALTER ROLE nexus_app CONNECTION LIMIT 5; SELECT pg_sleep(6); ROLLBACK")
            sleep(0.5)
            check()
            holding.result()
        assert r.state(name) == at, "REFUSED_STEP_CHANGED"

    # 1. 확인할 수 없거나 조건이 맞지 않으면 닫지도 않는다. 이미 저장 중이던 업무는 끊지 않는다.
    r.probe(probe, "install_gate")
    r.probe(probe, "slow_commit")
    gate("commit")
    with ThreadPoolExecutor(1) as pool:
        writing = pool.submit(r.probe, probe, "one_write", dict(context, name="register"))
        paused()
        r.stopped(name, "APP_CONNECTED", "close", *path, "--wait", "1")
        gate()
        assert writing.result()["status"] == 303, "RUNNING_WRITE_CUT"
    r.probe(probe, "slow_commit", dict(drop=True))
    r.compose("stop", "-t", "5", old)
    at = r.state(name)
    r.stopped(name, "CONNECTIONS_UNREADABLE", "close", *path, service="reader-stall")
    out = r.run(probe, *TOOL, "close", *path, env=["PGHOST=127.0.0.1"], check=False)
    assert out.stderr.strip().endswith("CUTOVER_STOPPED (DATABASE_UNREACHABLE)"), "UNREACHABLE"
    r.stopped(name, "SYNTHETIC_CUTOVER_REQUIRED", "close", *path, service="prepare-now-stall")
    r.stopped(name, "VERSION_MISMATCH", "close", "--from", "0009_form_events", "--to", start)
    r.stopped(name, "UNSUPPORTED_TRANSITION", "close", "--from", target, "--to", start)
    r.probe(probe, "prepared")
    r.stopped(name, "PREPARED_TRANSACTION_PRESENT", "close", *path, "--wait", "0")
    r.probe(probe, "prepared", dict(finish=True))
    for code, broken, repaired in (
            ("FORM_EVENTS_TRIGGER_DISABLED", "ALTER TABLE form_events DISABLE TRIGGER form_events_no_update",
             "ALTER TABLE form_events ENABLE TRIGGER form_events_no_update"),
            ("APP_PRIVILEGES_CHANGED", "REVOKE INSERT ON lab_holds FROM nexus_app", "GRANT INSERT ON lab_holds TO nexus_app"),
            ("MULTIPLE_MIGRATION_VERSIONS", "INSERT INTO alembic_version VALUES ('0009_form_events')",
             "DELETE FROM alembic_version WHERE version_num='0009_form_events'"),
            ("UNEXPECTED_ROLES", "CREATE ROLE synthetic_login LOGIN", "DROP ROLE synthetic_login")):
        r.probe(probe, "damage", dict(sql=broken))
        r.stopped(name, code, "close", *path)
        r.probe(probe, "damage", dict(sql=repaired))
    while_role_changes(lambda: r.stopped(name, "LOCK_WAIT_EXCEEDED", "close", *path, unchanged=False))
    assert r.state(name) == at, "REFUSED_STEP_CHANGED"

    r.stopped(name, "APP_NOT_CLOSED", "close", *path, "--reissue")

    # 2. 두 사람이 동시에 닫는다. 하나만 닫히고, 앱이 막 끝나는 중이면 정한 시간까지만 기다린다.
    r.started(old, "pr35")
    r.probe(probe, "one_write", dict(context, name="check"))
    with ThreadPoolExecutor(3) as pool:
        both = [pool.submit(r.tool, name, "close", *path, "--wait", "20") for _ in range(2)]
        sleep(1)
        pool.submit(r.compose, "stop", "-t", "5", old).result()
        both = [job.result() for job in both]
    won = [out for out in both if not out.returncode]
    lost = [out.stderr.strip().splitlines()[-1] for out in both if out.returncode]
    assert len(won) == 1 and lost[0] in ("CUTOVER_STOPPED (PREPARATION_IN_PROGRESS)", "CUTOVER_STOPPED (ALREADY_CLOSED)"), "BOTH_CLOSED"
    closed = json.loads(won[0].stdout)
    r.stopped(name, "ALREADY_CLOSED", "close", *path)
    # 닫기의 출력을 잃은 경우. DB는 바꾸지 않고, 다시 낸 근거임을 표시한다.
    at = r.state(name)
    assert r.done(name, "close", *path, "--reissue") == dict(closed, reissued=True) and r.state(name) == at, "REISSUE_CHANGED"
    print("닫기: 저장 중·접속 확인 불가·준비된 트랜잭션·보호 손상·잠금 대기 거부, 동시 실행은 하나만 성공", flush=True)

    # 3. 이관 도중. 앱 계정은 로그인하지 못하고, 관리 계정의 연결이 들어오면 이관 전체를 취소한다.
    r.started("idle-main-stall", "main")
    gate("wait")
    with ThreadPoolExecutor(2) as pool:
        moving = pool.submit(r.tool, name, "migrate", value=closed)
        paused()
        r.start_refused(name, old, NO_LOGIN)
        second = r.tool(name, "migrate", value=closed)
        assert second.stderr.strip().endswith("CUTOVER_STOPPED (PREPARATION_IN_PROGRESS)"), "SECOND_MIGRATION"
        waiting = pool.submit(r.probe, probe, "main_write", dict(context, host="idle-main-stall", chart="T-4BM0"))
        lock_waiter()
        gate()
        out, late = moving.result(), waiting.result()
    assert out.stderr.strip().endswith("CUTOVER_STOPPED (OTHER_CLIENT_CONNECTED)"), "RECONNECT_MISSED"
    assert late["status"] in (0, 500), "MAIN_WROTE"
    r.compose("stop", "-t", "2", "idle-main-stall")
    # 이관 중에 시작한 구버전의 준비는 같은 잠금을 기다린다. 이관은 취소되고 그 준비도 닫힌 DB를 바꾸지 못한다.
    gate("wait")
    with ThreadPoolExecutor(2) as pool:
        moving = pool.submit(r.tool, name, "migrate", value=closed)
        paused()
        preparing = pool.submit(r.run, "prepare-pr35-stall", check=False)
        lock_waiter()
        gate()
        assert moving.result().stderr.strip().endswith("CUTOVER_STOPPED (OTHER_CLIENT_CONNECTED)"), "PREPARE_MISSED"
        assert "DB_PREPARATION_FAILED" in preparing.result().stderr, "PREPARED_WHILE_CLOSED"

    def still_closed():
        found = r.state(name)
        assert found["version"] == [start] and found["tail"] == closed["audit"], "ROLLBACK_INCOMPLETE"
        return found

    at = still_closed()
    # 4. 이관 안의 오류, 도구 강제 종료. 둘 다 이전 버전의 닫힌 상태로 남고 같은 근거로 다시 할 수 있다.
    gate("raise")
    r.stopped(name, "STEP_FAILED", "migrate", value=closed)
    gate("wait")
    killed = f"{r.project}-killed"
    with ThreadPoolExecutor(1) as pool:
        moving = pool.submit(r.compose, "run", "--rm", "--no-deps", "-T", "--name", killed, probe, *TOOL, "migrate",
                             stdin=json.dumps(closed), check=False)
        paused()
        subprocess.run(["docker", "kill", killed], check=True, stdout=subprocess.DEVNULL)
        assert moving.result().returncode, "KILLED_TOOL_SUCCEEDED"
    # 도구가 죽어도 DB 연결은 잠시 남는다. 남은 동안은 다시 시작하지 않는다.
    out = r.tool(name, "migrate", "--wait", "1", value=closed)
    assert out.stderr.strip().endswith("CUTOVER_STOPPED (PREPARATION_IN_PROGRESS)"), "RETRIED_TOO_EARLY"
    gate()
    assert still_closed()["rows"] == at["rows"], "KILLED_TOOL_CHANGED"
    r.probe(probe, "damage", dict(sql="UPDATE patients SET name='합성변경' WHERE chart_no='T-4B0B'"))
    r.stopped(name, "CHANGED_WHILE_CLOSED", "migrate", value=closed)
    r.stopped(name, "CHANGED_WHILE_CLOSED", "open", "--version", start, value=closed, key=1)
    r.probe(probe, "damage", dict(sql="UPDATE patients SET name='합성대조' WHERE chart_no='T-4B0B'"))
    for value in (dict(closed, cluster=closed["cluster"].replace("stall", "chain")), dict(closed, version=target), {"status": "CLOSED"}):
        out = r.tool(name, "migrate", value=value)
        assert out.returncode and ("RECEIPT_MISMATCH" in out.stderr or "INVALID_RECEIPT" in out.stderr), "BAD_RECEIPT_PASSED"
    print("이관 중단: 재접속·동시 이관·오류·강제 종료·중지 중 변경 거부, 버전 0010과 감사 끝 유지", flush=True)

    # 5. 이전 버전으로 복구한다. 자동으로 열리지 않으며 이전 앱도 새 암호를 받아야 한다.
    r.start_refused(name, old, NO_LOGIN)
    while_role_changes(lambda: r.stopped(name, "LOCK_WAIT_EXCEEDED", "open", "--version", start, value=closed, key=1, unchanged=False))
    r.done(name, "open", "--version", start, value=closed, key=1)
    # 연 뒤에 같은 명령을 다시 내면 암호를 또 바꾸지 않고 열려 있다고 알린다.
    r.stopped(name, "APP_NOT_CLOSED", "open", "--version", start, value=closed, key=3)
    r.stopped(name, "APP_NOT_CLOSED", "migrate", value=closed)
    r.start_refused(name, old, BAD_PASSWORD)
    r.started("app-pr35-stall-1", "pr35")
    assert r.probe(probe, "one_write", dict(context, host="app-pr35-stall-1", name="handoff"))["status"] == 409  # 접수가 늘어 대상이 달라진 옛 폼
    assert r.probe(probe, "one_write", dict(context, host="app-pr35-stall-1", name="lab_intake"))["status"] == 303, "RECOVERED_APP"
    # 새 버전 앱에 이전 버전용 암호를 넣어도 기동 검사가 거부한다.
    out = r.run("app-now-stall-1", check=False)
    assert out.returncode, "NEW_APP_ON_OLD_SCHEMA"
    r.compose("stop", "-t", "5", "app-pr35-stall-1")

    # 6. 처음부터 다시: 새 근거로 닫고 이관한 뒤 지정한 앱을 연다.
    again = r.probe(probe, "sneaked", {"from": start, "to": target, "password": r.passwords[name]["app"][1]})
    assert again["audit"][0] > closed["audit"][0]
    r.stopped(name, "CHANGED_WHILE_CLOSED", "migrate", value=closed)
    ready = r.done(name, "migrate", value=again)
    r.probe(probe, "remove_gate")
    r.done(name, "open", "--version", target, value=ready, key=2)
    r.start_refused(name, "app-pr35-stall-1", BAD_PASSWORD)
    r.started("app-now-stall-2", "now")
    r.probe(probe, "excel_blocked", dict(context, host="app-now-stall-2"))
    print("복구: 0010을 새 암호로 열어 #35 업무 재개, 다시 닫고 0011 이관 뒤 현재 앱 기동", flush=True)

    # 7. 한계의 실측: 관리 계정으로 떠 있던 main은 앱 계정의 암호와 무관하다. 연 뒤에는 저장한다.
    r.up("idle-main-stall")
    late = r.probe(probe, "main_write", dict(context, host="idle-main-stall", chart="T-4BM1"))
    # 평문 암호와 검증값은 DB 로그에 없다.
    assert not any(r.database_log(name, word) for word in ("SCRAM-SHA-256$", *r.passwords[name]["app"])), "PASSWORD_LOGGED"
    print("한계:", json.dumps(dict(main_with_admin_account_after_open=late["status"])), flush=True)
    assert late["status"] == 303, "LIMIT_CHANGED"


def main():
    started = monotonic()
    endpoint = os.environ.get("DOCKER_HOST") or subprocess.check_output(
        ["docker", "context", "inspect", "--format", "{{.Endpoints.docker.Host}}"], text=True).strip()
    if not endpoint.startswith(("unix://", "npipe://")) or (
            os.environ.get("DOCKER_HOST") and os.environ.get("DOCKER_CONTEXT")):
        raise SystemExit("LOCAL_DOCKER_REQUIRED")
    ledger = sha256((ROOT / "scripts/cutover_cases.py").read_bytes()).hexdigest()
    print("사전 원장:", ledger[:16], flush=True)
    outside = existing()
    project = "nx-cutover-" + uuid4().hex[:12]
    base = Path(tempfile.gettempdir()).resolve()
    if base.is_relative_to(ROOT):
        raise SystemExit("EXTERNAL_TEMP_DIRECTORY_REQUIRED")
    nets = subnets()
    work = Path(tempfile.mkdtemp(prefix=project, dir=base))
    exports, config = work / "exports", work / "stack.json"
    for name in CLUSTERS:
        (exports / name).mkdir(parents=True)
    passwords = {name: dict(admin=secrets.token_hex(24), reader=secrets.token_hex(24),
                            app=[secrets.token_hex(24) for _ in range(KEYS)]) for name in CLUSTERS}
    config.touch(mode=0o600)
    config.write_text(stack(project, passwords, exports, nets), encoding="utf-8")
    print("준비:", round(monotonic() - started), "s", flush=True)
    try:
        r = Cutover(project, config, passwords, build(project), exports)
        wanted = sys.argv[1:] or ["chain", "stall", "fresh", "guard"]
        active = [*wanted, *(["native"] if "chain" in wanted else [])]
        r.up(*(kind + name for name in active for kind in ("db-", "admin-", "reader-")))
        # 서로 다른 클러스터만 쓰므로 함께 돌린다.
        with ThreadPoolExecutor(5) as pool:
            native = pool.submit(check_native, r) if "chain" in wanted else None
            checks = dict(chain=(check_chain, r, native), stall=(check_stall, r), fresh=(check_fresh, r), guard=(check_guard, r))
            tracks = ([native] if native else []) + [pool.submit(*checks[name]) for name in wanted]
            failed = [str(error)[:300] for track in tracks if (error := track.exception())]
        if failed:  # 한 흐름의 실패가 다른 흐름의 실패를 가리지 않게 모두 보인다.
            raise RuntimeError("CUTOVER_REHEARSAL_FAILED\n" + "\n".join(failed)) from next(
                error for track in tracks if (error := track.exception()))
        assert sha256((ROOT / "scripts/cutover_cases.py").read_bytes()).hexdigest() == ledger, "LEDGER_CHANGED"
    finally:
        cmd = ["docker", "compose", "--env-file", os.devnull, "-p", project, "-f", str(config)]
        subprocess.run([*cmd, "down", "--timeout", "-1"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        subprocess.run(["docker", "image", "rm", *(f"{project}-{v}" for v in VERSIONS)],
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        # 삭제 직전 실제 절대 경로가 이번 리허설 디렉터리인지 다시 확인한다.
        if work.resolve().parent != base or work.is_symlink():
            raise RuntimeError("TEMP_PATH_CHANGED")
        shutil.rmtree(work)
    left = {kind: {item for item in found if item not in outside[kind]} for kind, found in existing().items()}
    ours = subprocess.check_output(["docker", "ps", "-aq", "--filter", f"label=com.docker.compose.project={project}"], text=True)
    print(json.dumps(dict(decision="HOLD_EXCEL", tracks=wanted, leftover=len(ours.split()),
                          new_volumes=len([v for v in left["volumes"] if project in v]), seconds=round(monotonic() - started))))


if __name__ == "__main__":
    main()
