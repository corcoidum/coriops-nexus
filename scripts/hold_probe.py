"""hold_rehearsal의 별도 합성 클라이언트. 기대값은 응답이나 조회 결과가 아니라 아래 원장에 미리 적는다.

실제 HTTP로 쓰고 별도 nexus_backup 읽기 연결로 대조한다. 오류에는 종류와 위치만, 결과에는 상태·건수·요약값만 남긴다.
"""

from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import hashlib
import json
import os
import re
import subprocess
import sys
import time
import traceback
from uuid import UUID, uuid4

import httpx
from sqlalchemy import create_engine
from sqlalchemy.exc import DBAPIError

from app.kernel.access_log import AccessLogger
from app.kernel.auth import AuthService
from scripts.backup_lab_check import HOLD_AUDIT_SQL
from scripts.privacy_probe import ERRORS, MARKERS, inspect_error, sign_in
import test_auth_access_log as auth
import test_corrections as corrections
import test_excel_safety as excel
import test_intake_handoff as intake


ADMIN, NURSE = "holdadmin", "holdnurse"
NOTES = ("G23-이전-합성", "G23-이후-합성")
MARKERS.extend((ADMIN, NURSE, *NOTES))
CLOSE = "UPDATE lab_cases SET checked_at=now(), checked_by='direct' WHERE id=%s"
GATE = 6149824

# 사전 기대 원장: 접수번호 끝자리 -> (차트번호, 종결 여부, 보류 사유, 감사 연결). 같은 차트의 회차를 일부러 겹쳐 둔다.
COMMON = {
    "A1": ("T-3C21", False, "CORRECTION", "EXACT"), "A2": ("T-3C21", False, "REVIEW_UNKNOWN", "EXACT"),
    "A3": ("T-3C21", True, None, None),
    "N1": ("T-3C22", True, None, None), "N2": ("T-3C23", True, None, None), "N3": ("T-3C24", True, None, None),
    "Q1": ("T-3C25", False, "CORRECTION", "HOLD_ONLY"),  # 0011 위에서 #35 앱이 등록한 보류
    # 동시 처리: 앞선 쪽, 확정·취소, 종결 앱 순서
    "R1": ("T-3C31", False, "CORRECTION", "EXACT"), "R2": ("T-3C32", False, "CORRECTION", "EXACT"),
    "R3": ("T-3C33", True, None, None), "R4": ("T-3C34", True, None, None),
    "R5": ("T-3C35", True, None, None), "R6": ("T-3C36", True, None, None),
    "R7": ("T-3C37", False, "CORRECTION", "EXACT"), "R8": ("T-3C38", False, "CORRECTION", "EXACT"),
    "F1": ("T-3C41", False, "CORRECTION", "EXACT"),
}
LEDGER = {
    "fresh": {**COMMON,
              "S1": ("T-3C01", False, "CORRECTION", "HOLD_ONLY"), "S2": ("T-3C01", True, None, None),
              "S3": ("T-3C03", True, "LATE_REPLY", "HOLD_ONLY"), "S4": ("T-3C04", False, "CORRECTION", "HOLD_ONLY"),
              "G1": ("T-3C51", True, None, None)},
    "legacy": {**COMMON,
               "L1": ("T-3C11", True, "LATE_REPLY", "EXACT"), "L2": ("T-3C12", False, "CORRECTION", "EXACT"),
               "L3": ("T-3C12", True, None, None)},
}
# (앞선 쪽, 결말, 종결하는 앱) -> 회차. 보류는 항상 현재 앱이 한다.
RACES = {("hold", "commit", "previous"): "R1", ("hold", "commit", "main"): "R2",
         ("hold", "rollback", "previous"): "R3", ("hold", "rollback", "main"): "R4",
         ("close", "commit", "previous"): "R5", ("close", "commit", "main"): "R6",
         ("close", "rollback", "previous"): "R7", ("close", "rollback", "main"): "R8"}
# 성공 감사 INSERT가 오류 없이 생략될 때 업무 행이 남는지. 3C는 보류만 바꿨다.
IMPACT = {"ledger_entry": "SAVED", "ledger_handoff": "SAVED", "ledger_result": "SAVED", "lab_entry": "SAVED",
          "lab_result": "SAVED", "lab_critical_mark": "SAVED", "lab_critical_report": "SAVED", "lab_check": "SAVED",
          "task_close": "SAVED", "lab_hold": "CANCELLED"}


def ref(tail):
    return "TEST-LAB-3C" + tail


def client(host):
    return httpx.Client(base_url=f"http://{host}:8000", headers={"Host": "127.0.0.1"}, trust_env=False, timeout=30)


class Database:
    def __init__(self):
        def engine(user, variable, **options):
            return create_engine("postgresql+psycopg://", hide_parameters=True, connect_args=dict(
                user=user, password=os.environ[variable], **options))

        self.owner = create_engine("postgresql+psycopg://", hide_parameters=True)
        self.app = engine("nexus_app", "CORIOPS_APP_PASSWORD")
        self.reader = engine("nexus_backup", "CORIOPS_BACKUP_PASSWORD", options="-c default_transaction_read_only=on")

    def read(self, sql, *parameters):
        with self.reader.connect() as db:
            return db.exec_driver_sql(sql, parameters or None).all()

    def tables(self, engine=None):
        with (engine or self.reader).connect() as db:
            names = db.exec_driver_sql("""SELECT tablename FROM pg_tables WHERE schemaname='public'
                AND tablename <> 'alembic_version' ORDER BY 1""").scalars().all()
            return {t: db.exec_driver_sql(f"SELECT to_jsonb(t) FROM public.{t} t").scalars().all() for t in names}

    def business(self):
        # 세션의 마지막 사용 시각 외에는 업무·폼·감사 전체 행이 같아야 한다.
        return summary({name: rows for name, rows in self.tables().items() if name != "auth_sessions"})


def summary(tables, columns=None):
    """행 값은 밖으로 내보내지 않고 표마다 건수와 요약값만 비교한다."""
    result = {}
    for name in columns or tables:
        rows = tables[name]
        if columns:
            rows = [{key: row[key] for key in columns[name]} for row in rows]
        lines = sorted(json.dumps(row, sort_keys=True, ensure_ascii=False) for row in rows)
        result[name] = [len(lines), hashlib.sha256("\n".join(lines).encode()).hexdigest()]
    return result


CATALOG = """
    SELECT 'trigger', tgname::text, tgrelid::regclass::text FROM pg_trigger WHERE NOT tgisinternal
    UNION ALL SELECT 'function', proname::text, pg_get_userbyid(proowner)::text FROM pg_proc
        WHERE pronamespace='public'::regnamespace
    UNION ALL SELECT 'constraint', conrelid::regclass||' '||conname, pg_get_constraintdef(oid) FROM pg_constraint
        WHERE connamespace='public'::regnamespace
    UNION ALL SELECT 'index', indexname::text, indexdef FROM pg_indexes WHERE schemaname='public'
    UNION ALL SELECT 'column', table_name||'.'||column_name, data_type||' '||is_nullable||' '||coalesce(column_default,'')
        FROM information_schema.columns WHERE table_schema='public'
    UNION ALL SELECT 'owner', tablename::text, tableowner::text FROM pg_tables WHERE schemaname='public'
    UNION ALL SELECT 'enabled', tgname::text, tgenabled::text FROM pg_trigger WHERE NOT tgisinternal AND tgenabled <> 'O'
    UNION ALL SELECT 'grant', table_name||' '||grantee, string_agg(privilege_type::text, ',' ORDER BY privilege_type::text)
        FROM information_schema.role_table_grants WHERE table_schema='public' AND grantee LIKE 'nexus%%' GROUP BY 2
    ORDER BY 1, 2, 3
"""


def state(data, context):
    with data.reader.connect() as db:
        assert db.exec_driver_sql("SELECT current_user, current_setting('transaction_read_only')").one() == (
            "nexus_backup", "on")
        versions = db.exec_driver_sql("SELECT version_num FROM alembic_version ORDER BY 1").scalars().all()
        catalog = [list(row) for row in db.exec_driver_sql(CATALOG)]
    tables = data.tables()
    assert AccessLogger(data.reader).verify()["ok"]
    return dict(versions=versions, rows=summary(tables), catalog=catalog,
                original=summary(tables, context["columns"]) if "columns" in context else None)


def staff(engine):
    account = AuthService(engine)
    auth.make_staff(account, ADMIN, ["ADMIN"])
    auth.make_staff(account, NURSE, ["NURSE"])


def receipt(data, browser, tail, chart, *, critical=False, main=False, order=True):
    """각 버전의 실제 화면 요청으로 접수·결과·검토까지 마친다. main에는 원의뢰·버전·검토 확정이 없다."""
    key = uuid4()
    MARKERS.extend((chart, ref(tail)))
    if order:
        auth.source_order(data.owner, key, ref(tail), chart=chart)
    token = auth.csrf(browser)
    extra = dict(request_id="-") if main else dict(report_ref=ref(tail))
    assert auth.lab_intake(browser, token, repeat=True, intake_id=str(key), chart_no=chart, **extra).status_code == 303
    assert auth.lab_result(browser, token, key, report_ref=ref(tail)).status_code == 303
    if critical or not main:
        choice = {"critical_items": ["AST"]} if critical else {"no_critical": "1"}
        assert intake.send(browser, f"/lab/cases/{key}/mark-critical", dict(version=2, **choice)).status_code == 303
    return str(key)


def hold(browser, key, version=3, reason="CORRECTION"):
    return intake.send(browser, f"/lab/cases/{key}/hold", dict(version=version, reason=reason, confirmed="1"))


def check(browser, key, version=3):
    return intake.send(browser, f"/lab/cases/{key}/check", dict(version=version))


def seed_fresh(data, _):
    """#35의 실제 서버로 넣는 기존 자료. 회차를 적지 않던 보류 감사를 포함한다."""
    staff(data.app)
    with client("previous-fresh") as a:
        sign_in(a, ADMIN)
        for kind, chart in (("STOOL", "T-3C61"), ("BIOPSY", "T-3C62"), ("CLO", "T-3C63")):
            MARKERS.append(chart)
            assert intake.send(a, intake.REGISTER, intake.intake(a, kind, chart)).status_code == 303
        assert a.get("/dashboard").status_code == 200
        close_task(data, a, NOTES[0])
        keys = {tail: receipt(data, a, tail, LEDGER["fresh"][tail][0], critical=tail == "S4")
                for tail in ("S1", "S2", "S3", "S4")}
        assert hold(a, keys["S1"]).status_code == 303
        assert check(a, keys["S3"]).status_code == 303 and hold(a, keys["S3"], 4, "LATE_REPLY").status_code == 303
        assert hold(a, keys["S4"]).status_code == 303
        path = "/corrections/lab/" + keys["S4"]
        assert intake.send(a, path, corrections.form(a, path, reason="HOLD", evidence="REPORT")).status_code == 303
    assert data.read("SELECT count(*) FROM access_logs WHERE target_type='lab_hold' AND outcome='OK'") == [(3,)]
    return dict(keys=keys, rows=summary(data.tables()))


def seed_legacy(data, _):
    """main의 실제 서버와 0005 구조. 보류·검토·원의뢰가 아직 없다."""
    with data.owner.connect() as db:
        assert db.exec_driver_sql("SELECT version_num FROM alembic_version").scalars().all() == ["0005_lab_cases"]
    staff(data.owner)
    with client("main-legacy") as a:
        sign_in(a, ADMIN)
        keys = {tail: receipt(data, a, tail, LEDGER["legacy"][tail][0], critical=tail == "L1", main=True, order=False)
                for tail in ("L1", "L2", "L3")}
        assert intake.send(a, f"/lab/cases/{keys['L1']}/report-critical", {}).status_code == 303
        assert check(a, keys["L1"]).status_code == 303
    tables = data.tables(data.owner)
    columns = {name: sorted(rows[0]) for name, rows in tables.items() if rows}
    return dict(keys=keys, columns=columns, original=summary(tables, columns))


def close_task(data, browser, note):
    tasks = data.read("SELECT id FROM tasks WHERE assignee_role='ADMIN' AND status='OPEN' ORDER BY id")
    result = intake.send(browser, f"/tasks/{tasks[0][0]}/close", dict(status="DONE", note=note))
    assert result.status_code == 303
    assert data.read("SELECT count(*) FROM tasks WHERE status='DONE' AND resolution_note=%s", note) == [(1,)]
    return result


def guard(data, context):
    keys, name = context["keys"], os.environ["PGHOST"].removeprefix("db-")
    before = data.read("SELECT to_jsonb(l) FROM access_logs l ORDER BY sequence_no")
    ledger = LEDGER[name]
    with client("now-" + name) as now, client("now-" + name) as nurse, \
            client("bypass-previous-" + name) as previous, client("bypass-main-" + name) as main:
        apps = dict(now=now, previous=previous, main=main)
        for browser in apps.values():
            sign_in(browser, ADMIN)
        sign_in(nurse, NURSE)

        def refused(invoke, status=409):
            saved = data.business()
            assert invoke().status_code == status
            assert data.business() == saved

        def make(tail, app="now", **options):
            keys[tail] = receipt(data, apps[app], tail, ledger[tail][0], main=app == "main", **options)
            return keys[tail]

        # 세 버전의 정상 접수·결과·종결은 그대로다.
        for tail, app in (("N1", "now"), ("N2", "previous"), ("N3", "main")):
            make(tail, app)
            assert check(apps[app], keys[tail]).status_code == 303
        # 같은 차트의 세 회차: 두 건만 보류하고 나머지는 구버전 앱으로 정상 종결한다.
        for tail in ("A1", "A2", "A3"):
            make(tail)
        assert hold(now, keys["A1"]).status_code == 303
        assert hold(now, keys["A2"], reason="REVIEW_UNKNOWN").status_code == 303
        assert hold(previous, make("Q1")).status_code == 303
        for browser in apps.values():
            for tail in ("A1", "A2", "Q1"):
                refused(lambda: check(browser, keys[tail], 4))
        assert check(main, keys["A3"]).status_code == 303
        refused(lambda: hold(now, keys["A1"], 4))

        if name == "fresh":
            existing_receipts(now, previous, main, keys, refused)
        else:
            assert hold(now, keys["L2"], 2).status_code == 303
            assert hold(now, keys["L1"], data.read("SELECT version FROM lab_cases WHERE id=%s", keys["L1"])[0][0],
                        "LATE_REPLY").status_code == 303
            for browser in apps.values():
                refused(lambda: check(browser, keys["L2"], 3))
            assert check(main, keys["L3"]).status_code == 303
        direct_sql(data, keys)
        for (leader, outcome, app), tail in RACES.items():
            race(data, now, apps[app], make(tail), leader, outcome, nowait=(leader, app) == ("hold", "previous"))
        make("F1")
        for table, action, when in (
                ("access_logs", "RETURN NULL;", "WHEN (NEW.target_type='lab_hold')"),
                ("access_logs", "NEW.outcome := 'OK'; RETURN NEW;", "WHEN (NEW.target_type='lab_hold')"),
                ("lab_holds", "RETURN NULL;", "")):
            saved = data.business()
            with auth.insert_fault(data.owner, table, action, when):
                inspect_error(hold(now, keys["F1"]), "PLACE_HOLD", "-")
            assert data.business() == saved
        assert hold(now, keys["F1"]).status_code == 303
        impact = audit_omissions(data, now, make, keys) if name == "fresh" else None
        permissions(data, now, nurse, keys, name)

        # 별도 읽기 계정의 SQL과 사전 기대 원장을 회차별로 대조한다.
        links = data.read(HOLD_AUDIT_SQL)
        by_hold = {key: link for link, key in links if link != "UNLINKED"}
        rows = data.read("""SELECT l.report_ref, l.id::text, p.chart_no, l.checked_at IS NOT NULL, h.reason, h.id
            FROM lab_cases l JOIN patients p ON p.id=l.patient_id LEFT JOIN lab_holds h ON h.case_id=l.id""")
        assert len(rows) == len(ledger) and {row[0]: row[1] for row in rows} == {
            ref(tail): key for tail, key in keys.items()}
        assert {row[0]: (*row[2:5], by_hold.get(row[5])) for row in rows} == {
            ref(tail): wanted for tail, wanted in ledger.items()}
        expected = [wanted[3] for wanted in ledger.values() if wanted[3]]
        # 회차를 적지 않은 감사는 건수만 맞춰 보고 어느 회차에도 잇지 않는다.
        count = {link: sum(row[0] == link for row in links) for link in ("EXACT", "HOLD_ONLY", "UNLINKED")}
        assert len(links) == sum(count.values()) and count == {
            "EXACT": expected.count("EXACT"), "HOLD_ONLY": expected.count("HOLD_ONLY"),
            "UNLINKED": expected.count("HOLD_ONLY")}
        # 목록 감사는 환자마다 한 행, 보류는 회차마다 한 행이다.
        held = [wanted[0] for wanted in ledger.values() if wanted[2]]
        listed = "SELECT count(*), count(DISTINCT subject_ref) FROM access_logs WHERE target_type='lab_list'"
        (first, _), = data.read(listed)
        page = now.get("/lab?stage=HELD")
        assert page.status_code == 200 and data.read(listed)[0][0] - first == len(set(held))
        assert data.read("SELECT count(*), count(DISTINCT l.patient_id) FROM lab_holds h JOIN lab_cases l "
                         "ON l.id=h.case_id") == [(len(held), len(set(held)))]
    after = data.read("SELECT to_jsonb(l) FROM access_logs l ORDER BY sequence_no")
    assert after[:len(before)] == before and AccessLogger(data.reader).verify()["ok"]
    result = dict(receipts=len(ledger), holds=len(held), held_patients=len(set(held)), links=count, races=len(RACES))
    if impact:
        result["audit_omitted"] = impact
    # main은 보류를 모른다. DB가 직접 거부한 횟수 = main의 보류 회차 종결 시도 + 앱 계정의 직접 SQL 두 번.
    result["database_refusals"] = {"fresh": 5, "legacy": 4}[name] + 2
    return dict(summary=result, errors=ERRORS, markers=[*MARKERS, *keys.values()])


def existing_receipts(now, previous, main, keys, refused):
    """#35에서 넘어온 회차. 위급 보고는 보류·정정 미결과 함께 진행되고 종결만 막힌다."""
    for browser in (now, previous, main):
        refused(lambda: check(browser, keys["S1"], 4))
    assert check(now, keys["S2"]).status_code == 303
    assert intake.send(now, f"/lab/cases/{keys['S4']}/report-critical",
                       dict(version=5, reported_items=["AST"])).status_code == 303
    for browser in (now, previous, main):
        refused(lambda: check(browser, keys["S4"], 6))
    page = now.get("/lab?selected_id=" + keys["S4"])
    assert page.status_code == 200 and "정정" in page.text and "보류" in page.text


def direct_sql(data, keys):
    """앱을 거치지 않은 비소유 앱 계정의 정상 쓰기."""
    with data.app.connect() as db:
        assert db.exec_driver_sql("""SELECT current_user, (SELECT count(*) FROM pg_tables
            WHERE schemaname='public' AND tableowner=current_user)""").all() == [("nexus_app", 0)]
    saved = data.business()
    for sql, parameters, code in (
            (CLOSE, (keys["A1"],), "23514"), (CLOSE, (keys["Q1"],), "23514"),
            ("ALTER TABLE lab_cases DISABLE TRIGGER lab_cases_held_no_close", None, "42501"),
            ("DROP TRIGGER lab_holds_lock_case ON lab_holds", None, "42501"),
            ("SET session_replication_role = replica", None, "42501"),
            ("DELETE FROM lab_holds", None, "42501"), ("UPDATE lab_holds SET reason=reason", None, "42501")):
        try:
            with data.app.begin() as db:
                db.exec_driver_sql(sql, parameters)
        except DBAPIError as error:
            assert error.orig.sqlstate == code
            if code == "23514":
                assert error.orig.diag.message_primary == "LAB_CASE_HELD" and error.orig.diag.message_detail is None
        else:
            raise AssertionError
    with data.app.connect() as db, db.begin() as transaction:
        assert db.exec_driver_sql("UPDATE lab_cases SET updated_at=updated_at WHERE id=%s", (keys["A1"],)).rowcount == 1
        transaction.rollback()
    assert data.business() == saved


@contextmanager
def delayed_commit(data, table, event, when, outcome):
    """앞선 앱의 COMMIT만 붙잡는다. 앱의 잠금과 저장 순서는 바꾸지 않는다."""
    with data.owner.begin() as db:
        db.exec_driver_sql(f"""CREATE FUNCTION probe_wait() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN
            PERFORM pg_advisory_xact_lock({GATE});
            IF TG_ARGV[0] = 'rollback' THEN RAISE EXCEPTION 'PROBE_FAILURE'; END IF; RETURN NULL; END; $$""")
        db.exec_driver_sql(f"CREATE CONSTRAINT TRIGGER probe_wait AFTER {event} ON {table} DEFERRABLE INITIALLY DEFERRED "
                           f"FOR EACH ROW {when} EXECUTE FUNCTION probe_wait('{outcome}')")
    try:
        yield
    finally:
        with data.owner.begin() as db:
            db.exec_driver_sql(f"DROP TRIGGER probe_wait ON {table}")
            db.exec_driver_sql("DROP FUNCTION probe_wait()")


def race(data, now, closer, key, leader, outcome, *, nowait):
    """main의 종결과 보류 등록은 앞선 COMMIT을 기다린다. #35부터의 종결은 기다리지 않고 바로 409로 멈춘다."""
    fault = (("lab_holds", "INSERT", "") if leader == "hold" else
             ("lab_cases", "UPDATE", "WHEN (OLD.checked_at IS DISTINCT FROM NEW.checked_at)"))
    calls = dict(hold=lambda: hold(now, key), close=lambda: check(closer, key))
    follower = "close" if leader == "hold" else "hold"
    with delayed_commit(data, *fault, outcome), ThreadPoolExecutor(2) as pool, \
            data.owner.connect() as gate, data.owner.connect() as watch:
        with gate.begin():
            gate.exec_driver_sql(f"SELECT pg_advisory_xact_lock({GATE})")
            jobs = {}
            for number, role in enumerate((leader, follower), 1):
                jobs[role] = pool.submit(calls[role])
                if nowait and role == follower:
                    assert jobs[role].result(timeout=10).status_code == 409
                    break
                deadline = time.monotonic() + 10
                while watch.exec_driver_sql("""SELECT count(*) FROM pg_stat_activity
                        WHERE usename='nexus_app' AND wait_event_type='Lock'""").scalar_one() != number:
                    assert not jobs[role].done() and time.monotonic() < deadline
                    time.sleep(0.01)
                watch.rollback()
        results = {role: job.result(timeout=20) for role, job in jobs.items()}
    if outcome == "commit":
        assert (results[leader].status_code, results[follower].status_code) == (303, 409)
    else:
        assert (results[leader].status_code, results[follower].status_code) == (500, 409 if nowait else 303)
        if leader == "hold":
            inspect_error(results["hold"], "PLACE_HOLD")
        if nowait:  # 자동 재전송은 없다. 다시 조회한 직원의 새 요청만 종결된다.
            assert check(closer, key).status_code == 303
    assert data.read("""SELECT l.checked_at IS NOT NULL, EXISTS(SELECT FROM lab_holds WHERE case_id=l.id)
        FROM lab_cases l WHERE id=%s""", key) == [((leader == "close") == (outcome == "commit"),
                                                  (leader == "hold") == (outcome == "commit"))]


def audit_omissions(data, a, make, keys):
    """영향 평가. 성공 감사 INSERT만 오류 없이 생략시키고 업무 행이 남는지 센다."""
    MARKERS.extend(("T-3C64", "T9703C62"))
    exam, = data.read("SELECT e.id FROM exams e JOIN patients p ON p.id=e.patient_id WHERE p.chart_no='T-3C62'")[0]
    found = {}

    def omitted(target, invoke, saved):
        count = "SELECT count(*) FROM access_logs WHERE target_type=%s"
        before, stored = data.read(count, target), data.read(saved)
        with auth.insert_fault(data.owner, "access_logs", "RETURN NULL;", f"WHEN (NEW.target_type='{target}')"):
            status = invoke().status_code
        assert data.read(count, target) == before
        found[target] = "SAVED" if data.read(saved) != stored else "CANCELLED"
        assert status == (303 if found[target] == "SAVED" else 500)

    handoff = intake.handoff(a)
    omitted("ledger_handoff", lambda: intake.send(a, intake.HANDOFF, handoff), "SELECT count(*) FROM ledger_handoffs")
    omitted("ledger_result", lambda: intake.send(a, f"/ledger/cases/{exam}/receive", dict(
        report_ref="T9703C62", result_notation="H#1", site_summary="합성 위치")),
        "SELECT count(*) FROM exams WHERE report_ref IS NOT NULL")
    entry = intake.intake(a, "STOOL", "T-3C64")
    omitted("ledger_entry", lambda: intake.send(a, intake.REGISTER, entry), "SELECT count(*) FROM exams")
    omitted("task_close", lambda: close_task(data, a, NOTES[1]), "SELECT count(*) FROM tasks WHERE status='DONE'")

    key, token, chart = uuid4(), auth.csrf(a), LEDGER["fresh"]["G1"][0]
    MARKERS.extend((chart, ref("G1")))
    auth.source_order(data.owner, key, ref("G1"), chart=chart)
    fields = dict(intake_id=str(key), report_ref=ref("G1"), chart_no=chart, **auth.request_fields(a, "/lab/cases"))
    omitted("lab_entry", lambda: auth.lab_intake(a, token, **fields), "SELECT count(*) FROM lab_cases")
    keys["G1"], path, version = str(key), f"/lab/cases/{key}/", f"SELECT version FROM lab_cases WHERE id='{key}'"
    omitted("lab_result", lambda: auth.lab_result(a, token, key, report_ref=ref("G1")), version)
    omitted("lab_critical_mark", lambda: intake.send(a, path + "mark-critical", dict(
        version=2, critical_items=["AST"])), version)
    omitted("lab_critical_report", lambda: intake.send(a, path + "report-critical", dict(
        version=3, reported_items=["AST"])), version)
    saved = len(ERRORS)
    held = []
    omitted("lab_hold", lambda: held.append(hold(a, key, 4)) or held[0], version)
    inspect_error(held[0], "PLACE_HOLD", "-")
    assert len(ERRORS) == saved + 1
    omitted("lab_check", lambda: check(a, key, 4), version)
    assert found == IMPACT
    return found


def permissions(data, now, nurse, keys, name):
    saved = data.business()
    for path, form in (("hold", dict(version=3, reason="CORRECTION", confirmed="1")), ("check", dict(version=3))):
        assert intake.send(nurse, f"/lab/cases/{keys['A1']}/{path}", form).status_code == 403
    after = data.business()
    assert [t for t in saved if saved[t] != after[t]] == ["access_logs"]  # 거부 기록만 남는다.
    if name == "fresh":  # A42: 처리 사유 원문은 DB에만 있고 두 역할의 목록 어디에도 없다.
        for browser in (now, nurse):
            page = browser.get("/tasks?bucket=done&scope=all")
            assert page.status_code == 200 and "G23-" not in page.text
        assert data.read("SELECT count(*) FROM tasks WHERE resolution_note LIKE 'G23-%%'") == [(2,)]
    page = now.get("/ledger/excel")
    assert page.status_code == 200 and "저장용 가져오기 중지" in page.text
    assert excel.upload(now).status_code == 403
    with client("now-" + name) as other:  # 3B 로그인 실패 안내
        failed = auth.login(other, ADMIN, "틀린-비밀번호-0000")
        assert failed.status_code in (400, 401) and not other.cookies and ADMIN not in failed.headers.get("location", "")


def rollback(data, context):
    keys = context["keys"]
    with client("previous-restored") as a:
        sign_in(a, ADMIN)
        saved = data.business()
        assert check(a, keys["S1"], 4).status_code == 409 and data.business() == saved
        assert check(a, keys["S2"]).status_code == 303
    assert data.read("SELECT count(*) FROM lab_cases WHERE checked_at IS NOT NULL") == [(2,)]
    assert AccessLogger(data.reader).verify()["ok"]
    return {}


def damage(data, _):
    """한 번에 하나만 확정해 망가뜨리고, 별도 프로세스가 멈춘 뒤 DB 전체가 그대로인지 보고 되돌린다."""
    append = "EXECUTE FUNCTION coriops_append_only()"
    forms = (
        ("ALTER TABLE form_events DISABLE TRIGGER form_events_no_update",
         "ALTER TABLE form_events ENABLE TRIGGER form_events_no_update", "FORM_EVENTS_TRIGGER_DISABLED"),
        ("DROP TRIGGER form_events_no_truncate ON form_events",
         f"CREATE TRIGGER form_events_no_truncate BEFORE TRUNCATE ON form_events FOR EACH STATEMENT {append}",
         "FORM_EVENTS_TRIGGER_MISSING"),
        ("ALTER TABLE form_events DROP CONSTRAINT uq_form_phase",
         "ALTER TABLE form_events ADD CONSTRAINT uq_form_phase UNIQUE (request_id, phase)", "FORM_EVENTS_UNIQUE_MISSING"),
        ("INSERT INTO alembic_version VALUES ('0009_form_events')",
         "DELETE FROM alembic_version WHERE version_num='0009_form_events'", "MULTIPLE_MIGRATION_VERSIONS"))
    holds = (("ALTER TABLE lab_cases DISABLE TRIGGER lab_cases_held_no_close",
              "ALTER TABLE lab_cases ENABLE TRIGGER lab_cases_held_no_close", "LAB_HOLD_TRIGGER_DISABLED"),)
    environment = {**os.environ, "PGUSER": "nexus_app", "PGPASSWORD": os.environ["CORIOPS_APP_PASSWORD"]}

    def run(module, env=None):
        return subprocess.run([sys.executable, "-m", module], env=env, text=True, capture_output=True, timeout=30)

    def stops(cases, attempts):
        for ddl, repair, code in cases:
            with data.owner.begin() as db:
                db.exec_driver_sql(ddl)
            saved = state(data, {})
            for module, env in attempts:
                stopped = run(module, env)
                expected = f"DB_PREPARATION_FAILED ({code})" if env is None else code
                assert stopped.returncode == 1 and stopped.stderr.strip().splitlines()[-1] == expected
                assert "Traceback" not in stopped.stderr
            assert state(data, {}) == saved
            with data.owner.begin() as db:
                db.exec_driver_sql(repair)

    intact = state(data, {})
    stops(forms, [("scripts.prepare_db", None)])
    assert state(data, {}) == intact
    assert run("scripts.prepare_db").returncode == 0
    upgraded = state(data, {})
    assert upgraded["versions"] == ["0011_lab_hold_guard"] and upgraded["rows"] == intact["rows"]
    stops(forms + holds, [("scripts.prepare_db", None), ("app.ledger_server", environment)])
    assert state(data, {}) == upgraded
    return dict(codes=[case[2] for case in forms + holds])


MODES = {"seed-fresh": seed_fresh, "seed-legacy": seed_legacy, "state": state, "guard": guard,
         "rollback": rollback, "damage": damage}


def main(mode):
    if (not re.fullmatch("nx-hold-[a-f0-9]{12}", os.getenv("SYNTHETIC_PROBE", ""))
            or os.getenv("PGHOST") not in ("db-fresh", "db-legacy", "db-restored")
            or [os.getenv(k) for k in ("PGDATABASE", "PGUSER")] != ["rehearsal", "rehearsal"]):
        raise RuntimeError("SYNTHETIC_STACK_REQUIRED")
    data = Database()
    with data.owner.connect() as db:
        assert db.exec_driver_sql("SELECT current_setting('server_version_num')::int/10000").scalar_one() == 16
    context = json.loads(os.getenv("PROBE_CONTEXT", "{}"))
    print(json.dumps(MODES[mode](data, context), default=lambda v: str(v) if isinstance(v, UUID) else repr(v)))


if __name__ == "__main__":
    try:
        main(sys.argv[1])
    except Exception as error:
        # 합성 자료라도 예외 원문은 옮기지 않는다.
        places = [f"{f.name}:{f.lineno}" for f in traceback.extract_tb(error.__traceback__)
                  if "/scripts/" in f.filename or "/tests/" in f.filename]
        print("HOLD_PROBE_FAILED", type(error).__name__, *places, file=sys.stderr)
        raise SystemExit(1) from None
