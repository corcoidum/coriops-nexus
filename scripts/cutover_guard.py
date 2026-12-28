"""4B 합성 전용. 같은 0010에서 #31을 멈추고 #35 하나만 열어 확인한다."""

from copy import copy
import json
import re
import subprocess

from scripts import cutover_cases as cases


OLD, MAIN, NEW = "app-pr31-guard-0", "idle-main-guard", "app-pr35-guard-1"
VERSION = "0010_corrections"


class GuardStop(RuntimeError):
    """기동이나 다음 단계로 넘어가지 못한 고정 원인."""


def inspect(kind, reference, fields):
    # 컨테이너 환경에는 암호가 있다. 전체 inspect 결과를 읽거나 출력하지 않는다.
    out = subprocess.run(["docker", kind, "inspect", "-f", fields, reference], text=True, capture_output=True)
    if out.returncode or not out.stdout.strip():
        raise GuardStop(kind.upper() + "_UNKNOWN")
    return out.stdout.strip()


def require_image(reference, expected, commit):
    if not re.fullmatch(r"sha256:[a-f0-9]{64}", expected):
        raise GuardStop("IMAGE_UNKNOWN")
    found = inspect("image", reference, '{{.Id}} {{index .Config.Labels "org.opencontainers.image.revision"}}')
    if found.split() != [expected, commit]:
        raise GuardStop("IMAGE_MISMATCH")


def identity(r, service):
    found = r.compose("ps", "-a", "-q", "--no-trunc", service).stdout.strip()
    if not re.fullmatch("[a-f0-9]{64}", found):
        raise GuardStop("CONTAINER_UNKNOWN")
    return found


def inventory(r, old, running=None, *, upgrading=False):
    """기동 때 기록한 ID가 그대로 남아 종료됐고, 시험망에 예상 밖의 실행 인스턴스가 없는지 본다."""
    if set(old) != ({OLD, MAIN, NEW} if upgrading else {OLD, MAIN}):
        raise GuardStop("INVENTORY_INCOMPLETE")
    for service, container in old.items():
        if identity(r, service) != container:
            raise GuardStop("CONTAINER_UNKNOWN")
        state = json.loads(inspect("container", container, "{{json .State}}"))
        if (state["Status"] != "exited" or state["Running"] or state["Pid"] != 0 or state["OOMKilled"]
                or state["Error"] or state["ExitCode"] != 0):
            raise GuardStop("OLD_APP_NOT_STOPPED")
    expected = {identity(r, service) for service in ("db-guard", "admin-guard", "reader-guard")}
    if running:
        expected.add(running)
    live = json.loads(inspect("network", r.project + "_guard", "{{json .Containers}}"))
    if set(live) != expected:
        raise GuardStop("UNEXPECTED_CONTAINER")
    if running:
        actual = inspect("container", running, "{{.Image}} {{.State.Status}} {{.State.Health.Status}}")
        if actual.split() != [r.images["pr35"], "running", "healthy"] or identity(r, NEW) != running:
            raise GuardStop("WRONG_RUNNING_IMAGE")
        return live[running]["IPv4Address"].split("/")[0]


def clients(r):
    # postgres DB의 별도 연결로 본다. 관리 역할로 붙은 구앱도 빠뜨리지 않는다.
    return r.local("guard", """SELECT usename || '@' || coalesce(host(client_addr), 'local')
        FROM pg_stat_activity WHERE datname='rehearsal' AND backend_type='client backend'""").splitlines()


def advance(r, old, step, receipt=None, *, target=VERSION):
    inventory(r, old, upgrading=target != VERSION)
    if clients(r):
        raise GuardStop("CLIENT_CONNECTED")
    if step == "close":
        return r.done("guard", "close", "--from", VERSION, "--to", target, "--wait", "0")
    if step == "migrate" and receipt["to"] == target != VERSION:
        return r.done("guard", "migrate", "--wait", "0", value=receipt)
    if step != "open" or receipt["version"] != VERSION or receipt["to"] != VERSION:
        raise GuardStop("WRONG_STEP")
    # 선택된 실제 Compose 이미지와 사전 원장을 대조한다. 태그를 다시 따라가지 않는다.
    candidate = r.compose("config", "--images", NEW).stdout.strip()
    require_image(candidate, r.images["pr35"], cases.NEW_COMMIT)
    r.env["GUARD_IMAGE"] = r.images["pr35"]
    opened = r.done("guard", "open", "--version", VERSION, "--wait", "0", value=receipt, key=1)
    if opened["status"] != "OPENED_FOR_CHECK":
        raise GuardStop("OPEN_UNKNOWN")
    inventory(r, old)
    if clients(r):
        raise GuardStop("CLIENT_CONNECTED")
    r.env["GUARD_PASSWORD"] = r.passwords["guard"]["app"][1]
    r.up(NEW)
    running = identity(r, NEW)
    inventory(r, old, running)
    return running


def check_guard(base):
    r = copy(base)
    r.env = dict(base.env, GUARD_IMAGE=base.images["pr35"])
    r.env.pop("GUARD_PASSWORD", None)
    require_image(r.project + "-pr31", r.images["pr31"], cases.OLD_COMMIT)
    require_image(r.project + "-pr35", r.images["pr35"], cases.NEW_COMMIT)
    r.run("prepare-pr31-guard")
    old = {}
    for service, version in ((OLD, "pr31"), (MAIN, "main")):
        r.started(service, version)
        old[service] = identity(r, service)

    def compare(saved=False):
        return r.probe("reader-guard", "guard_compare", dict(saved=saved))

    def refused(code, records, receipt=None):
        before = r.state("guard")
        try:
            advance(r, records, "open" if receipt else "close", receipt)
        except GuardStop as error:
            assert str(error) == code, "UNEXPECTED_GUARD_STOP"
        else:
            raise AssertionError("GUARD_BYPASSED")
        assert "GUARD_PASSWORD" not in r.env and not r.compose("ps", "-aq", NEW).stdout.strip()
        assert r.state("guard") == before and not r.files("guard"), "GUARD_ADVANCED"
        compare()
        print("4B guard", code, "saved=0 audited=0", flush=True)

    assert not clients(r)
    refused("OLD_APP_NOT_STOPPED", old)
    r.compose("stop", "-t", "-1", OLD)
    assert not clients(r)
    refused("OLD_APP_NOT_STOPPED", old)  # 관리 계정 main만 남아도 중지
    r.compose("stop", "-t", "-1", MAIN)
    refused("INVENTORY_INCOMPLETE", {OLD: old[OLD]})
    refused("CONTAINER_UNKNOWN", old | {MAIN: "0" * 64})

    # 앱 프로세스가 모두 끝났어도 별도 앱 계정 연결이 남으면 중지한다. 표준입력을 닫으면 스스로 반환한다.
    hold = """import os, sys, psycopg
with psycopg.connect(user='nexus_app', password=os.environ['CORIOPS_APP_PASSWORD']):
    print('READY', flush=True)
    sys.stdin.read()"""
    with subprocess.Popen([*r.cmd, "exec", "-T", "admin-guard", "python", "-c", hold], env=r.env,
                          stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True) as client:
        try:
            assert client.stdout.readline().strip() == "READY"
            attached = clients(r)
            assert len(attached) == 1 and attached[0].startswith("nexus_app@")
            refused("CLIENT_CONNECTED", old)
        finally:
            client.stdin.close()
        assert client.wait() == 0

    closed = advance(r, old, "close")
    assert closed["status"] == "CLOSED" and closed["audit"] == [0, None]
    r.env["GUARD_IMAGE"] = r.images["pr31"]
    refused("IMAGE_MISMATCH", old, closed)
    r.env["GUARD_IMAGE"] = r.project + "-missing"
    refused("IMAGE_UNKNOWN", old, closed)
    r.env["GUARD_IMAGE"] = r.images["pr35"]
    running = advance(r, old, "open", closed)
    context = r.probe("admin-guard", "guard_login", dict(host=NEW))

    def connected():
        address = inventory(r, old, running)
        assert address and set(clients(r)) == {"nexus_app@" + address}, "WRONG_APP_CONNECTION"

    connected()
    compare()
    r.probe("admin-guard", "guard_save", dict(context, host=NEW))
    connected()
    totals = compare(saved=True)
    assert not r.files("guard")
    print("4B guard #31→#35", "old=0 before_clients=0 running=1", r.images["pr31"], r.images["pr35"],
          json.dumps(totals), flush=True)

    # 같은 버전 교체에는 DDL이 없다. 실제 0011 이관 직전에도 종료 근거를 새로 읽는지 확인한다.
    target = "0011_lab_hold_guard"
    old[NEW] = running
    r.compose("stop", "-t", "-1", NEW)
    closed = advance(r, old, "close", target=target)
    r.compose("start", MAIN)
    before = r.state("guard")
    assert not clients(r)
    try:
        advance(r, old, "migrate", closed, target=target)
    except GuardStop as error:
        assert str(error) == "OLD_APP_NOT_STOPPED"
    else:
        raise AssertionError("MIGRATED_WITH_MAIN")
    assert r.state("guard") == before and not r.files("guard")
    r.compose("stop", "-t", "-1", MAIN)
    moved = advance(r, old, "migrate", closed, target=target)
    assert moved["version"] == target and moved["audit"] == closed["audit"] and moved["rows"] == closed["rows"]
    assert compare(saved=True) == totals
    print("4B guard 0010→0011: main 재기동 시 이관 거부, 정상 종료 뒤 이관·원장 대조, 닫힘 유지", flush=True)
