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

from app.kernel.access_log import AccessLogger
from app.kernel.auth import AuthService
from scripts.hold_probe import Database, receipt, ref, hold, check
from scripts.privacy_probe import sign_in
import test_auth_access_log as auth


# 모두 별도 원의뢰로 시작한다. 확정·보류 대조군 외에는 v3, 미종결, 감사 0건이어야 한다.
CASES = {"normal": "01", "control": "02", "pool": "03", "worker": "04", "commit": "05", "hold": "06"}
BASELINE = True


@contextmanager
def server(port):
    env = {k: os.environ[k] for k in ("PATH", "PYTHONPATH", "SYNTHETIC_PROBE", "PGHOST", "PGDATABASE")}
    env.update(PGUSER="nexus_app", PGPASSWORD=os.environ["CORIOPS_APP_PASSWORD"],
               CORIOPS_DATABASE_URL="postgresql+psycopg://", CORIOPS_EXPORT_DIR="/tmp", PYTHONDONTWRITEBYTECODE="1")
    with subprocess.Popen([sys.executable, "-m", "scripts.delay_server", str(port)], env=env, text=True,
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
        WHERE a.usename='nexus_app' AND (l.locktype='advisory' OR l.mode='RowExclusiveLock' OR NOT l.granted)""") == [(0,)]


def race(db, a, b, command, name, key):
    mode = name if name in ("pool", "worker") else "control"
    path = f"/lab/cases/{key}/"
    mark = dict(csrf_token=auth.csrf(a), version=3, critical_items=["AST"])
    close = dict(csrf_token=auth.csrf(b), version=3)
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
                second = workers.submit(b.post, path + "check", data=close)
                if BASELINE and mode != "control":
                    until = monotonic() + 3
                    while True:
                        state = command()
                        if "pool_full" in state["times"] or state["queued"]:
                            break
                        assert monotonic() < until and not second.done()
                        sleep(.005)
                    assert (state["queued"] == 1, "pool_full" in state["times"]) == (
                        mode == "worker", mode == "pool")
                    times["waiting"] = monotonic_ns()
                else:
                    result = second.result(timeout=3)
                    times["rejected"] = monotonic_ns()
                    assert result.status_code == (409 if mode == "control" else 503)
                times.update(command()["times"])
                assert times["review_wait"] < times["arrival"] < times.get("waiting", times.get("rejected"))
                assert not first.done()
                verify(db, name, key)
            assert first.result(timeout=5).status_code == (303 if name == "commit" else 500)
            times["committed" if name == "commit" else "rolled_back"] = monotonic_ns()
            if name == "commit":
                verify(db, name, key, 5, reviewed=1)
            else:
                assert db.business() == before
            if BASELINE and mode != "control":
                assert not second.done()
        finally:
            times["release"] = monotonic_ns()
            command("release")
        result = second.result(timeout=5)
        late = BASELINE and mode != "control"
        if late:
            assert result.status_code == 303
            verify(db, name, key, 4, closed=1)
        elif name == "commit":
            assert b.post(path + "check", data=close).status_code == 409
            verify(db, name, key, 5, reviewed=1)
        else:
            assert db.business() == before
        returned(db, command)
        times["verified"] = monotonic_ns()
        print(name, result.status_code, "late", int(late), "us",
              {k: (v - times["review_wait"]) // 1000 for k, v in sorted(times.items(), key=lambda p: p[1])})


def main():
    if (not re.fullmatch("nx-close-[a-f0-9]{12}", os.getenv("SYNTHETIC_PROBE", ""))
            or [os.getenv(k) for k in ("PGHOST", "PGDATABASE", "PGUSER")] != ["db", "rehearsal", "rehearsal"]):
        raise RuntimeError("SYNTHETIC_ONLY")
    db = Database()
    assert db.read("""SELECT current_user,current_setting('transaction_read_only'),
        current_setting('server_version_num')::int/10000,(SELECT count(*) FROM staff)""") == [("nexus_backup", "on", 16, 0)]
    for user in ("reviewer", "closer"):
        auth.make_staff(AuthService(db.app), user, ["ADMIN"])
    with server(8001) as (a, other), server(8000) as (b, command):
        sign_in(a, "reviewer")
        sign_in(b, "closer")
        for name, tail in CASES.items():
            key = receipt(db, a, tail, "T-4C" + tail)
            verify(db, name, key)
            if name == "normal":
                assert check(b, key).status_code == 303
                verify(db, name, key, 4, closed=1)
            elif name == "hold":
                assert hold(a, key).status_code == 303
                assert check(b, key, 4).status_code == 409
                verify(db, name, key, 4, held=1)
            else:
                race(db, a, b, command, name, key)
            returned(db, other)
            returned(db, command)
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
