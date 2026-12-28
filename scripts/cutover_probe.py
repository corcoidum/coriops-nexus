"""cutover_rehearsal의 별도 합성 클라이언트. 기대값은 cutover_cases의 사전 원장이다.

문맥은 표준입력으로만 받는다. 오류에는 종류와 위치만, 결과에는 상태·건수·요약값만 남긴다.
"""

import json
import os
import re
import sys
import traceback
from uuid import uuid4

import httpx
from sqlalchemy import create_engine, text
from sqlalchemy.exc import DBAPIError, OperationalError
from sqlalchemy.pool import NullPool

from app.kernel.access_log import AccessLogger
from app.kernel.auth import AuthService, csrf_for
from scripts import cutover_cases as cases
from scripts import migration_cutover as cutover
from scripts.backup_lab_check import HOLD_AUDIT_SQL
from scripts.hold_probe import check, client, hold, summary
from scripts.privacy_probe import sign_in
from scripts.restore_probe import CATALOG
import test_auth_access_log as auth
import test_corrections as corrections
import test_excel_safety as excel
import test_intake_handoff as intake


OFFICER = "cutoveradmin"
DAY = "2026-11-05"


def engine(user=None, password=None, database=None, **options):
    values = {k: v for k, v in dict(user=user, password=password, dbname=database).items() if v}
    return create_engine("postgresql+psycopg://", hide_parameters=True, poolclass=NullPool, connect_args=dict(
        values, **options))


def ref(chart):
    return "TEST-LAB-" + chart.removeprefix("T-")


def saved(response):
    assert response.status_code == 303
    return response


def normal(detail):
    """권한 목록은 준 순서대로 저장된다. 순서가 아니라 내용을 비교한다."""
    return re.sub(r"\{([^{}]*)\}", lambda m: "{" + ",".join(sorted(m[1].split(","))) + "}", detail or "")


def state(_=None):
    """전체 행·감사 끝·표·트리거·역할·권한·설정. 읽기 계정과 관리자가 같은 결과를 얻는다."""
    with engine().connect() as db:
        db.exec_driver_sql("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
        db.exec_driver_sql("SET LOCAL timezone = 'UTC'")
        names = db.scalars(text("SELECT tablename FROM pg_tables WHERE schemaname='public' ORDER BY 1")).all()
        tables = {name: db.scalars(text(f"SELECT to_jsonb(t) FROM public.{name} t")).all() for name in names}
        catalog = [[kind, name, normal(detail)] for kind, name, detail in db.exec_driver_sql(CATALOG)]
        last = db.exec_driver_sql("SELECT sequence_no, hash FROM access_logs ORDER BY 1 DESC LIMIT 1").one_or_none() \
            if names else None
    return dict(rows=summary(tables), catalog=catalog, tail=list(last) if last else None,
                version=[row["version_num"] for row in tables.get("alembic_version", [])])


def audit_prefix(context):
    """전환 전의 감사 행이 순번·해시·내용까지 그대로 앞부분에 남아 있는지 본다."""
    with engine().connect() as db:
        db.exec_driver_sql("SET LOCAL timezone = 'UTC'")
        rows = db.execute(text("SELECT to_jsonb(l) FROM access_logs l WHERE sequence_no <= :last ORDER BY sequence_no"),
                          {"last": context["last"]}).scalars().all()
    assert len(rows) == context["last"] and AccessLogger(engine()).verify()["ok"]
    return dict(digest=summary({"access_logs": rows})["access_logs"][1])


# ---------- 업무. 각 세대의 실제 서버에 HTTP로 넣는다.

def browser_for(context, host):
    browser = client(host)
    browser.headers["Cookie"] = "coriops_session=" + context["session"]
    return browser


def lab_data(browser, chart, key):
    return dict(intake_id=key, chart_no=chart, patient_name="테스트혈액", received_date=DAY, exam_kinds=["일반검진6종"],
                sex="F", age="45", report_ref=ref(chart), **auth.request_fields(browser, "/lab/cases"))


def receipt(browser, stage, tail, context):
    chart, key = cases.chart(stage, tail), str(uuid4())
    context["keys"][chart] = key
    auth.source_order(engine(), key, ref(chart), chart=chart)
    saved(intake.send(browser, "/lab/cases", lab_data(browser, chart, key)))
    saved(auth.lab_result(browser, auth.csrf(browser), key, report_ref=ref(chart)))
    saved(intake.send(browser, f"/lab/cases/{key}/mark-critical", dict(version=2, no_critical="1")))
    return key


def correction(browser, key):
    path = f"/corrections/lab/{key}"
    return path, corrections.form(browser, path, reason="INTAKE", evidence="REGISTER")


def export_form(browser):
    page = browser.get("/ledger/excel")
    assert page.status_code == 200
    form = page.text.split('action="/ledger/export"', 1)[1].split("</form>", 1)[0]
    data = dict(re.findall(r'name="(request_id|reviewed_id)" value="([^"]+)"', form))
    return dict(data, reason="CHECK") if "reviewed_id" in data else data


def seed(context):
    """한 단계의 정상 업무와, 화면만 열어 두고 아직 내지 않은 폼."""
    stage, host = context["stage"], context["host"]
    if "session" not in context:
        account = AuthService(engine())
        auth.make_staff(account, OFFICER, ["ADMIN", "DOCTOR"])
        with client(host) as browser:
            sign_in(browser, OFFICER)
            context.update(keys={}, session=browser.headers["Cookie"].split("=", 1)[1])
    with browser_for(context, host) as a:
        saved(intake.send(a, intake.REGISTER, intake.intake(a, "BIOPSY", cases.chart(stage, "B"))))
        keys = {tail: receipt(a, stage, tail, context) for tail in cases.stage_receipts(stage, resumed=False)}
        saved(hold(a, keys["H"]))
        saved(check(a, keys["C"]))
        if cases.has_corrections(stage):
            saved(intake.send(a, *correction(a, keys["R"])))
        waiting = cases.chart(stage, "L")
        context["keys"][waiting] = str(uuid4())
        auth.source_order(engine(), context["keys"][waiting], ref(waiting), chart=waiting)
        forms = {"handoff": (intake.HANDOFF, intake.handoff(a, "4" if stage else "2")),
                 "register": (intake.REGISTER, intake.intake(a, "BIOPSY", cases.chart(stage, "X"))),
                 "lab_intake": ("/lab/cases", lab_data(a, waiting, context["keys"][waiting])),
                 "check": (f"/lab/cases/{keys['P']}/check", dict(version=3)),
                 "export": ("/ledger/export", export_form(a))}
        if cases.has_corrections(stage):
            forms |= {"correct": correction(a, keys["Q"]), "check_corrected": (f"/lab/cases/{keys['R']}/check", dict(version=3))}
        assert list(forms) == cases.pending(stage)
        context["forms"] = forms
    return context


def submit(browser, context, name):
    # 화면을 다시 열 수 없는 앱에도 그대로 보낸다. CSRF 값은 이미 받은 세션에서 정해진다.
    path, data = context["forms"][name]
    return browser.post(path, data=dict(data, csrf_token=csrf_for(context["session"])), follow_redirects=False)


def late_writes(context):
    """떠 있던 구앱에 중지 전 화면의 제출을 보낸다. 받아 주면 안 되고 나중에 저장되어서도 안 된다."""
    statuses = {}
    with browser_for(context, context["host"]) as browser:
        for name in context["forms"]:
            try:
                statuses[name] = submit(browser, context, name).status_code
            except httpx.TransportError:
                statuses[name] = 0
    assert set(statuses.values()) <= {0, 500}, statuses
    return dict(attempts=len(statuses))


def rows():
    with engine().connect() as db:
        receipts = {row[0]: tuple(row[1:]) for row in db.exec_driver_sql("""
            SELECT p.chart_no, l.checked_at IS NOT NULL, h.reason FROM lab_cases l
            JOIN patients p ON p.id=l.patient_id LEFT JOIN lab_holds h ON h.case_id=l.id""")}
        counts = {}
        if db.scalar(text("SELECT to_regclass('public.correction_events') IS NOT NULL")):
            counts = {row[0]: row[1] for row in db.exec_driver_sql("""SELECT p.chart_no, count(*) FROM correction_events e
                JOIN lab_cases l ON l.id=e.lab_id JOIN patients p ON p.id=l.patient_id GROUP BY 1""")}
        receipts = {chart: (*row, counts.get(chart, 0)) for chart, row in receipts.items()}
        count = db.exec_driver_sql("SELECT count(*) FROM lab_cases").scalar_one()
        assert count == len(receipts)  # 같은 차트의 중복 접수가 가려지지 않게 한다.
        exams = db.exec_driver_sql("""SELECT p.chart_no, bool_and(s.handoff_id IS NOT NULL), count(DISTINCT e.id)
            FROM exams e JOIN patients p ON p.id=e.patient_id JOIN specimens s ON s.exam_id=e.id GROUP BY 1""").all()
        assert all(row[2] == 1 for row in exams)
        holds = {}
        for kind, _ in db.exec_driver_sql(HOLD_AUDIT_SQL):
            holds[kind] = holds.get(kind, 0) + 1
        published = "SELECT count(*) FROM access_logs WHERE action='EXPORT_FILE' AND outcome='PUBLISHED'"
        found = dict(receipts=receipts, exams={row[0]: row[1] for row in exams},
                     handoffs=db.exec_driver_sql("SELECT count(*) FROM ledger_handoffs").scalar_one(),
                     exports=db.exec_driver_sql("SELECT count(*) FROM ledger_exports").scalar_one(), holds=holds)
        assert db.exec_driver_sql(published).scalar_one() == found["exports"]
    return found


def compare(context):
    """읽기 전용 계정의 SQL과 사전 원장."""
    with engine().connect() as db:
        assert db.exec_driver_sql("SELECT current_user").scalar_one() == "nexus_backup"
    found, wanted = rows(), cases.fresh() if context.get("fresh") else cases.ledger(context["stage"], resumed=context["resumed"])
    assert found["receipts"] == wanted["receipts"], "RECEIPTS"
    assert found["exams"] == wanted["exams"], "EXAMS"
    assert found == wanted, "COUNTS"
    return dict(receipts=len(found["receipts"]), exams=len(found["exams"]), handoffs=found["handoffs"],
                exports=found["exports"], holds=found["holds"])


def resume(context):
    """새 앱에서 직원이 다시 낸다. 자동 재전송이 아니며, 같은 요청을 거듭 내도 한 번만 저장된다."""
    stage, statuses = context["stage"], {}
    with browser_for(context, context["host"]) as a:
        fresh = {"handoff": lambda: (intake.HANDOFF, intake.handoff(a, "4" if stage else "2")),
                 "register": lambda: (intake.REGISTER, intake.intake(a, "BIOPSY", cases.chart(stage, "X"))),
                 "lab_intake": lambda: ("/lab/cases", lab_data(a, cases.chart(stage, "L"),
                                                              context["keys"][cases.chart(stage, "L")]))}
        for name in context["forms"]:
            statuses[name] = submit(a, context, name).status_code
            print("CUTOVER_STEP", name, statuses[name], file=sys.stderr)
            if name in cases.STALE.get(stage, {}):
                context["forms"][name] = fresh[name]()
                saved(submit(a, context, name))
        wanted = {name: 303 for name in context["forms"]} | cases.STALE.get(stage, {})
        if "check_corrected" in wanted:
            wanted["check_corrected"] = 409  # 정정 미결 회차는 새 앱에서도 종결되지 않는다.
        if stage >= cases.BLOCKED_EXPORTS:
            wanted["export"] = 409  # 화면을 다시 열어도 출력 보류는 그대로다.
            context["forms"]["export"] = ("/ledger/export", export_form(a))
        assert statuses == wanted, statuses
        for name in ("handoff", "register", "lab_intake"):
            saved(submit(a, context, name))
        assert submit(a, context, "export").status_code == 409  # 같은 출력 요청은 다시 만들지 않는다.
        assert check(a, context["keys"][cases.chart(stage, "H")], 4).status_code == 409
    return dict(statuses=statuses)


def excel_blocked(context):
    with browser_for(context, context["host"]) as a:
        page = a.get("/ledger/excel")
        assert page.status_code == 200 and "저장용 가져오기 중지" in page.text
        assert excel.upload(a).status_code == 403
    return {}


def refused_login(context):
    """앱 계정의 새 연결. 닫혀 있으면 어떤 암호로도, 연 뒤에는 옛 암호로 들어가지 못한다."""
    try:
        with engine("nexus_app", context["password"]).connect():
            raise AssertionError("LOGIN_ALLOWED")
    except OperationalError as error:
        assert context["cause"] in str(error)
    return {}


# ---------- 중단·경합 시험. 시험용 객체는 probe 스키마와 이벤트 트리거에만 두고 업무 표의 구조는 바꾸지 않는다.

def write(sql, **options):
    with engine(options="-c default_transaction_read_only=off", **options).begin() as db:
        db.exec_driver_sql(sql)


def install_gate(_):
    """이관의 DDL이 끝나는 자리에서 기다리게 하거나 실패하게 한다. 표가 비어 있으면 아무 일도 하지 않는다."""
    write("""
        CREATE SCHEMA probe; CREATE TABLE probe.gate (mode text);
        CREATE FUNCTION probe.wait() RETURNS event_trigger LANGUAGE plpgsql SECURITY DEFINER AS $$ BEGIN
            IF EXISTS (SELECT FROM probe.gate WHERE mode='raise') THEN RAISE EXCEPTION 'PROBE_FAILURE'; END IF;
            WHILE EXISTS (SELECT FROM probe.gate WHERE mode='wait') LOOP PERFORM pg_sleep(0.05); END LOOP; END $$;
        CREATE EVENT TRIGGER probe_wait ON ddl_command_end WHEN TAG IN ('CREATE TRIGGER') EXECUTE FUNCTION probe.wait();
        CREATE FUNCTION probe.hold_commit() RETURNS trigger LANGUAGE plpgsql SECURITY DEFINER AS $$ BEGIN
            WHILE EXISTS (SELECT FROM probe.gate WHERE mode='commit') LOOP PERFORM pg_sleep(0.05); END LOOP;
            RETURN NULL; END $$""")
    return {}


def gate(context):
    write("DELETE FROM probe.gate" + (f"; INSERT INTO probe.gate VALUES ('{context['mode']}')" if context.get("mode") else ""))
    return {}


def remove_gate(_):
    write("DROP EVENT TRIGGER probe_wait; DROP SCHEMA probe CASCADE")
    return {}


def slow_commit(context):
    write("DROP TRIGGER slow_commit ON exams" if context.get("drop") else
          "CREATE CONSTRAINT TRIGGER slow_commit AFTER INSERT ON exams DEFERRABLE INITIALLY DEFERRED "
          "FOR EACH ROW EXECUTE FUNCTION probe.hold_commit()")
    return {}


def one_write(context):
    with browser_for(context, context["host"]) as browser:
        return dict(status=submit(browser, context, context["name"]).status_code)


def guard_login(context):
    auth.make_staff(AuthService(engine()), OFFICER, ["ADMIN"])
    with client(context["host"]) as browser:
        sign_in(browser, OFFICER)
        return dict(session=browser.headers["Cookie"].split("=", 1)[1])


def guard_save(context):
    with browser_for(context, context["host"]) as browser:
        data = intake.intake(browser, "BIOPSY", "T-4BG1", day=DAY)
        saved(intake.send(browser, intake.REGISTER, data))
    return {}


def guard_compare(context):
    """별도 읽기 연결에서 전체 건수와 접수·요청·감사 대상·담당자를 함께 대조한다."""
    with engine().connect() as db:
        db.exec_driver_sql("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
        assert db.exec_driver_sql("SELECT current_user").scalar_one() == "nexus_backup"
        counts = db.exec_driver_sql("""
            SELECT (SELECT count(*) FROM exams), (SELECT count(*) FROM form_events WHERE phase='DONE'),
                   (SELECT count(*) FROM access_logs WHERE action='CREATE'),
                   (SELECT count(*) FROM patients), (SELECT count(*) FROM lab_cases),
                   (SELECT count(*) FROM ledger_exports)""").one()
        n = int(context["saved"])
        assert tuple(counts) == (n, n, n, n, 0, 0)
        found = db.exec_driver_sql("""
            SELECT p.chart_no, e.exam_date::text, e.kind, e.procedure_type,
                   sp.specimen_count, s.username, a.action, a.target_type, a.outcome
            FROM exams e JOIN patients p ON p.id=e.patient_id
            JOIN specimens sp ON sp.exam_id=e.id
            JOIN form_events f ON f.result_id=e.id AND f.phase='DONE' AND f.operation=e.kind
            JOIN staff s ON s.id=f.actor_id
            JOIN access_logs a ON a.actor_id=s.id AND a.subject_ref=p.chart_no AND a.action='CREATE'
            WHERE e.source='MANUAL'""").all()
        assert [tuple(row) for row in found] == [cases.GUARD_ENTRY] * n
    assert AccessLogger(engine()).verify()["ok"]
    return dict(saved=n, audited=n)


def main_write(context):
    """관리 계정으로 뜬 main의 접수. 표 이름이 같아 DB가 막지 않으면 저장된다."""
    with browser_for(context, context["host"]) as browser:
        try:
            data = dict(intake_id=str(uuid4()), chart_no=context["chart"], patient_name="테스트혈액", received_date=DAY,
                        exam_kinds=["일반검진6종"], sex="F", age="45", csrf_token=csrf_for(context["session"]))
            return dict(status=browser.post("/lab/cases", data=data, follow_redirects=False).status_code)
        except httpx.TransportError:
            return dict(status=0)


def sneaked(context):
    """마지막 확인을 통과한 직후 커밋 전에 들어온 앱 연결. 이 틈은 조회로는 볼 수 없어 표 권한 회수가 막아야 한다."""
    app = engine("nexus_app", context["password"])
    original, calls, late = cutover.require_quiet, [], []

    def checked(db, wait=0):
        original(db, wait)
        calls.append(1)
        if len(calls) == 2:
            late.append(app.connect())

    cutover.require_quiet = checked
    owner = engine(options="-c default_transaction_read_only=off")
    try:
        done = cutover.close(owner, context["from"], context["to"], 5)
    finally:
        cutover.require_quiet = original
    codes = []
    with late[0] as db:
        for sql in ("UPDATE lab_cases SET version=version", "SELECT count(*) FROM patients",
                    "INSERT INTO ledger_handoffs DEFAULT VALUES"):
            db.exec_driver_sql("SET default_transaction_read_only = off")
            db.commit()
            try:
                db.exec_driver_sql(sql)
            except DBAPIError as error:
                codes.append(error.orig.sqlstate)
            db.rollback()
        # 들어온 연결은 끊지 않는다. 남아 있는 동안 이관도 시작하지 않는다.
        try:
            cutover.migrate(owner, done, 0)
        except cutover.CutoverStop as stop:
            codes.append(str(stop))
    assert codes == ["42501"] * 3 + ["APP_CONNECTED"], codes
    return done


def damage(context):
    write(context["sql"])
    return {}


def prepared(context):
    if context.get("finish"):
        with engine(options="-c default_transaction_read_only=off").connect() as db:
            db.execution_options(isolation_level="AUTOCOMMIT").exec_driver_sql("ROLLBACK PREPARED 'probe'")
    else:
        with engine().connect() as db:
            db = db.execution_options(isolation_level="AUTOCOMMIT")
            for sql in ("BEGIN", "LOCK TABLE lab_cases IN ROW EXCLUSIVE MODE", "PREPARE TRANSACTION 'probe'"):
                db.exec_driver_sql(sql)
    return {}


def closed_reader(_):
    """닫힌 동안에도 독립 대조와 백업은 읽을 수 있고, 어느 계정의 기본 연결도 쓰지 못한다."""
    with engine().connect() as db:
        try:
            db.exec_driver_sql("UPDATE lab_cases SET version=version")
        except DBAPIError as error:
            return dict(code=error.orig.sqlstate)
    raise AssertionError


MODES = {f.__name__: f for f in (
    state, audit_prefix, seed, late_writes, compare, resume, excel_blocked, refused_login, install_gate, gate,
    remove_gate, slow_commit, one_write, main_write, sneaked, damage, prepared, closed_reader,
    guard_login, guard_save, guard_compare)}


def main(mode):
    project = os.getenv("SYNTHETIC_CUTOVER_PROJECT", "")
    with engine(database=None).connect() as db:
        cluster = db.scalar(text("SELECT current_setting('cluster_name')"))
    if not re.fullmatch("nx-cutover-[a-f0-9]{12}", project) or not cluster.startswith(project + "-"):
        raise RuntimeError("SYNTHETIC_STACK_REQUIRED")
    print(json.dumps(MODES[mode](json.load(sys.stdin))))


if __name__ == "__main__":
    try:
        main(sys.argv[1])
    except Exception as error:
        # 합성 자료라도 예외 원문은 옮기지 않는다.
        places = [f"{f.name}:{f.lineno}" for f in traceback.extract_tb(error.__traceback__)
                  if "/scripts/" in f.filename or "/tests/" in f.filename]
        print("CUTOVER_PROBE_FAILED", type(error).__name__, *places, file=sys.stderr)
        raise SystemExit(1) from None
