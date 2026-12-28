"""격리 합성 HTTP. 업무 응답과 별개로 읽기 계정에서 사전 원장·출력 파일·감사를 검증한다."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from datetime import date, timedelta
import os
from pathlib import Path
from statistics import median
import re
import sys
from threading import Barrier
from time import monotonic, sleep
import traceback

import httpx

from app.kernel.access_log import AccessLogger, LOCK_KEY
from app.kernel.auth import AuthService
from scripts.delay_probe import returned, server
from scripts.hold_probe import Database
from scripts.privacy_probe import sign_in
from paper_evidence import PaperLedger, Source
import test_auth_access_log as auth
from test_close_reprint import paper_form
from test_intake_handoff import REGISTER, intake


PATH = "/ledger/paper/export"
# 정상 동시 16일, 잠금 동시 16일, 게시 대조 1일, 응답 유실 1일, 겹친 신규 접수 1일. 사본은 허용하지 않는다.
DAYS = [date(2025, 11, 1) + timedelta(days=i) for i in range(35)]
USERS = ("firstshift", "secondshift")


def timed(call, *args, **kwargs):
    start = monotonic()
    response = call(*args, **kwargs)
    return response, round((monotonic() - start) * 1000, 1)


def login(client):
    response, ms = timed(auth.login, client, "observer")
    assert response.status_code == 303
    return ms


def wait_for(count, db, condition):
    until = monotonic() + 5
    while db.read(f"""SELECT count(*) FROM pg_locks JOIN pg_stat_activity USING(pid)
                       WHERE usename='nexus_app' AND NOT granted AND {condition}""") != [(count,)]:
        assert monotonic() < until
        sleep(.005)


def issue(plan, staff, index):
    user, client, csrf = staff[index % 2]
    day = DAYS[index]
    fields = paper_form(client, "pathology", day, day)
    assert fields["date_from"] == fields["date_to"] == str(day)
    return plan.plan(fields, user), client, dict(fields, csrf_token=csrf)


def wave(db, command, plan, staff, observer, baseline, locked):
    start = 16 if locked else 0
    items = [issue(plan, staff, i) for i in range(start, start + 16)]
    plan.check()
    barrier = Barrier(17, timeout=10)

    def post(client, data):
        barrier.wait()
        return timed(client.post, PATH, data=data, timeout=30)

    command("control")
    with ThreadPoolExecutor(17) as workers:
        jobs = [workers.submit(post, client, data) for _, client, data in items]
        with db.owner.begin() if locked else nullcontext() as gate:
            if locked:
                gate.exec_driver_sql("SELECT pg_advisory_xact_lock(7340014)")
            began = monotonic()
            barrier.wait()
            if locked:
                expected = 15 if baseline else 2
                wait_for(expected, db, "locktype='advisory' AND objid=7340014")
                state = command()
                print("waiting", expected, "used", state["used"], "workers", state["borrowed"])
                assert expected <= state["used"] <= (15 if baseline else 4)
            other = workers.submit(login, observer)
            if locked:
                sleep(max(0, began + 1 - monotonic()))
                state = command()
                print("at 1s", state["used"], state["borrowed"], "pool_full" in state["times"],
                      "completed", sum(j.done() for j in jobs))
                if baseline:
                    assert not other.done() and "pool_full" in state["times"]
                else:
                    assert other.result(timeout=1) < 1000
                    assert state["used"] == state["borrowed"] == 2
                    assert "pool_full" not in state["times"]
                    assert sum(j.done() for j in jobs) == 14
                    assert all(j.result(timeout=4)[0].status_code == 409 for j in jobs)
                    plan.check()
                    returned(db, command)
                sleep(max(0, began + 10 - monotonic()))
        duration = round((monotonic() - began) * 1000, 1)
        elapsed = other.result()
        groups = {}
        for (item, _, _), job in zip(items, jobs):
            response, ms = job.result()
            if response.status_code == 303:
                assert baseline or not locked
                item.response(response, 303, "PUBLISHED")
                kind = "published"
            else:
                assert not baseline and "재전송·재출력 중지" in response.text
                item.response(response, 409, "ISSUED")
                kind = "capacity" if "동시 출력" in response.text else "timeout"
                if kind == "timeout":
                    assert locked and "준비 잠금" in response.text and "취소" in response.text
            groups.setdefault(kind, []).append(ms)
        print("hold_ms", duration if locked else 0, "login_ms", elapsed,
              {k: (len(v), min(v), max(v)) for k, v in groups.items()})
        if locked and not baseline:
            assert len(groups["capacity"]) == 14 and len(groups["timeout"]) == 2
            assert max(groups["capacity"]) < 1000
        if baseline:
            assert len(groups["published"]) == 16
        elif not locked:
            assert len(groups["published"]) >= 2
    returned(db, command)
    plan.check()
    return elapsed


def publication(db, command, plan, staff, observer, *, serialized=False):
    # 준비 SHARE 뒤에 쓰기를 먼저 줄 세운다. 업무 코드를 멈추거나 게시 경로를 대체하지 않는다.
    item, client, fields = issue(plan, staff, 32)
    _, second, csrf = staff[1]
    new = dict(intake(second, "BIOPSY", "T-4C34", str(DAYS[-1])), csrf_token=csrf)
    plan.check()
    for name, path in (("dashboard", "/dashboard"), ("clo", "/clo"), ("lab", "/lab")):
        page, ms = timed(client.get, path)
        assert page.status_code == 200
        print("idle", name, ms)
    row = "relation='exams'::regclass AND mode='RowExclusiveLock'"
    with ThreadPoolExecutor(7) as workers:
        with db.app.begin() as writer:
            with db.owner.begin() as gate:
                gate.exec_driver_sql("SELECT pg_advisory_xact_lock(%s)", (LOCK_KEY,))
                output = workers.submit(timed, client.post, PATH, data=fields)
                wait_for(1, db, f"locktype='advisory' AND objid={LOCK_KEY}")
                writing = workers.submit(writer.exec_driver_sql, "LOCK TABLE exams IN ROW EXCLUSIVE MODE")
                wait_for(1, db, row)
            writing.result(timeout=3)
            wait_for(1, db, "relation='exams'::regclass AND mode='ShareLock'")
            item.state = "PREPARED"
            plan.check()
            registration = workers.submit(timed, second.post, REGISTER, data=new)
            wait_for(1, db, row)
            view = workers.submit(timed, client.get, "/dashboard")
            clo = workers.submit(timed, second.get, "/clo")
            other = workers.submit(timed, second.get, "/lab")
            unrelated = workers.submit(login, observer)
            sleep(1)
            state = command()
            print("publication_used_workers", state["used"], state["borrowed"])
            assert not output.done() and not registration.done()
            assert view.done() == clo.done() == (not serialized)
            assert other.done() and unrelated.done()
        page, publish_ms = output.result()
        item.response(page, 303, "PUBLISHED")
        registered, intake_ms = registration.result()
        dashboard, view_ms = view.result()
        clo_page, clo_ms = clo.result()
        assert clo_page.status_code == 200
        lab, lab_ms = other.result()
        assert registered.status_code == 303 and dashboard.status_code == lab.status_code == 200
        print("overlap_ms", dict(output=publish_ms, intake=intake_ms, dashboard=view_ms, clo=clo_ms,
                                 lab=lab_ms, login=unrelated.result()))
    assert db.read("""SELECT p.chart_no,e.exam_date,e.version,f.actor_id,a.actor_id
        FROM patients p JOIN exams e ON p.id=e.patient_id JOIN form_events f ON f.result_id=e.id
        JOIN access_logs a ON a.subject_ref=p.chart_no AND a.action='CREATE' AND a.target_type='ledger_entry'
        WHERE f.request_id=%s AND f.phase='DONE' AND a.outcome='OK'""", new["request_id"]) == [
            ("T-4C34", DAYS[-1], 0, plan.actors[USERS[1]], plan.actors[USERS[1]])]
    plan.check()
    returned(db, command)


def unknown(db, command, plan, staff):
    item, client, fields = issue(plan, staff, 33)
    plan.check()
    command("output_unknown")
    try:
        page = client.post(PATH, data=fields)
    finally:
        command("release")
    assert page.status_code == 503 and "미저장으로 단정할 수 없습니다" in page.text
    assert "재출력 중지" in page.text and "<form" not in page.text and "location" not in page.headers
    # 결과 감사 COMMIT 응답만 유실했다. 실제 성공 1건과 파일을 확인하고 재전송하지 않는다.
    item.state = "PUBLISHED"
    plan.check()
    returned(db, command)
    print("unknown 503 published 1")


def main():
    if (not re.fullmatch("nx-close-[a-f0-9]{12}", os.getenv("SYNTHETIC_PROBE", ""))
            or [os.getenv(k) for k in ("PGHOST", "PGDATABASE", "PGUSER")] != ["db", "rehearsal", "rehearsal"]):
        raise RuntimeError("SYNTHETIC_ONLY")
    baseline = sys.argv[1] == "baseline"
    db = Database()
    assert db.read("""SELECT current_user,current_setting('transaction_read_only'),
        current_setting('server_version_num')::int/10000,(SELECT count(*) FROM staff)""") == [("nexus_backup", "on", 16, 0)]
    for user in (*USERS, "observer"):
        auth.make_staff(AuthService(db.app), user, ["ADMIN"])
    with (server(8002) as (a, command), httpx.Client(base_url=a.base_url, trust_env=False, timeout=30) as b,
          httpx.Client(base_url=a.base_url, trust_env=False, timeout=30) as observer):
        staff = [(user, client, sign_in(client, user)) for user, client in zip(USERS, (a, b))]
        sources = []
        for i, day in enumerate(DAYS[:-1]):
            chart = f"T-4C{i:02}"
            form = intake(a, "BIOPSY", chart, str(day))
            assert a.post(REGISTER, data=dict(form, csrf_token=staff[0][2])).status_code == 303
            (key,), = db.read("SELECT result_id FROM form_events WHERE request_id=%s AND phase='DONE'", form["request_id"])
            sources.append(Source(key, day, chart))
        plan = PaperLedger(db.reader, Path("/tmp"), sources)
        idle = [login(observer) for _ in range(3)]
        print("idle_login_ms", idle)
        for locked in (False, True):
            elapsed = wave(db, command, plan, staff, observer, baseline, locked)
            print("login_delta_ms", round(elapsed - median(idle), 1))
        if not baseline:
            item, client, fields = issue(plan, staff, 16)
            plan.check()
            item.response(client.post(PATH, data=fields), 303, "PUBLISHED")
            plan.check()
            print("fresh request published 1")
        publication(db, command, plan, staff, observer, serialized=baseline)
        if not baseline:
            unknown(db, command, plan, staff)
        returned(db, command)
        assert db.read("""SELECT count(*) FROM pg_locks JOIN pg_stat_activity USING(pid)
            WHERE usename='nexus_app' AND locktype IN ('relation','advisory')""") == [(0,)]
        assert db.read("SELECT count(*) FROM exams") == [(len(DAYS),)]
        assert AccessLogger(db.reader).verify()["ok"]
        print("PASS", sys.argv[1], "HOLD_EXCEL")


if __name__ == "__main__":
    try:
        main()
    except Exception as error:
        places = [f"{f.name}:{f.lineno}" for f in traceback.extract_tb(error.__traceback__)
                  if "/scripts/" in f.filename or "/tests/" in f.filename]
        print("OUTPUT_PROBE_FAILED", type(error).__name__, *places, file=sys.stderr)
        raise SystemExit(1) from None
