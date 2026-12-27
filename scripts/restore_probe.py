"""restore_rehearsal의 별도 합성 클라이언트. 기대값은 restore_cases의 사전 원장이며 응답이나 조회 결과에서 만들지 않는다.

문맥은 표준입력으로만 받는다. 오류에는 종류와 위치만, 결과에는 상태·건수·요약값만 남긴다.
"""

from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from datetime import datetime, timedelta, timezone
import json
import os
import re
import signal
import socket
import subprocess
import sys
import time
import traceback
from uuid import uuid4

import httpx
from sqlalchemy import create_engine, text
from sqlalchemy.exc import DBAPIError, OperationalError
from sqlalchemy.pool import NullPool

from app.kernel.access_log import AccessLogger
from app.kernel.auth import AuthService, csrf_for
from app.kernel.database import transaction
from scripts import restore_cases as cases
from scripts.hold_probe import check, client, hold, summary
from scripts.privacy_probe import sign_in
from scripts.restore_reconcile import HELD, read_copy
import test_auth_access_log as auth
import test_corrections as corrections
import test_intake_handoff as intake


DAY, EXAM_KINDS = "2026-11-05", ["일반검진6종"]
OFFICER, STAFF = "restoreadmin", ("leaver", "mover", "logout")


def engine(user=None, variable=None):
    options = dict(user=user, password=os.environ[variable]) if user else {}
    return create_engine("postgresql+psycopg://", hide_parameters=True, poolclass=NullPool, connect_args=options)


def now():
    return datetime.now(timezone.utc).isoformat()


def ref(tail):
    return "TEST-LAB-4A" + tail


def browser_for(host, cookie=None):
    browser = client(host)
    if cookie:
        browser.headers["Cookie"] = cookie
    return browser


# ---------- 전체 상태. 관리자와 읽기 계정이 같은 결과를 얻도록 카탈로그의 ACL 원문을 읽는다.

CATALOG = """
    SELECT 'table', relname::text, pg_get_userbyid(relowner)::text || ' ' || coalesce(relacl::text, '') FROM pg_class
        WHERE relnamespace='public'::regnamespace AND relkind IN ('r','S','v','i')
    UNION ALL SELECT 'function', p.oid::regprocedure::text, pg_get_userbyid(proowner)::text || ' ' || coalesce(proacl::text, '')
        || ' ' || md5(prosrc) FROM pg_proc p WHERE pronamespace='public'::regnamespace
    UNION ALL SELECT 'trigger', tgrelid::regclass || ' ' || tgname, tgenabled::text || ' ' || pg_get_triggerdef(oid)
        FROM pg_trigger WHERE NOT tgisinternal
    UNION ALL SELECT 'constraint', conrelid::regclass || ' ' || conname, pg_get_constraintdef(oid) FROM pg_constraint
        WHERE connamespace='public'::regnamespace
    UNION ALL SELECT 'column', table_name || '.' || column_name, data_type || ' ' || is_nullable || ' ' || coalesce(column_default, '')
        FROM information_schema.columns WHERE table_schema='public'
    UNION ALL SELECT 'schema', nspname::text, coalesce(nspacl::text, '') FROM pg_namespace WHERE nspname !~ '^pg_(toast|temp)'
    UNION ALL SELECT 'database', datname::text, pg_get_userbyid(datdba)::text || ' ' || coalesce(datacl::text, '') FROM pg_database
    UNION ALL SELECT 'role', rolname::text, concat_ws(' ', rolsuper, rolcanlogin, rolcreatedb, rolcreaterole, rolbypassrls,
        rolreplication, rolconnlimit) FROM pg_roles
    UNION ALL SELECT 'member', roleid::regrole::text, member::regrole::text FROM pg_auth_members
    UNION ALL SELECT 'setting', coalesce(d.datname, '')::text || ' ' || s.setrole::text, s.setconfig::text
        FROM pg_db_role_setting s LEFT JOIN pg_database d ON d.oid=s.setdatabase
    ORDER BY 1, 2, 3
"""


def state(_=None, source=None):
    with (source or engine()).connect() as db:
        db.exec_driver_sql("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
        names = db.scalars(text("SELECT tablename FROM pg_tables WHERE schemaname='public' ORDER BY 1")).all()
        tables = {name: db.scalars(text(f"SELECT to_jsonb(t) FROM public.{name} t")).all() for name in names}
        catalog = [list(row) for row in db.exec_driver_sql(CATALOG)]
        rules = []
        if db.scalar(text("SELECT has_function_privilege('pg_hba_file_rules()', 'EXECUTE')")):
            rules = [str(row) for row in db.exec_driver_sql(
                "SELECT type, database, user_name, address, auth_method, error FROM pg_hba_file_rules")]
        tail = db.exec_driver_sql("SELECT sequence_no, hash FROM access_logs ORDER BY 1 DESC LIMIT 1").one()
    return dict(rows=summary(tables), catalog=catalog, rules=rules, tail=list(tail),
                version=tables["alembic_version"][0]["version_num"])


def business(source=None):
    """세션의 마지막 사용 시각 외의 전체 행."""
    return {name: value for name, value in state(source=source)["rows"].items() if name != "auth_sessions"}


def refused(status, invoke, source=None):
    saved = business(source)
    result = invoke()
    assert result.status_code == status
    assert business(source) == saved
    return result


# ---------- 원본 만들기. #35의 실제 서버에 HTTP로 넣는다.

def new_intake(browser, tail, chart, key, **changes):
    data = dict(intake_id=str(key), chart_no=chart, report_ref=ref(tail), **auth.request_fields(browser, "/lab/cases"))
    data.update(changes)
    return auth.lab_intake(browser, auth.csrf(browser), repeat=True, **data)


def result(browser, tail, key):
    return auth.lab_result(browser, auth.csrf(browser), key, report_ref=ref(tail), item_name=["AST", "Hb"],
                           item_value=["52", "8"], item_flag=["H", "L"])


def mark(browser, key, version, *items):
    choice = {"critical_items": list(items)} if items else {"no_critical": "1"}
    return intake.send(browser, f"/lab/cases/{key}/mark-critical", dict(version=version, **choice))


def report(browser, key, version, *items):
    return intake.send(browser, f"/lab/cases/{key}/report-critical", dict(version=version, reported_items=list(items)))


def correct(browser, key):
    path = f"/corrections/lab/{key}"
    return intake.send(browser, path, corrections.form(browser, path, reason="INTAKE", evidence="REGISTER"))


def saved(response):
    assert response.status_code == 303
    return response


def receipt(owner, browser, tail, context, *, order=True):
    chart = cases.RECEIPTS[tail][0]
    key = context["keys"].setdefault(tail, str(uuid4()))
    if order:
        auth.source_order(owner, key, ref(tail), chart=chart)
    saved(new_intake(browser, tail, chart, key))
    context["at"][tail] = now()
    if tail in ("P9", "PA"):
        return key
    saved(result(browser, tail, key))
    critical = ["AST"] if tail in ("P4", "P5", "P7", "K1") else []
    saved(mark(browser, key, 2, *critical))
    return key


def stop(browser, tail, context, version=3, reason="CORRECTION"):
    saved(hold(browser, context["keys"][tail], version, reason))
    context["stops"][tail] = [now(), reason]


def interrupted(owner, browser, key, version):
    """재검토 시작은 커밋되고 확정만 실패한다."""
    with auth.insert_fault(owner, "access_logs", "RAISE EXCEPTION 'PROBE_FAILURE';", "WHEN (NEW.target_type='lab_critical_mark')"):
        assert mark(browser, key, version, "AST", "Hb").status_code == 500


def seed(_):
    owner = engine()
    account = AuthService(engine("nexus_app", "CORIOPS_APP_PASSWORD"))
    context = dict(keys={}, at={}, stops={}, opened_at=now(), cookies={}, staff={})
    context["staff"][OFFICER] = str(auth.make_staff(account, OFFICER, ["ADMIN", "PRIVACY_OFFICER"]))
    for name in STAFF:
        context["staff"][name] = str(auth.make_staff(account, name, ["NURSE"]))
        with client("app-pr35-source") as browser:
            sign_in(browser, name)
            context["cookies"][name] = browser.headers["Cookie"]
    with client("app-pr35-source") as a:
        sign_in(a, OFFICER)
        context["cookies"][OFFICER] = a.headers["Cookie"]
        for tail, (kind, chart) in cases.EXAMS.items():
            location = saved(intake.send(a, intake.REGISTER, intake.intake(a, kind, chart))).headers["location"]
            context["keys"][tail] = re.search("selected_id=([0-9a-f-]{36})", location)[1]
            context["at"][tail] = now()
        assert a.get("/dashboard").status_code == 200  # 할 일을 만든다.
        for tail, (_, before, _) in cases.RECEIPTS.items():
            if before is not None:
                receipt(owner, a, tail, context)
        keys = context["keys"]
        saved(check(a, keys["P3"]))
        for tail, reason in (("P2", "CORRECTION"), ("P4", "CORRECTION"), ("P6", "REVIEW_UNKNOWN"), ("P7", "CORRECTION")):
            stop(a, tail, context, reason=reason)
        for tail in ("P6", "P7", "P8"):
            saved(correct(a, keys[tail]))
        saved(report(a, keys["P5"], 3, "AST"))
        interrupted(owner, a, keys["P5"], 4)
        interrupted(owner, a, keys["P7"], 5)
        # N1의 원의뢰는 복원점 전에 도착했지만 접수는 하지 않았다.
        keys["N1"] = str(uuid4())
        auth.source_order(owner, keys["N1"], ref("N1"), chart=cases.RECEIPTS["N1"][0])
    return context


def change_one(context):
    with browser_for("app-pr35-source", context["cookies"][OFFICER]) as a:
        stop(a, "R6", context)
    return context


def change_rest(context):
    owner, keys = engine(), context["keys"]
    with browser_for("app-pr35-source", context["cookies"][OFFICER]) as a:
        receipt(owner, a, "N1", context, order=False)
        receipt(owner, a, "N2", context)
        stop(a, "N2", context)
        saved(check(a, keys["C1"]))
        saved(report(a, keys["K1"], 3, "AST"))
        saved(correct(a, keys["V1"]))
        with owner.connect() as db:
            task = db.scalar(text("SELECT id FROM tasks WHERE assignee_role='ADMIN' AND status='OPEN' ORDER BY id LIMIT 1"))
        saved(intake.send(a, f"/tasks/{task}/close", dict(status="DONE", note="합성 처리")))
        for name, change, data in (("leaver", "active", dict(active="0")), ("mover", "roles", dict(roles=["ADMIN"]))):
            saved(intake.send(a, f"/admin/staff/{context['staff'][name]}/{change}", dict(data, reason="합성 시험")))
    with browser_for("app-pr35-source", context["cookies"]["logout"]) as other:
        saved(intake.send(other, "/logout", {}))
    return context


def capture(context):
    """쓰기를 멈춘 원본에서 읽기 계정으로 상태 기준표와 감사 순번을 얻고, 사전 원장과 먼저 대조한다."""
    outage = now()
    reader = engine("nexus_backup", "CORIOPS_BACKUP_PASSWORD")
    with transaction(reader) as db:
        db.exec_driver_sql("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
        found = read_copy(db)
    chain = AccessLogger(reader).verify()
    assert found["chain_ok"] and chain["ok"] and chain["count"] == found["sequence"]
    phase, names = context["phase"], {key: tail for tail, key in context["keys"].items()}
    wanted = {}
    for tail, (chart, before, after) in cases.RECEIPTS.items():
        expected = after if after and (phase == 2 or phase == 1 and tail == "R6") else before
        if expected:
            wanted[tail] = [chart, *expected]
    actual = {names[key]: [row["chart_no"], row["version"], row["closed"], row["hold"] and row["hold"][0],
                           row["unreported"], row["review"], (row["correction"] or [0])[0]]
              for key, row in found["receipts"].items() if row["kind"] == "LAB"}
    assert actual == wanted
    assert {names[key]: (row["kind"], row["chart_no"]) for key, row in found["receipts"].items()
            if row["kind"] != "LAB"} == cases.EXAMS
    return dict(outage=outage, at=now(), state=found, state_rows=state(source=reader),
                audit=dict(count=chain["count"], last_hash=chain["last"].hash))


def seed_legacy(_):
    """main의 실제 서버와 0005 구조."""
    context = dict(keys={}, cookies={})
    auth.make_staff(AuthService(engine()), OFFICER, ["ADMIN"])
    with client("app-main-source-legacy") as a:
        sign_in(a, OFFICER)
        context["cookies"][OFFICER] = a.headers["Cookie"]
        context["opened_at"], context["at"] = now(), {}
        for tail in ("L1", "L2", "L3", "L4"):
            legacy_intake(a, context, tail)
            saved(result(a, tail, context["keys"][tail]))
        saved(check(a, context["keys"]["L1"], 2))
    context["restored_at"] = now()
    return context


def legacy_intake(browser, context, tail):
    key = context["keys"][tail] = str(uuid4())
    saved(auth.lab_intake(browser, auth.csrf(browser), intake_id=key, chart_no=cases.LEGACY[tail], request_id="-",
                          report_ref="" if tail in cases.LEGACY_LOST else ref(tail)))
    context["at"][tail] = now()


def change_legacy(context):
    """복원점 뒤의 접수 세 건과, 앱이 적지 못해 수기로만 남긴 보류 두 건."""
    with client("app-main-source-legacy") as a:
        sign_in(a, OFFICER)
        for tail in cases.LEGACY_LOST:
            legacy_intake(a, context, tail)
    context["stops"] = {tail: now() for tail in cases.LEGACY_HELD}
    context["outage"] = now()
    with transaction(engine()) as db:
        context["state"] = read_copy(db)
        context["audit"] = dict(count=context["state"]["sequence"], last_hash=context["state"]["tail"])
    context["captured_at"] = now()
    return context


def legacy_evidence(context):
    keys = context["keys"]
    rows = {tail: dict(id=keys[tail], kind="LAB", chart_no=chart, date=DAY, exam_kinds=EXAM_KINDS,
                       report_ref="" if tail in cases.LEGACY_LOST else ref(tail)) for tail, chart in cases.LEGACY.items()}
    named = {tail: {} if tail == "L6" else dict(patient_name="테스트혈액") for tail in rows}
    return number(dict(
        orders=[row for tail, row in rows.items() if tail not in cases.LEGACY_NO_ORDER],
        intakes=[dict(row, **named[tail], at=context["at"][tail]) for tail, row in rows.items()],
        stops=[dict(id=keys[tail], reason="CORRECTION", at=at) for tail, at in context["stops"].items()],
        state=dict(context["state"], at=context["captured_at"]), audit=dict(context["audit"], at=context["captured_at"]),
        window=dict(register_opened_at=context["opened_at"], restored_at=context["restored_at"],
                    confirmed_at=context["outage"], outage_at=context["outage"], cutover_at=now(), final_sequence=0)))


# ---------- 봉인본. 이 컨테이너에는 관리자·앱 암호가 없다.

def sealed(context):
    reader = engine()
    table = "lab_cases"
    codes = {}
    for name, settings, sql in (
            ("default", (), f"UPDATE {table} SET version=version"),
            ("update", ("SET SESSION CHARACTERISTICS AS TRANSACTION READ WRITE",), f"UPDATE {table} SET version=version"),
            ("insert", ("SET SESSION CHARACTERISTICS AS TRANSACTION READ WRITE",), "INSERT INTO access_logs DEFAULT VALUES"),
            ("delete", ("SET default_transaction_read_only = off",), f"DELETE FROM {table}"),
            ("temporary", ("SET default_transaction_read_only = off",), "CREATE TEMP TABLE probe (id int)"),
            ("role", ("SET default_transaction_read_only = off",), "CREATE ROLE nexus_app LOGIN"),
            ("unseal", ("SET default_transaction_read_only = off",),
             "ALTER DATABASE coriops_restore_test RESET default_transaction_read_only")):
        with reader.connect() as db:
            for statement in settings:
                db.exec_driver_sql(statement)
            db.commit()
            try:
                db.exec_driver_sql(sql)
            except DBAPIError as error:
                codes[name] = error.orig.sqlstate
            else:
                raise AssertionError(name)
            db.rollback()
    # 읽기 전용 오류(25006)와 권한 오류(42501)를 구분한다. 설정을 풀어도 권한이 막아야 한다.
    assert codes.pop("default") == "25006" and set(codes.values()) == {"42501"}
    return codes


def tcp_refused(context):
    """암호가 맞는 관리자도 네트워크에서는 접속 규칙이 먼저 거부한다. 틀린 DB·없는 앱 계정도 같다."""
    causes = {}
    for name, options in (("admin", {}), ("app", dict(user="nexus_app", password=os.environ["CORIOPS_APP_PASSWORD"])),
                          ("reader-other-database", dict(user="nexus_backup", dbname="postgres",
                                                         password=os.environ["CORIOPS_BACKUP_PASSWORD"]))):
        try:
            create_engine("postgresql+psycopg://", poolclass=NullPool, connect_args=options).connect()
        except OperationalError as error:
            causes[name] = "pg_hba.conf rejects" in str(error)
    assert causes == {"admin": True, "app": True, "reader-other-database": True}
    return {}


def unreachable(context):
    """다른 망의 컨테이너에서는 이름도 풀리지 않고 주소로도 닿지 않는다."""
    for name in context["names"]:
        try:
            socket.getaddrinfo(name, 5432)
        except socket.gaierror:
            continue
        raise AssertionError
    for address in context["addresses"]:
        with socket.socket() as probe:
            probe.settimeout(2)
            assert probe.connect_ex((address, 5432)) != 0
    return {}


def default_is_not_enough(context):
    """기본 읽기 전용 설정만 남기면 관리 계정이 세션에서 풀고 쓴다. 모두 롤백한다."""
    with engine().connect() as db:
        try:
            db.exec_driver_sql("UPDATE lab_cases SET version=version")
        except DBAPIError as error:
            assert error.orig.sqlstate == "25006"
        else:
            raise AssertionError
        db.rollback()
        db.exec_driver_sql("SET default_transaction_read_only = off")
        db.commit()
        assert db.exec_driver_sql("UPDATE lab_cases SET version=version").rowcount > 0
        db.rollback()
    return {}


def main_writes(context):
    """main 서버에 복원점 전의 로그인으로 접수·종결을 보내고 새 로그인도 시도한다."""
    host, key, cookie = context["host"], context["keys"]["L2"], context["cookies"][OFFICER]
    token, source = csrf_for(cookie.split("=", 1)[1]), engine()
    before = state(source=source)

    def status(browser, path, **data):
        try:
            return browser.post(path, data=dict(data, csrf_token=token), follow_redirects=False).status_code
        except httpx.TransportError:
            return 0  # main은 본문을 읽기 전에 실패하면 연결을 끊는다. 저장 여부는 아래에서 DB로만 판정한다.

    with browser_for(host) as fresh, browser_for(host, cookie) as a, browser_for(host, cookie) as b:
        assert fresh.get("/login").status_code == 200  # 접속 대역에서 막힌 것을 저장 차단으로 세지 않는다.
        statuses = [status(fresh, "/login", username=OFFICER, password=auth.PASSWORD),
                    status(a, "/lab/cases", intake_id=str(uuid4()), chart_no="T-4B09", patient_name="테스트혈액",
                           received_date=DAY, exam_kinds=EXAM_KINDS),
                    status(b, f"/lab/cases/{key}/check", version=2)]
    return dict(statuses=statuses, unchanged=state(source=source) == before,
                closed=read(source, "SELECT checked_at IS NOT NULL FROM lab_cases WHERE id=:id", id=key))


def read(source, sql, **parameters):
    with source.connect() as db:
        return db.scalar(text(sql), parameters)


# ---------- 작업본

def open_copy(context):
    """막지 않은 같은 복원본의 대조군. 정상 업무가 되고, 이번 사고와 두 위험이 그대로 재현된다."""
    host, keys = context["host"], context["keys"]
    owner = engine()
    with client(host) as a:
        sign_in(a, OFFICER)
        saved(check(a, keys["P1"]))
        refused(409, lambda: check(a, keys["P2"], 4))
        if context["hazards"]:
            assert read(owner, "SELECT count(*) FROM lab_holds WHERE case_id=:id", id=keys["R6"]) == 0
            saved(check(a, keys["R6"]))  # 원본에서는 보류한 회차다.
            saved(new_intake(a, "N2", "T-4A91", keys["N2"], report_ref=""))  # 유실 UUID에 다른 차트가 들어간다.
            with browser_for(host, context["cookies"]["leaver"]) as left:  # 원본에서는 사용을 중지한 계정이다.
                assert left.get("/lab").status_code == 200
    # 응답 코드나 화면이 아니라 저장된 행으로 판정한다. 목록 응답은 200이어도 잘릴 수 있다.
    wanted = {"P1": True, "P2": False, "R6": context["hazards"]}
    with owner.connect() as db:
        closed = dict(db.execute(text("SELECT id::text, checked_at IS NOT NULL FROM lab_cases WHERE id::text = ANY(:ids)"),
                                 {"ids": [keys[tail] for tail in wanted]}).tuples().all())
        charts = db.scalars(text("SELECT p.chart_no FROM lab_cases l JOIN patients p ON p.id=l.patient_id WHERE l.id=:id"),
                            {"id": keys["N2"]}).all()
    assert closed == {keys[tail]: value for tail, value in wanted.items()}
    assert charts == (["T-4A91"] if context["hazards"] else [])
    return {}


def supplement(context):
    """관문을 둔 작업본. 앱은 고칠 수 없는 #35 그대로다."""
    host, keys = context["host"], context["keys"]
    owner, blocked = engine(), 0
    assert gate_rows(context) == dict(
        closable=["E1", "E2", "E3", "P1", "P3", "P9", "PA", "R7"],
        blocked=["C1", "K1", "N1", "N2", "P2", "P4", "P5", "P6", "P7", "P8", "R6", "V1"], supplement=["N1", "N2"])
    with client(host) as a:
        sign_in(a, OFFICER)

        def attempt(tail, chart, key, status=500, **changes):
            nonlocal blocked
            data = dict(intake_id=str(key), chart_no=chart, report_ref=ref(tail), csrf_token=auth.csrf(a),
                        patient_name="테스트혈액", received_date=DAY, exam_kinds=EXAM_KINDS,
                        **auth.request_fields(a, "/lab/cases"))
            data.update(changes)
            blocked += status == 500
            return refused(status, lambda: a.post("/lab/cases", data=data, follow_redirects=False))

        attempt("ZZ", "T-4A92", uuid4(), report_ref="")  # 새 업무 접수
        exam = intake.intake(a, "STOOL", "T-4A93")
        blocked += 1
        refused(500, lambda: intake.send(a, intake.REGISTER, exam))
        attempt("N2", "T-4A91", keys["N2"], report_ref="")  # 유실 UUID를 다른 차트에
        attempt("N2", cases.RECEIPTS["N2"][0], keys["N2"], report_ref="")  # 번호 근거 없이
        attempt("N2", cases.RECEIPTS["N2"][0], keys["N2"], 422)  # 원의뢰까지 유실돼 앱이 거부한다. 보류로 남긴다.
        attempt("N1", cases.RECEIPTS["N1"][0], keys["N1"], 422, received_date="2026-11-04")
        attempt("N1", "T-4A91", keys["N1"], 422)
        attempt("P1", cases.RECEIPTS["P1"][0], keys["P1"], 409)  # 이미 있는 회차
        blocked += 1
        refused(500, lambda: check(a, keys["R6"]))  # 보류를 다시 등록하기 전에도 종결되지 않는다.

        # 근거를 확인한 유실 회차 한 건만 원래 UUID로 보충한다. 응답을 잃고 같은 폼을 다시 보내도 한 건이다.
        form = dict(intake_id=keys["N1"], chart_no=cases.RECEIPTS["N1"][0], report_ref=ref("N1"), csrf_token=auth.csrf(a),
                    patient_name="테스트혈액", received_date=DAY, exam_kinds=EXAM_KINDS, **auth.request_fields(a, "/lab/cases"))
        saved(a.post("/lab/cases", data=form, follow_redirects=False))
        refused(303, lambda: a.post("/lab/cases", data=form, follow_redirects=False))
        attempt("N1", cases.RECEIPTS["N1"][0], keys["N1"], 409)
        saved(result(a, "N1", keys["N1"]))
        saved(mark(a, keys["N1"], 2))
        blocked += 1
        refused(500, lambda: check(a, keys["N1"]))  # 보충해도 대조가 끝난 것은 아니다.
        blocked += 1
        refused(500, lambda: check(a, keys["C1"]))  # 원본에서는 종결됐지만 사본과 다른 회차다.
        assert read(owner, "SELECT count(*) FROM lab_cases WHERE report_ref=:ref", ref=ref("N1")) == 1

        saved(hold(a, keys["R6"]))
        refused(409, lambda: check(a, keys["R6"], 4))
        refused(409, lambda: hold(a, keys["R6"], 4))
        saved(check(a, keys["P1"]))  # 정상 회차는 막지 않는다.
    with engine("nexus_app", "CORIOPS_APP_PASSWORD").connect() as db:  # 앱 계정의 직접 SQL도 관문을 끄거나 고치지 못한다.
        for sql, code in (("ALTER TABLE lab_cases DISABLE TRIGGER restore_gate", "42501"),
                          ("INSERT INTO restore_gate.lost SELECT * FROM restore_gate.lost", "42501"),
                          ("SET session_replication_role = replica", "42501")):
            try:
                db.exec_driver_sql(sql)
            except DBAPIError as error:
                assert error.orig.sqlstate == code
            else:
                raise AssertionError
            db.rollback()
    assert AccessLogger(owner).verify()["ok"]
    with owner.connect() as db:  # 응답이 아니라 저장된 행으로 센다.
        closed = db.scalars(text("SELECT id::text FROM lab_cases WHERE checked_at IS NOT NULL")).all()
    assert sorted(closed) == sorted(keys[tail] for tail in ("P1", "P3"))
    return dict(blocked=blocked)


def omit_audit(context):
    """봉인하기 전의 버릴 사본에서만. 감사 없이 보류 한 건이 저장된 상태를 만든다."""
    with engine().begin() as db:
        db.execute(text("""INSERT INTO lab_holds (id, case_id, case_version, reason, held_by, created_at, updated_at)
            VALUES (gen_random_uuid(), :id, 3, 'CORRECTION', 'restoreadmin', now(), now())"""), {"id": context["keys"]["R7"]})
    return {}


# ---------- 외부 근거와 대조

def evidence(context, phase):
    keys, snap = context["keys"], context["phases"][phase]
    tails = [tail for tail, (_, before, _) in cases.RECEIPTS.items() if before or phase == 2]

    def document(tail):
        kind, chart = cases.EXAMS.get(tail) or ("LAB", cases.RECEIPTS[tail][0])
        lab = kind == "LAB"
        return dict(id=keys[tail], kind=kind, chart_no=chart, date=DAY, report_ref=ref(tail) if lab else "",
                    exam_kinds=EXAM_KINDS if lab else [])

    stops = [tail for tail in context["stops"] if tail in ("P2", "P4", "P6", "P7") or phase == 2 or (phase, tail) == (1, "R6")]
    lines = sorted([(context["at"][tail], "intakes", dict(document(tail))) for tail in (*cases.EXAMS, *tails)]
                   + [(context["stops"][tail][0], "stops", dict(id=keys[tail], reason=context["stops"][tail][1]))
                      for tail in stops], key=lambda line: line[0])
    value = dict(orders=[document(tail) for tail in dict.fromkeys([*tails, "N1"])], intakes=[], stops=[],
                 state=dict(deepcopy(snap["state"]), at=snap["at"]), audit=dict(snap["audit"], at=snap["at"]),
                 window=dict(register_opened_at=context["opened_at"], restored_at=context["restored_at"],
                             confirmed_at=snap["outage"], outage_at=snap["outage"], cutover_at=now(), final_sequence=0))
    for at, name, row in lines:
        # 원접수에는 이름도 있다. 도구는 이름을 출력하지 않고 작업본의 보충 대상을 확인하는 데만 쓴다.
        named = dict(patient_name="테스트혈액") if name == "intakes" and row["kind"] == "LAB" else {}
        value[name].append(dict(row, at=at, **named))
    return number(value)


def number(value):
    entries = sorted([*value["intakes"], *value["stops"]], key=lambda row: row["at"])
    for seq, row in enumerate(entries, 1):
        row["seq"] = seq
    value["window"]["final_sequence"] = len(entries)
    return value


def vary(name, value, context):
    """근거만 한 곳씩 바꾼다. 기대 판정은 restore_cases에 있다."""
    keys, first = context["keys"], context["phases"][0]
    state_rows, window = value["state"]["receipts"], value["window"]

    def drop(section, tail):
        value[section] = [row for row in value[section] if row["id"] != keys[tail]]

    def line(section, tail):
        return next(row for row in value[section] if row["id"] == keys[tail])

    if name == "stop-line-lost":
        drop("stops", "R6")  # 순번은 고치지 않는다.
        return value
    if name == "hold-hidden-in-both" or name.startswith("hold-erased"):
        drop("stops", "R6")
        state_rows[keys["R6"]]["hold"] = None
        if name == "hold-erased-but-audit-longer":
            value["state"].update(deepcopy(first["state"]), sequence=value["audit"]["count"])
        if name == "hold-erased-with-other-account":
            value["state"].update(deepcopy(first["state"]), sequence=value["audit"]["count"])
            value["state"]["accounts"][context["staff"]["mover"]]["roles"] = []
        if name == "hold-erased-with-other-order":
            value["state"].update(deepcopy(first["state"]), sequence=value["audit"]["count"])
            value["orders"].append(dict(line("orders", "P1"), id=keys["X1"], chart_no="T-4A31", report_ref=ref("X1")))
    elif name == "outage-before-restore":
        window["outage_at"] = (datetime.fromisoformat(window["restored_at"]) - timedelta(milliseconds=1)).isoformat()
    elif name in ("stop-ledger-only", "stop-ledger-only-later"):
        value["state"] = value["audit"] = None
    elif name == "all-older-than-outage":
        window["outage_at"] = window["cutover_at"] = (datetime.now(timezone.utc) + timedelta(minutes=5)).isoformat()
    elif name == "register-opened-late":
        window["register_opened_at"] = window["cutover_at"]
    elif name == "no-register":
        value["intakes"] = value["stops"] = None
        return value
    elif name == "no-orders":
        value["orders"] = None
    elif name == "paper-only-after-outage":
        value["intakes"].append(dict(line("intakes", "P1"), id=keys["X1"], chart_no="T-4A31", report_ref=ref("X1"),
                                     at=window["cutover_at"]))
    elif name == "intake-removed":
        drop("intakes", "P3")
    elif name == "only-in-copy":
        drop("intakes", "P3")
        drop("orders", "P3")
        del state_rows[keys["P3"]]
        for target in ("lab_entry", "lab_check"):
            value["state"]["audited"][target] -= 1
    elif name == "duplicate-intake":
        value["intakes"].append(dict(line("intakes", "P1")))
    elif name == "intake-without-uuid":
        line("intakes", "P9")["id"] = None
    elif name == "intake-field":
        line("intakes", "P1")["date"] = "2026-11-04"
    elif name == "uuid-other-chart":
        line("intakes", "P1")["chart_no"] = line("orders", "P1")["chart_no"] = "T-4A99"
    elif name == "version-ahead":
        state_rows[keys["P1"]]["version"] -= 1
    elif name == "hold-extra":
        drop("stops", "P2")
        state_rows[keys["P2"]]["hold"] = None
    elif name == "hold-reason":
        line("stops", "P2")["reason"] = state_rows[keys["P2"]]["hold"][0] = "REVIEW_UNKNOWN"
    elif name == "critical-conflict":
        state_rows[keys["P3"]]["unreported"] = True
    elif name == "critical-behind-held":
        state_rows[keys["P4"]]["unreported"] = False
    elif name == "review-differs":
        state_rows[keys["P5"]]["review"] = "CONFIRMED"
    elif name == "correction-behind-held":
        state_rows[keys["P6"]]["correction"] = [2, "TAKEOVER"]
    elif name == "anchor-older":
        value["audit"].update(count=context["older"][0], last_hash=context["older"][1])
    elif name == "anchor-tampered":
        value["audit"]["last_hash"] = "0" * 64
    elif name == "anchor-missing":
        value["audit"] = None
    else:
        raise AssertionError(name)
    return number(value)


def judge(value):
    """실제 명령을 별도 프로세스로 실행한다. 차이가 없어도 종료 코드는 0이 아니다."""
    done = subprocess.run([sys.executable, "-m", "scripts.restore_reconcile"], input=json.dumps(value), text=True,
                          capture_output=True, timeout=60)
    assert done.returncode == HELD and not done.stderr
    assert not re.search(r"T-4A|TEST-LAB|합성|테스트|일반검진|AST|restoreadmin|leaver|mover|SELECT|nexus_", done.stdout)
    return json.loads(done.stdout)


def verify(found, expected, gaps, value, context):
    names = {key: tail for tail, key in context["keys"].items()} | {key: name for name, key in context["staff"].items()}
    if value["intakes"]:
        names.update({f"INTAKE#{number}": "INTAKE#P9" for number, row in enumerate(value["intakes"], 1) if row["id"] is None})
    actual = {(row["code"], names.get(row["id"], row["id"]), tuple(row["sources"])) for row in found["findings"]}
    expected = {(code, name, tuple(sorted(sources))) for code, name, sources in expected}
    assert actual == expected, sorted(map(str, actual ^ expected))
    assert found["coverage"] == dict(complete=not gaps, gaps=sorted(gaps)), found["coverage"]
    # 고정 문구가 아니라 이유가 맞는지 본다. 이유는 분류와 미결에서만 나온다.
    pending = any(row["pending"] for row in found["receipts"].values())
    assert found["decision"] == "HOLD_EXCEL" and found["reasons"] == [
        *sorted({code for code, _, _ in expected} | ({"COVERAGE_UNKNOWN"} if gaps else set())
                | ({"RECEIPTS_PENDING"} if pending else set())), "RESUME_POLICY_UNDECIDED"]
    return {names.get(key, key): row for key, row in found["receipts"].items()}


def compare(context):
    reader = engine()
    before = state(source=reader)
    context["keys"]["X1"] = str(uuid4())
    with reader.connect() as db:
        context["older"] = list(db.execute(text("SELECT sequence_no, hash FROM access_logs WHERE sequence_no=:n"),
                                           {"n": before["tail"][0] - 1}).one())
    lost = [snap["audit"]["count"] - before["tail"][0] for snap in context["phases"]]
    assert lost[0] == 0 < lost[1] < lost[2]
    for phase, expected in enumerate(cases.PHASES):
        value = evidence(context, phase)
        found = judge(value)
        receipts = verify(found, expected, cases.PHASE_GAPS[phase], value, context)
        assert found["audit"].get("lost", 0) == lost[phase]
        assert found["audit"]["status"] == ("TAIL_MISSING" if phase else "MATCH")
        assert found["audit_links"] == cases.LINKS and "tasks" in found["not_compared"]
        pending = cases.PENDING_LATER if phase == 2 else {**cases.PENDING, **({"R6": ["HOLD"]} if phase else {})}
        assert {tail: row["pending"] for tail, row in receipts.items()} == pending
        # 같은 차트의 다른 회차에는 판정이 번지지 않는다.
        assert receipts["P1"]["findings"] == receipts["R7"]["findings"] == receipts["PA"]["findings"] == []
        if phase == 2:
            fields = {row["id"]: row["fields"] for row in found["findings"] if row["code"] == "ACCOUNT_REVERTED"}
            assert fields == {context["staff"][name]: wanted for name, wanted in cases.ACCOUNT_FIELDS.items()}

    def one(variant):
        name, phase, added, removed, gaps = variant
        value = vary(name, evidence(context, phase), context)
        try:
            found = judge(value)
            verify(found, (cases.PHASES[phase] - removed) | added, gaps, value, context)
            if name.startswith("stop-ledger-only"):
                # 중지대장에만 있어도 회차마다 미결로 남고, 사본에 없는 회차는 없다고 표시한다.
                receipts = {tail: found["receipts"][context["keys"][tail]] for tail in ("R6", *(["N2"] if phase == 2 else []))}
                assert {tail: (row["pending"], row["hold_sources"], row["in_copy"]) for tail, row in receipts.items()} == {
                    tail: (["HOLD"], [cases.L], tail == "R6") for tail in receipts}
            if name == "intake-without-uuid":
                row, = found["findings"]
                assert row["candidates"] == sorted(context["keys"][tail] for tail in ("P9", "PA"))
        except AssertionError as error:
            # 변형 이름과 분류 코드만 남긴다. 합성 값은 없다.
            print("RESTORE_VARIANT", name, *error.args, file=sys.stderr)
            raise
        return name

    with ThreadPoolExecutor(4) as pool:
        names = list(pool.map(one, cases.VARIANTS))
    # 형식이 틀린 근거는 값 없이 멈춘다.
    broken = evidence(context, 0)
    broken["intakes"][0]["chart_no"] = "12345678"
    done = subprocess.run([sys.executable, "-m", "scripts.restore_reconcile"], input=json.dumps(broken), text=True, capture_output=True)
    assert (done.returncode, done.stdout, done.stderr.strip()) == (1, "", "HOLD_EXCEL: INVALID_EVIDENCE")
    assert state(source=reader) == before
    return dict(phases=len(cases.PHASES), variants=len(names), lost=lost)


def invalid_keys(context):
    """기준표 키에 UUID가 아닌 표식을 넣는다. 도구는 표식을 되풀이하지 않고 코드 1로 거부해야 한다."""
    for section in ("receipts", "accounts", "sessions"):
        for key in (context["marker"], "", str(uuid4()).upper(), "{" + str(uuid4()) + "}"):
            value = evidence(context, 0)
            rows = value["state"][section]
            rows[key] = deepcopy(next(iter(rows.values())))
            assert refuses(["scripts.restore_reconcile"], input=json.dumps(value)) == "HOLD_EXCEL: INVALID_EVIDENCE"
    return {}


def compare_copy(context):
    """감사 없이 저장된 보류가 있는 버릴 사본. 외부 근거는 모두 정상이다."""
    value = evidence(context, 0)
    found = judge(value)
    verify(found, {("AUDIT_OMITTED", "lab_hold", ("COPY",)), ("HOLD_EXTRA", "R7", (cases.S, cases.L))}, [], value, context)
    assert found["audit"]["status"] == "MATCH" and found["audit_links"] == {"HOLD_ONLY": 5, "UNLINKED": 4}
    return {}


def compare_legacy(context):
    """0005에는 보류·정정·원의뢰가 없다. 0건으로 보고하지 않고, 수기 중지대장의 회차는 하나씩 미결로 남긴다."""
    value = legacy_evidence(context)
    found = judge(value)
    receipts = verify(found, cases.LEGACY_FINDINGS, cases.LEGACY_LIMITS, value,
                      dict(context, staff={}))
    assert {tail: (row["pending"], row["hold_sources"], row["in_copy"]) for tail, row in receipts.items()} == {
        tail: (["HOLD"], [cases.L], True) if tail in cases.LEGACY_HELD else ([], [], tail not in cases.LEGACY_LOST)
        for tail in cases.LEGACY}
    # 이 출력과 근거를 그대로 작업본의 관문에 넘긴다.
    return dict(evidence=value, report=found)


def handoff(context):
    value = evidence(context, 2)
    return dict(evidence=value, report=judge(value))


def gate_rows(context):
    """관문의 실제 목록. 명령이 알린 건수가 아니라 저장된 행을 사전 원장과 비교한다."""
    names = {key: tail for tail, key in context["keys"].items()}
    with engine().connect() as db:
        rows = db.execute(text("SELECT id::text, closable FROM restore_gate.receipts")).tuples().all()
        lost = db.scalars(text("SELECT id::text FROM restore_gate.lost")).all()
    return dict(closable=sorted(names[key] for key, on in rows if on), blocked=sorted(names[key] for key, on in rows if not on),
                supplement=sorted(names[key] for key in lost))


def stopped_gate(context):
    """새 사본마다 한 단계에서 멈춘다. 별도 프로세스가 스스로 끝나며 남의 프로세스나 연결을 끊지 않는다."""
    code = f"""
import os, sys
from scripts import restore_gate as g
stage = {context["stage"]!r}
install, transaction = g.install, g.transaction
def failing(db, decision):
    counts = install(db, decision)
    if stage == "raise":
        raise RuntimeError
    if stage == "exit":
        os._exit(9)  # 커밋 전에 프로세스가 사라진다.
    if stage == "unprotected":
        db.exec_driver_sql("ALTER TABLE public.lab_cases DISABLE TRIGGER restore_gate")
    return counts
g.install = failing
if stage == "halt":
    g.unlock = lambda *_: os._exit(9)  # 관문은 저장됐지만 열기 전에 사라진다.
sys.argv = ["restore_gate"]
g.main()
"""
    owner = engine()
    before = state(source=owner)
    if context["stage"] == "wait":
        done = terminated_while_waiting(owner, context["value"])
    else:
        done = subprocess.run([sys.executable, "-c", code], input=json.dumps(context["value"]), text=True,
                              capture_output=True, timeout=60)
    wanted = dict(wait=(-signal.SIGTERM, ""), raise_=(1, "RESTORE_STOPPED (RuntimeError)"), exit=(9, ""), halt=(9, ""),
                  unprotected=(1, "RESTORE_STOPPED (GATE_NOT_PROTECTED: GATE_TRIGGER)"))
    assert (done.returncode, done.stderr.strip()) == wanted[context["stage"].replace("raise", "raise_")] and not done.stdout
    after = state(source=owner)
    kept = context["stage"] in ("halt", "unprotected")
    assert after["rows"] == before["rows"] and after["tail"] == before["tail"] and (after == before) is not kept
    assert read(owner, "SHOW default_transaction_read_only") == "on"
    assert refuses(["scripts.restore_gate"], input="{}") == "RESTORE_STOPPED (%s)" % ("GATE_PRESENT" if kept else "INVALID_EVIDENCE")
    return {}


def terminated_while_waiting(owner, value):
    """관문 설치가 표 잠금을 기다리는 동안, 여기서 띄운 자식 프로세스에만 종료 신호를 보낸다."""
    waiting = "SELECT count(*) FROM pg_stat_activity WHERE wait_event_type='Lock' AND query LIKE '%restore_gate%' AND pid <> pg_backend_pid()"
    others = "SELECT count(*) FROM pg_stat_activity WHERE backend_type='client backend' AND pid <> pg_backend_pid()"

    def until(sql, wanted):
        for _ in range(150):
            if read(owner, sql) == wanted:
                return
            time.sleep(0.1)
        raise AssertionError

    with owner.connect() as db:
        db.exec_driver_sql("SET TRANSACTION READ WRITE")
        db.exec_driver_sql("LOCK TABLE lab_cases IN ROW EXCLUSIVE MODE")
        child = subprocess.Popen([sys.executable, "-m", "scripts.restore_gate"], text=True, stdin=subprocess.PIPE,
                                 stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        child.stdin.write(json.dumps(value))
        child.stdin.close()
        child.stdin = None
        until(waiting, 1)
        child.send_signal(signal.SIGTERM)
        out, error = child.communicate(timeout=30)
        assert read(owner, "SHOW default_transaction_read_only") == "on"
        db.rollback()
    until(others, 0)  # 남은 서버 쪽 거래까지 끝난 뒤에 본다.
    return subprocess.CompletedProcess(child.args, child.returncode, out, error)


def bad_inputs(context):
    """근거의 형식 오류는 DB에 넘기기 전에 값 없이 거부한다."""
    owner = engine()
    before = state(source=owner)
    changes = [("intakes", dict(report_ref=value)) for value in (None, 7, ["x"], {"x": 1}, True, "x\n")]
    changes += [("intakes", dict(patient_name=value)) for value in (None, 7, ["테스트혈액"])]
    changes += [("intakes", dict(exam_kinds=value)) for value in (None, "일반검진6종", [None])]
    changes += [("intakes", dict(date="2026-11-5")), ("intakes", dict(seq="1")), ("intakes", dict(note="테스트혈액")),
                ("orders", dict(report_ref=None)), ("stops", dict(patient_name="테스트혈액")), ("stops", dict(reason=None))]
    for section, change in changes:
        value = deepcopy(context["value"])
        value["evidence"][section][-1].update(change)
        assert refuses(["scripts.restore_gate"], input=json.dumps(value)) == "RESTORE_STOPPED (INVALID_EVIDENCE)", (section, list(change))
    assert refuses(["scripts.restore_gate"], input="{}") == "RESTORE_STOPPED (INVALID_EVIDENCE)"
    assert state(source=owner) == before
    return {}


def supplement_legacy(context):
    """관문을 둔 0005 작업본과 main 앱. main은 원의뢰·이름을 대조하지 않으므로 관문만이 막는다."""
    host, keys, owner = context["host"], context["keys"], engine()
    assert gate_rows(context) == dict(closable=["L1", "L4"], blocked=["L2", "L3", "L5", "L6", "L7"], supplement=["L5", "L7"])
    blocked = 0

    def business():
        with owner.connect() as db:
            return {name: db.scalars(text(f"SELECT to_jsonb(t) FROM {name} t ORDER BY id")).all()
                    for name in ("patients", "lab_cases", "exams")}

    with client(host) as a:
        sign_in(a, OFFICER)

        def attempt(tail, key=None, stopped=True, **changes):
            nonlocal blocked
            before = business()
            form = dict(intake_id=key or keys[tail], chart_no=cases.LEGACY.get(tail, "T-4B99"), request_id="-",
                        report_ref="" if tail in cases.LEGACY_LOST else ref(tail))
            response = auth.lab_intake(a, auth.csrf(a), **{**form, **changes})
            assert (response.status_code == 303) is not stopped
            blocked += stopped
            assert (business() == before) is stopped

        def closing(tail, version, stopped=True):
            nonlocal blocked
            before = business()
            assert (check(a, keys[tail], version).status_code == 303) is not stopped
            blocked += stopped
            assert (business() == before) is stopped

        closing("L2", 2)
        closing("L3", 2)
        closing("L4", 2, stopped=False)  # 같은 차트의 확인된 회차
        attempt("ZZ", key=str(uuid4()))
        attempt("L6")  # 차트·날짜·검사는 맞지만 원의뢰·번호·이름 근거가 모두 없다.
        attempt("L7", patient_name="테스트다른이")
        attempt("L7", chart_no="T-4B98")
        attempt("L7", stopped=False)
        before = business()
        saved(auth.lab_intake(a, auth.csrf(a), intake_id=keys["L7"], chart_no=cases.LEGACY["L7"], report_ref="", request_id="-"))
        assert business() == before  # 같은 폼의 재전송은 저장 0건이다.
        attempt("L5", stopped=False)
        saved(result(a, "L5", keys["L5"]))
        closing("L5", 2)  # 보충한 뒤에도 종결은 막힌다.
    return dict(blocked=blocked)


def refuses(command, **options):
    done = subprocess.run([sys.executable, "-m", *command], text=True, capture_output=True, timeout=60, **options)
    assert done.returncode == 1 and not done.stdout
    return done.stderr.strip()


def wrong_target(context):
    """대상 확인은 쓰기보다 먼저다. 잘못된 클러스터·표식 누락은 DB를 바꾸지 않는다."""
    owner = engine()
    before = state(source=owner)
    unmarked = {**os.environ, "SYNTHETIC_RESTORE_PROJECT": ""}
    other = {**os.environ, "SYNTHETIC_RESTORE_PROJECT": "nx-restore-" + "0" * 12}
    commands = dict(seal=["scripts.restore_seal", "seal"], gate=["scripts.restore_gate"])
    codes = [refuses(commands[command], input="{}", env=env)
             for command, env in ((context["command"], None), ("seal", unmarked), ("seal", other), ("gate", unmarked), ("gate", other))]
    codes.append(refuses(["scripts.restore_reconcile"], input="{}"))
    assert codes == ["RESTORE_STOPPED (SYNTHETIC_RESTORE_REQUIRED)"] * 5 + ["HOLD_EXCEL: " + context["reconcile"]], codes
    assert state(source=owner) == before
    return {}


MODES = {name: globals()[name] for name in (
    "seed", "change_one", "change_rest", "capture", "seed_legacy", "state", "sealed", "tcp_refused", "unreachable",
    "default_is_not_enough", "main_writes", "open_copy", "supplement", "omit_audit", "compare", "invalid_keys", "compare_copy",
    "compare_legacy", "wrong_target", "change_legacy", "handoff", "supplement_legacy", "stopped_gate",
    "bad_inputs")}


def main(mode):
    if not re.fullmatch("nx-restore-[a-f0-9]{12}", os.getenv("SYNTHETIC_RESTORE_PROJECT", "")):
        raise RuntimeError("SYNTHETIC_STACK_REQUIRED")
    context = json.load(sys.stdin)
    if mode not in ("tcp_refused", "unreachable"):
        cluster = read(engine(), "SELECT current_setting('cluster_name')")
        if not cluster.startswith(os.environ["SYNTHETIC_RESTORE_PROJECT"] + "-"):
            raise RuntimeError("SYNTHETIC_STACK_REQUIRED")
    print(json.dumps(MODES[mode](context)))


if __name__ == "__main__":
    try:
        main(sys.argv[1])
    except Exception as error:
        # 합성 자료라도 예외 원문은 옮기지 않는다.
        places = [f"{f.name}:{f.lineno}" for f in traceback.extract_tb(error.__traceback__)
                  if "/scripts/" in f.filename or "/tests/" in f.filename]
        print("RESTORE_PROBE_FAILED", type(error).__name__, *places, file=sys.stderr)
        raise SystemExit(1) from None
