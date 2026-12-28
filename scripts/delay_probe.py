"""4C 사전 원장. 응답과 별개로 nexus_backup이 회차, 버전, 감사와 잠금 반환을 대조한다."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import json
import os
import re
import select
import subprocess
import sys
from time import monotonic, monotonic_ns, sleep
import traceback

import httpx

from app.kernel.access_log import AccessLogger, LOCK_KEY
from app.kernel.auth import AuthService
from scripts.hold_probe import Database, GATE, receipt, ref, hold, check
from scripts.privacy_probe import sign_in
import test_auth_access_log as auth


# 모두 별도 원의뢰로 시작한다. 확정·보류 대조군 외에는 v3, 미종결, 감사 0건이어야 한다.
CASES = {"normal": "01", "control": "02", "pool": "03", "worker": "04", "commit": "05", "hold": "06",
         "business": "07", "audit": "08", "hold_audit": "09", "unknown": "10", "expired": "11",
         "service": "12", "session": "13", "table_short": "14", "table_long": "15"}


@contextmanager
def server(port, *, imports=False):
    env = {k: os.environ[k] for k in ("PATH", "PYTHONPATH", "SYNTHETIC_PROBE", "PGHOST", "PGDATABASE")}
    env.update(PGUSER="nexus_app", PGPASSWORD=os.environ["CORIOPS_APP_PASSWORD"],
               CORIOPS_DATABASE_URL="postgresql+psycopg://", CORIOPS_EXPORT_DIR="/tmp", PYTHONDONTWRITEBYTECODE="1")
    with subprocess.Popen([sys.executable, "-m", "scripts.delay_server", str(port), *(["imports"] if imports else [])], env=env, text=True,
                          stdin=subprocess.PIPE, stdout=subprocess.PIPE) as process:
        def line():
            assert select.select([process.stdout], [], [], 10)[0]
            return process.stdout.readline().strip()

        def command(name="status"):
            print(name, file=process.stdin, flush=True)
            return json.loads(line())

        try:
            assert line() == "READY"
            with httpx.Client(base_url=f"http://127.0.0.1:{port}", trust_env=False, timeout=12) as client:
                yield client, command
        finally:
            process.stdin.close()
            assert process.wait(timeout=15) == 0


def verify(db, name, key, version=3, closed=0, reviewed=0, held=0):
    tail = CASES[name]
    assert db.read("""SELECT c.id::text,c.version,c.checked_at IS NOT NULL,COALESCE(c.checked_by,'') <> '',
        (SELECT count(*) FROM lab_holds WHERE case_id=c.id),
        (SELECT count(*) FROM access_logs WHERE subject_ref=p.chart_no AND target_type='lab_check'
          AND outcome='OK' AND action='UPDATE'),
        (SELECT count(*) FROM access_logs WHERE subject_ref=p.chart_no AND target_type='lab_review_start'),
        (SELECT count(*) FROM access_logs WHERE subject_ref=p.chart_no AND target_type='lab_hold')
        FROM lab_cases c JOIN patients p ON c.patient_id=p.id JOIN lab_orders o ON o.id=c.id
        WHERE p.chart_no=%s AND c.report_ref=%s AND o.chart_no=p.chart_no AND o.report_ref=c.report_ref""",
        "T-4C" + tail, ref(tail)) == [(key, version, bool(closed), bool(closed), held, closed, reviewed, held)]


def returned(db, command):
    state = command()
    assert not any(state[k] for k in ("queued", "borrowed", "used", "reserved", "held"))
    assert db.read("""SELECT count(*) FROM pg_locks l JOIN pg_stat_activity a USING(pid)
        WHERE a.usename='nexus_app' AND (l.locktype='advisory' OR l.mode='RowExclusiveLock'
            OR l.relation='auth_sessions'::regclass OR NOT l.granted)""") == [(0,)]


def guidance(result, expected, code=500):
    assert result.status_code == code and "location" not in result.headers
    assert result.headers["cache-control"] == "no-store"
    assert all(t in result.text for t in ("자동 재전송", "재조회", "인계"))
    assert "<form" not in result.text
    labels = ["시작되지 않았습니다", "이번 제출은 저장되지 않았습니다", "미저장으로 단정할 수 없습니다"]
    assert [i for i, label in enumerate(labels) if label in result.text] == [expected]


def fresh(client, key, version):
    page = client.get(f"/lab?selected_id={key}")
    assert page.status_code == 200
    form = page.text.split(f'<form action="/lab/cases/{key}/check"', 1)[1].split("</form>")[0]
    assert f'name="version" value="{version}"' in form
    return dict(csrf_token=re.search(r'name="csrf_token" value="([^"]+)"', form)[1], version=version)


def recover(db, a, b, name, key, *, review=False):
    path = f"/lab/cases/{key}/"
    verify(db, name, key)
    if review:
        # 시작 롤백 후에는 재검토·전체 보고부터 다시 한다. 과거 버전의 종결을 재생하지 않는다.
        assert path + "mark-critical" in a.get(f"/lab?selected_id={key}").text
        token = auth.csrf(a)
        assert a.post(path + "mark-critical", data=dict(
            csrf_token=token, version=3, critical_items=["AST"])).status_code == 303
        verify(db, name, key, 5, reviewed=1)
        assert a.post(path + "report-critical", data=dict(
            csrf_token=token, version=5, reported_items=["AST"])).status_code == 303
    version = 6 if review else 3
    form = fresh(b, key, version)
    verify(db, name, key, version, reviewed=int(review))
    assert b.post(path + "check", data=form).status_code == 303
    assert path + "check" not in b.get(f"/lab?selected_id={key}").text
    verify(db, name, key, version + 1, closed=1, reviewed=int(review))


def race(db, a, b, command, name, key):
    mode = name if name in ("pool", "worker") else "control"
    path = f"/lab/cases/{key}/"
    mark = dict(csrf_token=auth.csrf(a), version=3, critical_items=["AST"])
    close = fresh(b, key, 3)
    before = db.business()
    times = {}
    with (auth.delayed_review_rollback(db.owner, rollback=name != "commit"),
          ThreadPoolExecutor(2) as workers):
        try:
            with db.owner.begin() as gate:
                first = auth.wait_for_review_commit(gate, workers, a, path, mark)
                times["review_wait"] = monotonic_ns()
                load = command(mode)
                assert (load["held"] > 0, load["reserved"] > 0) == (mode == "pool", mode == "worker")
                result = workers.submit(b.post, path + "check", data=close).result(timeout=3)
                times["rejected"] = monotonic_ns()
                if mode == "control":
                    assert result.status_code == 409
                else:
                    guidance(result, 0, 503)
                times.update(command()["times"])
                assert ("pool_full" in times) == (mode == "pool")
                assert times["review_wait"] < times["arrival"] < times["rejected"]
                assert not first.done()
                verify(db, name, key)
            assert first.result(timeout=5).status_code == (303 if name == "commit" else 500)
            times["committed" if name == "commit" else "rolled_back"] = monotonic_ns()
            if name == "commit":
                verify(db, name, key, 5, reviewed=1)
            else:
                assert db.business() == before
        finally:
            times["release"] = monotonic_ns()
            command("release")
        if name == "commit":
            assert b.post(path + "check", data=close).status_code == 409
            verify(db, name, key, 5, reviewed=1)
        else:
            assert db.business() == before
        returned(db, command)
        times["verified"] = monotonic_ns()
        print(name, result.status_code, "late 0 us",
              {k: (v - times["review_wait"]) // 1000 for k, v in sorted(times.items(), key=lambda p: p[1])})
    if mode != "control":
        recover(db, a, b, name, key, review=True)


def locked(db, a, b, command, name, key):
    form = fresh(b, key, 3)
    operation = "check"
    if name == "hold_audit":
        operation = "hold"
        form.update(reason="CORRECTION", confirmed="1")
    before = db.business()
    with ThreadPoolExecutor(2) as workers, db.owner.begin() as gate:
        if name == "business":
            gate.exec_driver_sql("LOCK TABLE patients IN SHARE MODE")
            wait = "relation='patients'::regclass AND mode='RowExclusiveLock'"
        else:
            gate.exec_driver_sql("SELECT pg_advisory_xact_lock(%s)", (LOCK_KEY,))
            wait = f"locktype='advisory' AND objid={LOCK_KEY}"
        start = monotonic()
        second = workers.submit(b.post, f"/lab/cases/{key}/{operation}", data=form)
        while not db.read(f"""SELECT 1 FROM pg_locks JOIN pg_stat_activity USING(pid)
                WHERE usename='nexus_app' AND NOT granted AND {wait}"""):
            assert monotonic() - start < 3 and not second.done()
            sleep(.005)
        assert a.get("/account/password").status_code == 200
        result = second.result(timeout=3)
        guidance(result, 1)
        if operation == "hold":
            assert "중지·보류가 걸리지 않았습니다" in result.text
        print(name, result.status_code, "rollback_ms", round((monotonic() - start) * 1000))
        assert db.business() == before
    returned(db, command)
    assert db.business() == before
    if operation == "hold":
        assert "회차 보류" in b.get(f"/lab?selected_id={key}").text
        assert hold(b, key).status_code == 303
        assert check(b, key, 4).status_code == 409
        verify(db, name, key, 4, held=1)
    else:
        recover(db, a, b, name, key)


def outcome(db, a, b, command, name, key):
    form = fresh(b, key, 3)
    before = db.business()
    command(name)
    try:
        result = b.post(f"/lab/cases/{key}/check", data=form)
    finally:
        command("release")
    returned(db, command)
    if name == "unknown":
        guidance(result, 2)
        verify(db, name, key, 4, closed=1)
        link = re.search(r'href="(/recovery/[a-f0-9]+)"', result.text)[1]
        assert a.get(link).status_code == 410
        redirect = b.get(link)
        assert redirect.status_code == 303 and redirect.headers["location"] == f"/lab?selected_id={key}"
        latest = b.get(redirect.headers["location"])
        assert latest.status_code == 200 and latest.url.params["selected_id"] == key
        assert "확인된 기록입니다" in latest.text
        verify(db, name, key, 4, closed=1)
    else:
        guidance(result, 1)
        assert db.business() == before
        recover(db, a, b, name, key)
    print(name, result.status_code, "closed 1")


def preflight(db, a, b, command, name, key):
    form = fresh(b, key, 3)
    before = db.business()
    with db.owner.begin() as gate:
        if name == "session":
            gate.exec_driver_sql("""SELECT s.id FROM auth_sessions s JOIN staff t ON s.staff_id=t.id
                WHERE t.username='closer' FOR UPDATE OF s""").one()
            result = b.post(f"/lab/cases/{key}/check", data=form)
        else:
            command("service")
            try:
                result = b.post(f"/lab/cases/{key}/hold", data=dict(form, reason="CORRECTION", confirmed="1"))
                assert "중지·보류가 걸리지 않았습니다" in result.text
            finally:
                command("release")
        guidance(result, 0, 503)
    assert db.business() == before
    returned(db, command)
    if name == "service":
        assert "회차 보류" in b.get(f"/lab?selected_id={key}").text
        assert hold(b, key).status_code == 303
        verify(db, name, key, 4, held=1)
    else:
        recover(db, a, b, name, key)
    print(name, result.status_code, "not_started")


def activity(db, username):
    [(last,)] = db.read("""SELECT s.last_activity_at FROM auth_sessions s JOIN staff t ON s.staff_id=t.id
        WHERE t.username=%s AND s.revoked_at IS NULL""", username)
    return last


def session_table(db, a, b, command, name, key):
    """활동 UPDATE를 막는 SHARE 잠금. 검사 순서는 시계 대신 PG 차단 관계와 HTTP 완료로 정한다."""
    path = f"/lab/cases/{key}/"
    mark = dict(csrf_token=auth.csrf(a), version=3, critical_items=["AST"])
    close = fresh(b, key, 3)
    before, last = db.business(), activity(db, "closer")
    times = {}
    with auth.delayed_review_rollback(db.owner), ThreadPoolExecutor(2) as workers:
        with db.owner.begin() as blocker:
            with db.owner.begin() as gate:
                first = auth.wait_for_review_commit(gate, workers, a, path, mark)
                times["review_wait"] = monotonic_ns()
                blocker.exec_driver_sql("LOCK TABLE auth_sessions IN SHARE MODE")
                command("control")
                result = b.post(path + "check", data=close)
                times["rejected"] = monotonic_ns()
                guidance(result, 0, 503)
                times.update(command()["times"])
                assert times["review_wait"] < times["arrival"] < times["session_nowait"] < times["rejected"]
                assert not first.done() and db.read("""SELECT 1 FROM pg_locks WHERE locktype='advisory'
                    AND objid=%s AND NOT granted""", GATE) == [(1,)]
                verify(db, name, key)
            assert first.result(timeout=3).status_code == 500 and db.business() == before
            times["rolled_back"] = monotonic_ns()
            # 일반 조회는 같은 SHARE 아래에서 이전처럼 활동 갱신을 기다려야 한다.
            ordinary = workers.submit(a.get, "/account/password")
            pid = blocker.exec_driver_sql("SELECT pg_backend_pid()").scalar_one()
            until = monotonic() + 3
            while not db.read("""SELECT 1 FROM pg_locks JOIN pg_stat_activity USING(pid)
                    WHERE usename='nexus_app' AND relation='auth_sessions'::regclass AND NOT granted
                    AND mode='RowExclusiveLock' AND %s=ANY(pg_blocking_pids(pid))""", pid):
                assert not ordinary.done() and monotonic() < until
                sleep(.005)
            # 긴 대조군만 기존 1초 후보 제한보다 길게 유지한다. 거절은 이미 양쪽 모두 확인했다.
            if name == "table_long":
                sleep(1.1)
            assert not ordinary.done()
            times["release"] = monotonic_ns()
        assert ordinary.result(timeout=3).status_code == 200
    returned(db, command)
    assert db.business() == before and activity(db, "closer") == last
    verify(db, name, key)
    times["verified"] = monotonic_ns()
    print(name, result.status_code, "late 0 us",
          {k: (v - times["review_wait"]) // 1000 for k, v in sorted(times.items(), key=lambda p: p[1])})
    recover(db, a, b, name, key, review=True)


def compatible(db, a, b, key):
    form = fresh(b, key, 3)
    last = activity(db, "closer")
    # 다른 갱신자가 이미 보유한 모드와 호환돼야 한다. 더 강한 표 잠금으로 직렬화하지 않는다.
    with db.app.begin() as writer, ThreadPoolExecutor(2) as workers:
        writer.exec_driver_sql("LOCK TABLE auth_sessions IN ROW EXCLUSIVE MODE")
        close = workers.submit(b.post, f"/lab/cases/{key}/check", data=form)
        assert a.get("/account/password").status_code == 200
        assert close.result(timeout=3).status_code == 303
        assert activity(db, "closer") > last
    verify(db, "normal", key, 4, closed=1)


def unrelated(db, b, command):
    # 살려 둔 별도 세션의 로그인과 조회는 기존 대기 방식을 유지한다.
    with httpx.Client(base_url=b.base_url, trust_env=False, timeout=10) as c, ThreadPoolExecutor(2) as workers:
        for mode in ("pool", "worker"):
            command(mode)
            try:
                login = workers.submit(auth.login, c, "observer")
                view = workers.submit(b.get, "/lab")
                until = monotonic() + 3
                while True:
                    state = command()
                    if (state["queued"] == 2 if mode == "worker" else
                            "pool_full" in state["times"] and state["borrowed"] == 2):
                        break
                    assert monotonic() < until and not login.done() and not view.done()
                    sleep(.005)
            finally:
                command("release")
            assert login.result().status_code == 303 and view.result().status_code == 200
            returned(db, command)
            print(mode, "login 303 list 200")


def main():
    if (not re.fullmatch("nx-close-[a-f0-9]{12}", os.getenv("SYNTHETIC_PROBE", ""))
            or [os.getenv(k) for k in ("PGHOST", "PGDATABASE", "PGUSER")] != ["db", "rehearsal", "rehearsal"]):
        raise RuntimeError("SYNTHETIC_ONLY")
    db = Database()
    assert db.read("""SELECT current_user,current_setting('transaction_read_only'),
        current_setting('server_version_num')::int/10000,(SELECT count(*) FROM staff)""") == [("nexus_backup", "on", 16, 0)]
    for user in ("reviewer", "closer", "observer"):
        auth.make_staff(AuthService(db.app), user, ["ADMIN"])
    with server(8001) as (a, other), server(8000) as (b, command):
        sign_in(a, "reviewer")
        sign_in(b, "closer")
        for name, tail in CASES.items():
            key = receipt(db, a, tail, "T-4C" + tail)
            verify(db, name, key)
            if name == "normal":
                compatible(db, a, b, key)
            elif name in ("table_short", "table_long"):
                session_table(db, a, b, command, name, key)
            elif name == "hold":
                assert hold(a, key).status_code == 303
                assert check(b, key, 4).status_code == 409
                verify(db, name, key, 4, held=1)
            elif name in ("business", "audit", "hold_audit"):
                locked(db, a, b, command, name, key)
            elif name in ("session", "service"):
                preflight(db, a, b, command, name, key)
            elif name in ("unknown", "expired"):
                outcome(db, a, b, command, name, key)
            else:
                race(db, a, b, command, name, key)
            returned(db, other)
            returned(db, command)
        unrelated(db, b, command)
        assert AccessLogger(db.reader).verify()["ok"]
        print("PASS", len(CASES), "HOLD_EXCEL")


if __name__ == "__main__":
    try:
        main()
    except Exception as error:
        places = [f"{f.name}:{f.lineno}" for f in traceback.extract_tb(error.__traceback__)
                  if "/scripts/" in f.filename or "/tests/" in f.filename]
        print("DELAY_PROBE_FAILED", type(error).__name__, *places, file=sys.stderr)
        raise SystemExit(1) from None
