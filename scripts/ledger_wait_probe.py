"""4C 전용 합성 원장. 실제 HTTP, 별도 읽기 SQL과 폴더를 대조한다."""

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import os
import re
import sys
from time import monotonic, monotonic_ns, sleep
import traceback

import httpx
from sqlalchemy import event

from app.kernel.access_log import AccessLogger
from app.kernel.auth import AuthService
from scripts.delay_probe import guidance, returned, server
from scripts.hold_probe import Database
from scripts.output_wait_probe import DAYS, USERS, login, publication, timed, wait_for
from scripts.privacy_probe import sign_in
from ledger_helpers import import_token, period_book
from paper_evidence import PaperLedger, Source
import test_auth_access_log as auth
import test_excel_safety as excel
from test_intake_handoff import REGISTER, HANDOFF, handoff, intake


# 기준본과 변경본에 같은 번호·일자·직원을 쓴다. 미회신 CLO는 각각 OPEN 한 건을 기대한다.
CHARTS = [f"T-W{i:03d}" for i in range(16)]
LARGE = [f"T-B{i:04d}" for i in range(1000)]
DAY = DAYS[0]


def instrument(service, times):
    """격리 시험 서버에서만 계측한다. SQL·인수·업무 자료를 내보내지 않는다."""
    evaluate = service.tasks._evaluate

    def measured(now):
        times["start"] = monotonic_ns()
        rows = evaluate(now)
        times["end"] = monotonic_ns()
        times["candidates"] = len(rows)
        return rows

    service.tasks._evaluate = measured

    @event.listens_for(service.engine, "before_cursor_execute")
    def before(db, cursor, sql, params, context, many):
        if "pg_advisory_xact_lock" in sql and isinstance(params, dict) and params.get("key") == 7340012:
            times["attempts"] = times.get("attempts", 0) + 1
            times["synced"] = service.tasks._synced

    @event.listens_for(service.engine, "after_cursor_execute")
    def after(db, cursor, sql, params, context, many):
        if "pg_advisory_xact_lock(7340013)" in sql:
            times["intake"] = monotonic_ns()
        if "pg_advisory_xact_lock" in sql and isinstance(params, dict) and params.get("key") == 7340012:
            times.setdefault("acquired", monotonic_ns())
            db.info["measured"] = True

    @event.listens_for(service.engine, "handle_error")
    def failed(context):
        if getattr(context.original_exception, "sqlstate", None) == "55P03":
            times["timeouts"] = times.get("timeouts", 0) + 1

    @event.listens_for(service.engine.pool, "checkin")
    def released(connection, record):
        if record.info.pop("measured", False):
            times["returned"] = monotonic_ns()


def register(db, staff, kind, chart, day):
    user, client, csrf = staff
    fields = dict(intake(client, kind, chart, str(day)), csrf_token=csrf)
    assert client.post(REGISTER, data=fields).status_code == 303
    key, = db.read("""SELECT e.id FROM patients p JOIN exams e ON p.id=e.patient_id
        JOIN form_events f ON f.result_id=e.id JOIN staff s ON s.id=f.actor_id
        JOIN access_logs a ON a.subject_ref=p.chart_no AND a.actor_id=s.id
        WHERE f.request_id=%s AND f.phase='DONE' AND s.username=%s AND a.outcome='OK'
          AND a.action='CREATE' AND a.target_type='ledger_entry' AND p.chart_no=%s
          AND e.kind=%s AND e.exam_date=%s AND e.version=0""", fields["request_id"], user, chart, kind, day)
    return key[0]


def business(db):
    return [db.read(f"SELECT to_jsonb(t) FROM {table} t ORDER BY id") for table in (
        "patients", "exams", "specimens", "exam_results", "ledger_handoffs", "ledger_import_batches",
        "rules", "tasks", "rule_runs", "ledger_exports", "correction_events", "lab_holds")] + [
        db.read("SELECT * FROM form_events WHERE phase='DONE' ORDER BY id"),
        db.read("SELECT * FROM access_logs WHERE action IN ('CREATE','UPDATE','EXPORT','EXPORT_FILE') "
                "OR target_type='excel_commit' ORDER BY sequence_no")]


def rule_timeout(db, command, client, synced):
    form = excel.issue(client, "T-RULE", ledger="clo")
    before = business(db)
    command("control")
    with db.owner.begin() as gate:
        gate.exec_driver_sql("SELECT pg_advisory_xact_lock(7340012)")
        page, ms = timed(client.post, excel.COMMIT, data=form, timeout=16)
        data = command()["times"]
        assert data.pop("intake") > 0
        print("rule_timeout", synced, ms, page.status_code, data)
        assert data == dict(attempts=1, synced=synced, timeouts=1)
        assert page.status_code == 409 and "폼은 폐기" in page.text
        assert business(db) == before
    excel.reject(client, form, 410)
    assert business(db) == before
    returned(db, command)


def common(db, command, staff, baseline):
    _, a, csrf = staff[0]
    _, b, _ = staff[1]
    forms = [(a, HANDOFF, dict(handoff(a, "4"), csrf_token=csrf)),
             (b, excel.COMMIT, excel.issue(b, "T-IMPORT", ledger="clo")),
             (a, REGISTER, dict(intake(a, "CLO", "T-NEW", str(DAY)), csrf_token=csrf))]
    before = business(db)
    with ThreadPoolExecutor(4) as pool:
        with db.owner.begin() as gate:
            gate.exec_driver_sql("SELECT pg_advisory_xact_lock(7340013)")
            jobs = []
            for index, (client, path, data) in enumerate(forms):
                jobs.append(pool.submit(timed, client.post, path, data=data))
                if index < 2 or not baseline:
                    wait_for(index + 1, db, "locktype='advisory' AND objid=7340013")
            view = pool.submit(timed, b.get, "/dashboard")
            sleep(.5)
            state = command()
            print("common_used_workers", state["used"], state["borrowed"])
            assert view.done() == (not baseline) and state["used"] == (2 if baseline else 3)
            if not baseline:
                replies = [job.result(timeout=8) for job in jobs]
                assert [page.status_code for page, ms in replies] == [503, 409, 503]
                assert all("이번 제출은 저장되지 않았습니다" in replies[i][0].text for i in (0, 2))
                assert "폼은 폐기" in replies[1][0].text
                assert business(db) == before
                returned(db, command)
        page, ms = view.result()
        assert page.status_code == 200
        print("common_ms", ms, [(r.status_code, t) for r, t in [job.result() for job in jobs]])
    if baseline:
        assert [j.result()[0].status_code for j in jobs] == [303, 200, 303]
    else:
        excel.reject(b, forms[1][2], 410)
        assert business(db) == before
        fresh = dict(handoff(a, "4"), csrf_token=csrf)
        assert a.post(HANDOFF, data=fresh).status_code == 303
        assert b.post(excel.COMMIT, data=excel.issue(b, "T-IMPORT", ledger="clo")).status_code == 200
        register(db, staff[0], "CLO", "T-NEW", DAY)
    assert db.read("""SELECT p.chart_no,e.version,h.case_count,h.specimen_count,s.username
        FROM exams e JOIN patients p ON p.id=e.patient_id JOIN specimens sp ON sp.exam_id=e.id
        JOIN ledger_handoffs h ON sp.handoff_id=h.id JOIN access_logs a ON a.subject_ref=p.chart_no
        JOIN staff s ON s.id=a.actor_id WHERE a.target_type='ledger_handoff' AND a.outcome='OK'
        ORDER BY p.chart_no""") == [(chart, 1, 2, 4, USERS[0]) for chart in ("T-4C32", "T-4C34")]
    assert db.read("""SELECT p.chart_no,e.version,s.username,a.detail_count FROM exams e
        JOIN patients p ON p.id=e.patient_id JOIN access_logs a ON a.subject_ref=p.id::text
        JOIN staff s ON s.id=a.actor_id WHERE a.target_type='excel_commit'
        AND a.outcome='IMPORTED:'||e.import_batch_id::text""") == [("T-IMPORT", 0, USERS[1], 1)]
    returned(db, command)


def pressure(db, command, staff, observer, baseline, keys):
    _, client, csrf = staff[0]
    second = staff[1][1]
    idle, elapsed = timed(second.get, "/clo")
    assert idle.status_code == 200
    print("idle_16_open_clo_ms", elapsed)
    before = business(db)
    command("control")
    with ThreadPoolExecutor(20) as pool:
        with db.owner.begin() as gate:
            gate.exec_driver_sql("SELECT pg_advisory_xact_lock(7340012)")
            jobs = []
            for i, key in enumerate(keys):
                jobs.append(pool.submit(timed, client.post, f"/ledger/cases/{key}/receive",
                                        data=dict(csrf_token=csrf, result_notation="+" if i % 2 else "-")))
                if i == 1:
                    wait_for(1 if baseline else 2, db, "locktype='advisory' AND objid=7340012")
                    sleep(.1)
                    print("two_workers", command()["used"], "login_ms", login(observer))
            stop = monotonic() + 3
            while (db.read("""SELECT count(*) FROM pg_locks WHERE relation='exams'::regclass
                       AND mode='RowShareLock' AND granted""") != [(15,)] if baseline
                   else sum(j.done() for j in jobs) < 14):
                assert monotonic() < stop
                sleep(.01)
            check = pool.submit(login, observer)
            view = pool.submit(timed, second.get, "/clo")
            sleep(.7)
            state = command()
            print("saturation", state["used"], state["borrowed"], "pool_full" in state["times"],
                  "completed", sum(j.done() for j in jobs), "view_login", view.done(), check.done())
            if baseline:
                assert not view.done() and not check.done()
                assert state["used"] == 15 and "pool_full" in state["times"]
            else:
                assert view.done() and check.done()
                assert state["used"] == 2 and "pool_full" not in state["times"]
                for i, job in enumerate(jobs):
                    page, _ = job.result(timeout=5)
                    if i < 2:
                        guidance(page, 1, 503)
                    else:
                        assert page.status_code == 409 and "동시 저장 한도" in page.text
                assert command()["times"]["attempts"] == 2
                assert business(db) == before
                returned(db, command)
        page, ms = view.result()
        assert page.status_code == 200
        replies = [j.result() for j in jobs]
        print("pressure_ms", ms, check.result(), [(r.status_code, t) for r, t in replies])
    if baseline:
        assert all(r.status_code == 303 for r, _ in replies)
    else:
        assert business(db) == before
        # 이미 다른 부하로 풀이 찬 경우도 업무를 예약하지 않는다.
        try:
            assert command("pool")["held"] == 15
            reply = client.post(f"/ledger/cases/{keys[0]}/receive", data=dict(csrf_token=csrf, result_notation="-"))
            guidance(reply, 0, 503)
        finally:
            command("release")
        returned(db, command)
        assert business(db) == before
        # 원회차 재조회 후 각각 새 요청 한 번. 마지막 회차만 COMMIT 직후 응답 실패를 주입하고 더 보내지 않는다.
        for i, key in enumerate(keys):
            assert client.get(f"/clo?selected_id={key}").status_code == 200
            if key == keys[-1]:
                command("result_unknown")
            reply = client.post(f"/ledger/cases/{key}/receive",
                                data=dict(csrf_token=csrf, result_notation="+" if i % 2 else "-"))
            if key == keys[-1]:
                command("release")
                guidance(reply, 2)
            else:
                assert reply.status_code == 303
    assert db.read("""SELECT e.id,p.chart_no,e.version,r.result_code,s.username,t.status
        FROM exams e JOIN patients p ON p.id=e.patient_id JOIN exam_results r ON r.exam_id=e.id
        JOIN access_logs a ON a.subject_ref=p.chart_no JOIN staff s ON s.id=a.actor_id
        JOIN tasks t ON t.subject_id=e.id WHERE e.id=ANY(%s) AND a.target_type='ledger_result'
        AND a.action='UPDATE' AND a.outcome='OK' ORDER BY p.chart_no""", keys) == [
            (key, CHARTS[i], 1, "+" if i % 2 else "-", USERS[0], "AUTO_RESOLVED") for i, key in enumerate(keys)]
    assert db.read("SELECT count(*) FROM access_logs WHERE target_type='ledger_result'") == [(len(keys),)]
    returned(db, command)


def large_import(db, command, staff, observer):
    _, a, csrf = staff[0]
    b = staff[1][1]
    rows = [[DAY, chart, "합성대조", "F", ""] for chart in LARGE]
    page, preview = timed(excel.upload, a, period_book("clo", rows), "clo")
    form = dict(token=import_token(page), csrf_token=csrf)
    reference = re.search(r"대조 번호 ([a-f0-9]{12})", page.text)[1]
    command("control")
    with ThreadPoolExecutor(4) as pool:
        job = pool.submit(timed, a.post, excel.COMMIT, data=form, timeout=60)
        metrics = []
        for phase in ("intake", "acquired"):
            deadline = monotonic() + 20
            while phase not in command()["times"]:
                assert monotonic() < deadline and not job.done()
                sleep(.005)
            metrics.append((pool.submit(timed, b.get, "/clo"), pool.submit(login, observer)))
        page, total = job.result()
        assert page.status_code == 200 and reference in page.text
        assert all(view.result()[0].status_code == 200 for view, _ in metrics)
        values = command()["times"]
        assert values["candidates"] == len(rows) + 1
        assert values["intake"] <= values["acquired"] <= values["start"] <= values["end"] <= values["returned"]
        print("large_ms", len(rows), "preview", preview, "commit", total, "candidates", values["candidates"],
              "evaluate", round((values["end"] - values["start"]) / 1e6, 1),
              "until_checkin", {k: round((values["returned"] - values[k]) / 1e6, 1) for k in ("intake", "acquired")},
              "clo_login", [(view.result()[1], visit.result()) for view, visit in metrics])
    # 1천 행 각각의 엑셀 위치, 실제 회차, 환자별 감사와 열린 할 일을 독립 집합으로 맞춘다.
    batch, = db.read("""SELECT b.id, f.targets FROM ledger_import_batches b JOIN form_events f
        ON b.id=f.result_id AND f.request_id=b.id JOIN staff s ON s.id=f.actor_id
        WHERE f.operation='IMPORT_ROWS' AND f.phase='DONE' AND s.username=%s AND b.accepted=%s
        AND left(replace(b.id::text,'-',''),12)=%s""", USERS[0], len(rows), reference)
    links = db.read("""SELECT p.chart_no,e.id::text FROM exams e JOIN patients p ON p.id=e.patient_id
        JOIN specimens sp ON sp.exam_id=e.id JOIN tasks t ON t.subject_id=e.id
        JOIN rules r ON r.id=t.rule_id JOIN rule_runs rr ON rr.id=t.run_id
        JOIN access_logs a ON a.subject_ref=p.id::text JOIN staff s ON s.id=a.actor_id
        WHERE e.source='IMPORT' AND e.import_batch_id=%s AND e.kind='CLO' AND e.exam_date=%s
          AND e.version=0 AND t.status='OPEN' AND r.rule_id='PATH.L02' AND rr.status='SUCCEEDED'
          AND a.target_type='excel_commit' AND a.outcome='IMPORTED:'||e.import_batch_id::text
          AND a.detail_count=%s AND s.username=%s ORDER BY p.chart_no""", batch.id, DAY, len(rows), USERS[0])
    assert [row[0] for row in links] == LARGE
    assert batch.targets == [dict(key=key, kind="CLO", sheet="시트 1", row=i, version=0)
                             for i, (_, key) in enumerate(links, 2)]
    assert db.read("SELECT count(*) FROM access_logs WHERE target_type='excel_commit'") == [(len(rows) + 1,)]
    excel.reject(a, form, 410)
    returned(db, command)


def main():
    if (not re.fullmatch("nx-close-[a-f0-9]{12}", os.getenv("SYNTHETIC_PROBE", ""))
            or [os.getenv(k) for k in ("PGHOST", "PGDATABASE", "PGUSER")] != ["db", "rehearsal", "rehearsal"]):
        raise RuntimeError("SYNTHETIC_ONLY")
    baseline = sys.argv[1] == "baseline"
    db = Database()
    assert db.read("""SELECT current_user,current_setting('transaction_read_only'),
        current_setting('server_version_num')::int/10000,(SELECT count(*) FROM staff),
        pg_get_userbyid(relowner) <> 'nexus_app' FROM pg_class WHERE oid='exams'::regclass""") == [
            ("nexus_backup", "on", 16, 0, True)]
    for user in (*USERS, "observer"):
        auth.make_staff(AuthService(db.app), user, ["ADMIN"])
    with (server(8003, imports=True) as (a, command),
          httpx.Client(base_url=a.base_url, trust_env=False, timeout=30) as b,
          httpx.Client(base_url=a.base_url, trust_env=False, timeout=30) as observer):
        staff = [(user, client, sign_in(client, user)) for user, client in zip(USERS, (a, b))]
        rule_timeout(db, command, a, False)
        assert b.get("/dashboard").status_code == 200
        rule_timeout(db, command, a, True)
        key = register(db, staff[0], "BIOPSY", "T-4C32", DAYS[32])
        plan = PaperLedger(db.reader, Path("/tmp"), [Source(key, DAYS[32], "T-4C32")])
        publication(db, command, plan, staff, observer, serialized=baseline)
        common(db, command, staff, baseline)
        keys = [register(db, staff[0], "CLO", chart, DAY) for chart in CHARTS]
        pressure(db, command, staff, observer, baseline, keys)
        large_import(db, command, staff, observer)
        plan.check()
        returned(db, command)
        assert AccessLogger(db.reader).verify()["ok"]
        print("PASS", sys.argv[1], "HOLD_EXCEL")


if __name__ == "__main__":
    try:
        main()
    except Exception as error:
        places = [f"{f.name}:{f.lineno}" for f in traceback.extract_tb(error.__traceback__)
                  if "/scripts/" in f.filename or "/tests/" in f.filename]
        print("LEDGER_PROBE_FAILED", type(error).__name__, *places, file=sys.stderr)
        raise SystemExit(1) from None
