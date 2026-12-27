"""3C: 보류 회차의 새 종결을 DB가 거부하고, 보류 행과 성공 감사가 회차별로 한 행씩 이어진다."""

from concurrent.futures import ThreadPoolExecutor
from datetime import date
import time
from uuid import UUID, uuid4

from alembic import command
import pytest
from sqlalchemy.exc import DBAPIError

from app.modules.screening_lab.dashboard import LabDashboardService
from app.modules.screening_lab.store import PostgresLabStore
from app.schema_check import HEAD, guard_fault, version_fault
from scripts.backup_lab_check import hold_audits
import test_auth_access_log as auth
import test_corrections as corrections
import test_intake_handoff as intake


engine, clean, clock, parts, logged = auth.engine, auth.clean, auth.clock, auth.parts, intake.logged
send = intake.send
CLOSE = "UPDATE lab_cases SET checked_at=now(), checked_by='direct' WHERE id=%s"
HOLD = """INSERT INTO lab_holds(id, case_id, case_version, reason, held_by, created_at, updated_at)
          VALUES (gen_random_uuid(), %s, 4, 'CORRECTION', 'direct', now(), now())"""
TABLES = ("lab_cases", "lab_holds", "correction_events", "access_logs", "form_events", "tasks", "patients")


def rows(service):
    with service.engine.connect() as db:
        return {t: db.exec_driver_sql(f"SELECT to_jsonb(t) FROM {t} t ORDER BY id").scalars().all() for t in TABLES}


def pair(client, service, *, critical=False):
    """같은 차트·같은 날의 서로 다른 두 회차. 검토를 마쳐 바로 종결할 수 있는 버전 3이다."""
    keys = []
    for number in (1, 2):
        key, ref = uuid4(), f"TEST-LAB-3C{number}"
        auth.source_order(service.engine, key, ref)
        token = auth.csrf(client)
        assert auth.lab_intake(client, token, repeat=True, intake_id=str(key), report_ref=ref).status_code == 303
        assert auth.lab_result(client, token, key, report_ref=ref).status_code == 303
        choice = {"critical_items": ["AST"]} if critical else {"no_critical": "1"}
        assert send(client, f"/lab/cases/{key}/mark-critical", dict(version=2, **choice)).status_code == 303
        keys.append(key)
    return keys


def hold(client, key, version=3, reason="CORRECTION"):
    return send(client, f"/lab/cases/{key}/hold", dict(version=version, reason=reason, confirmed="1"))


def check(client, key, version):
    return send(client, f"/lab/cases/{key}/check", dict(version=version))


def audits(service, target="lab_hold"):
    with service.engine.connect() as db:
        return db.exec_driver_sql("SELECT id, subject_ref, outcome FROM access_logs WHERE target_type=%s "
                                  "ORDER BY sequence_no", (target,)).all()


def refused(error, state="23514"):
    assert error.value.orig.sqlstate == state
    if state == "23514":
        diagnosis = error.value.orig.diag
        # 실패한 행의 값이 DB 로그의 DETAIL로 나가지 않는다.
        assert diagnosis.message_primary == "LAB_CASE_HELD" and diagnosis.message_detail is None


def test_same_chart_receipts_are_told_apart_and_matched_one_to_one(logged):
    client, service = logged
    first, second = pair(client, service)
    assert hold(client, first).status_code == hold(client, second, reason="REVIEW_UNKNOWN").status_code == 303
    with service.engine.connect() as db:
        saved = db.exec_driver_sql("SELECT id, case_id, case_version FROM lab_holds ORDER BY created_at, id").all()
        assert hold_audits(db) == {"EXACT": 2}
    # 환자별 집계는 한 명, 개별 회차는 두 건이다.
    found = audits(service)
    assert {r.subject_ref for r in found} == {"T-L0101"} and len(found) == 2
    assert {(r.id, r.outcome) for r in found} == {(h.id, f"OK:{h.case_id}:{h.case_version}") for h in saved}
    assert {(h.case_id, h.case_version) for h in saved} == {(first, 4), (second, 4)}
    assert client.app.state.lab_service.alert_counts()["holds"] == 2
    before = len(audits(service, "lab_list"))
    assert client.get("/lab?stage=HELD").text.count("종결 보류") >= 2
    assert len(audits(service, "lab_list")) == before + 1
    # 같은 회차의 두 번째 보류는 거부되고 감사도 늘지 않는다.
    assert hold(client, first, 4).status_code == 409 and audits(service) == found


@pytest.mark.parametrize("table,action,when,timing", [
    ("lab_holds", "RETURN NULL;", "", "BEFORE INSERT"),
    ("lab_holds", "NEW.case_version := 99; RETURN NEW;", "", "BEFORE INSERT"),
    ("lab_holds", auth.FAIL, "", "BEFORE INSERT"),
    ("access_logs", "RETURN NULL;", "WHEN (NEW.target_type='lab_hold')", "BEFORE INSERT"),
    ("access_logs", auth.FAIL, "WHEN (NEW.target_type='lab_hold')", "BEFORE INSERT"),
    ("access_logs", auth.FAIL, "WHEN (NEW.target_type='lab_hold')", "COMMIT"),
    ("access_logs", "NEW.outcome := 'OK'; RETURN NEW;", "WHEN (NEW.target_type='lab_hold')", "BEFORE INSERT"),
    ("access_logs", "NEW.id := gen_random_uuid(); RETURN NEW;", "WHEN (NEW.target_type='lab_hold')", "BEFORE INSERT"),
    ("access_logs", "NEW.id := gen_random_uuid(); NEW.sequence_no := NEW.sequence_no + 1; "
     "INSERT INTO access_logs SELECT NEW.*; RETURN NULL;", "WHEN (NEW.target_type='lab_hold' AND pg_trigger_depth()=0)",
     "AFTER INSERT"),
], ids=["hold-omitted", "hold-version", "hold-failed", "audit-omitted", "audit-failed", "commit-failed",
        "audit-unlinked", "audit-other-id", "audit-duplicated"])
def test_incomplete_hold_leaves_nothing_and_can_be_retried(logged, table, action, when, timing):
    client, service = logged
    first, second = pair(client, service)
    before = rows(service)
    with auth.insert_fault(service.engine, table, action, when, timing):
        failed = hold(client, first)
    assert failed.status_code == 500 and "이번 제출은 저장되지 않았습니다" in failed.text
    assert "중지·보류가 걸리지 않았습니다" in failed.text
    assert not any(word in failed.text for word in ("LAB_HOLD", "T-L0101", "PRIVATE_LOGIN_FAILURE"))
    assert rows(service) == before
    assert hold(client, first).status_code == 303
    with service.engine.connect() as db:
        assert hold_audits(db) == {"EXACT": 1}
    assert check(client, first, 4).status_code == 409 and check(client, second, 3).status_code == 303


def test_previous_version_audit_is_never_guessed(logged):
    """이전 버전은 회차 없이 OK만 남겼다. 차트·직원·시각이 같아도 연결하지 않고 원문을 그대로 둔다."""
    client, service = logged
    first, second = pair(client, service)
    with service.engine.begin() as db:
        db.exec_driver_sql("UPDATE lab_cases SET version=4 WHERE id=%s", (first,))
        db.exec_driver_sql(HOLD, (first,))
    client.app.state.access_log.record(actor_id=None, actor_label="direct", client_ip="local", action="CREATE",
                                       target_type="lab_hold", subjects=["T-L0101"])
    old = audits(service)
    with service.engine.connect() as db:
        assert hold_audits(db) == {"HOLD_ONLY": 1, "UNLINKED": 1}
    assert hold(client, second).status_code == 303
    with service.engine.connect() as db:
        assert hold_audits(db) == {"EXACT": 1, "HOLD_ONLY": 1, "UNLINKED": 1}
    assert audits(service)[:1] == old and check(client, first, 4).status_code == 409


def test_database_refuses_a_close_that_the_app_failed_to_stop(logged, monkeypatch):
    client, service = logged
    first, second = pair(client, service)
    assert hold(client, first).status_code == 303
    before = rows(service)
    assert check(client, first, 4).status_code == 409
    original = PostgresLabStore.lock_for_check

    def unaware(self, key):
        case = original(self, key)
        object.__setattr__(case, "hold", None)
        return case

    monkeypatch.setattr(PostgresLabStore, "lock_for_check", unaware)
    failed = check(client, first, 4)
    assert failed.status_code == 500 and "이번 제출은 저장되지 않았습니다" in failed.text
    assert "LAB_CASE_HELD" not in failed.text and rows(service) == before
    assert check(client, second, 3).status_code == 303
    case = LabDashboardService(store=PostgresLabStore(service.engine)).case(second)
    assert case.checked_by == "firstshift" and case.stage == "DONE"


def test_existing_check_survives_and_cannot_be_rewritten_after_late_reply(logged):
    client, service = logged
    first, _ = pair(client, service)
    assert check(client, first, 3).status_code == 303
    assert hold(client, first, 4, "LATE_REPLY").status_code == 303
    before = rows(service)
    for change in ("checked_at=NULL", "checked_by=''", "checked_at=now(), checked_by='direct'"):
        with pytest.raises(DBAPIError) as error, service.engine.begin() as db:
            db.exec_driver_sql(f"UPDATE lab_cases SET {change} WHERE id=%s", (first,))
        refused(error)
    assert rows(service) == before


def test_held_receipt_still_reports_critical_and_keeps_correction_open(logged):
    client, service = logged
    first, second = pair(client, service, critical=True)
    assert hold(client, first).status_code == 303
    path = f"/corrections/lab/{first}"
    assert send(client, path, corrections.form(client, path, reason="HOLD", evidence="REPORT")).status_code == 303
    lab = client.app.state.lab_service
    assert lab.case(first).stage == "CRITICAL_PENDING" and lab.case(first).correction_pending
    for key, version in ((first, 5), (second, 3)):
        assert send(client, f"/lab/cases/{key}/report-critical",
                    dict(version=version, reported_items=["AST"])).status_code == 303
    held = lab.case(first)
    assert held.reported and held.hold and held.correction_pending and held.stage == "HOLD" and not held.checked_at
    assert check(client, first, 6).status_code == 409 and check(client, second, 4).status_code == 303
    with pytest.raises(DBAPIError) as error, service.engine.begin() as db:
        db.exec_driver_sql(CLOSE, (first,))
    refused(error)
    with service.engine.connect() as db:
        assert hold_audits(db) == {"EXACT": 1}


@pytest.mark.parametrize("level", ["READ COMMITTED", "REPEATABLE READ", "SERIALIZABLE"])
@pytest.mark.parametrize("outcome", ["commit", "rollback"])
@pytest.mark.parametrize("leader", ["hold", "close"])
def test_concurrent_hold_and_close_have_one_order(logged, leader, outcome, level):
    """버전 비교도 앱 잠금도 없는 두 연결이다. 뒤 쪽은 앞 쪽의 확정·취소를 기다린 뒤 판정된다."""
    client, service = logged
    first, second = pair(client, service)
    lead, follow = (HOLD, CLOSE) if leader == "hold" else (CLOSE, HOLD)

    def run():
        with service.engine.connect().execution_options(isolation_level=level) as db, db.begin():
            # 앞 쪽이 확정하기 전의 시점을 먼저 잡아 오래된 스냅샷으로도 통과하지 못하는지 본다.
            assert db.exec_driver_sql("SELECT count(*) FROM lab_holds").scalar_one() == 0
            db.exec_driver_sql(follow, (first,))

    with ThreadPoolExecutor(1) as pool, service.engine.connect() as gate, service.engine.connect() as watch:
        with gate.begin() as transaction:
            gate.exec_driver_sql(lead, (first,))
            job = pool.submit(run)
            deadline = time.monotonic() + 10
            while not watch.exec_driver_sql("SELECT EXISTS(SELECT FROM pg_locks WHERE NOT granted)").scalar_one():
                assert not job.done() and time.monotonic() < deadline
                time.sleep(0.01)
            # 같은 차트의 다른 회차는 기다리지 않는다.
            with service.engine.begin() as other:
                other.exec_driver_sql("SET LOCAL lock_timeout = '1s'")
                assert other.exec_driver_sql(CLOSE, (second,)).rowcount == 1
            if outcome == "rollback":
                transaction.rollback()
        if outcome == "rollback" or (leader == "close" and level == "READ COMMITTED"):
            job.result(timeout=10)
        else:
            with pytest.raises(DBAPIError) as error:
                job.result(timeout=10)
            refused(error, "23514" if level == "READ COMMITTED" else "40001")
    with service.engine.connect() as db:
        closed, held = db.exec_driver_sql("""SELECT l.checked_at IS NOT NULL, h.id IS NOT NULL
            FROM lab_cases l LEFT JOIN lab_holds h ON h.case_id=l.id WHERE l.id=%s""", (first,)).one()
    expected = {("hold", "commit"): (False, True), ("hold", "rollback"): (True, False),
                ("close", "rollback"): (False, True),
                ("close", "commit"): (True, level == "READ COMMITTED")}[leader, outcome]
    assert (closed, held) == expected


def test_non_owner_role_meets_the_same_guard(logged):
    client, service = logged
    first, second = pair(client, service)
    assert hold(client, first).status_code == 303
    with service.engine.connect() as db, db.begin() as transaction:
        # 역할과 권한은 이 트랜잭션에서만 있다. 실제 nexus_app 로그인은 격리 리허설이 확인한다.
        db.exec_driver_sql("CREATE ROLE synthetic_app NOLOGIN")
        db.exec_driver_sql("GRANT SELECT, INSERT ON lab_holds TO synthetic_app")
        db.exec_driver_sql("GRANT SELECT, UPDATE ON lab_cases TO synthetic_app")
        db.exec_driver_sql("SET LOCAL ROLE synthetic_app")
        assert db.exec_driver_sql(CLOSE, (second,)).rowcount == 1
        assert db.exec_driver_sql("UPDATE lab_cases SET version=version+1 WHERE id=%s", (first,)).rowcount == 1
        with pytest.raises(DBAPIError) as error, db.begin_nested():
            db.exec_driver_sql("ALTER TABLE lab_cases DISABLE TRIGGER lab_cases_held_no_close")
        refused(error, "42501")
        with pytest.raises(DBAPIError) as error, db.begin_nested():
            db.exec_driver_sql(CLOSE, (first,))
        refused(error)
        transaction.rollback()


@pytest.mark.parametrize("ddl,fault", [
    ("SELECT 1", None),
    ("ALTER TABLE form_events ENABLE ALWAYS TRIGGER form_events_no_update", None),
    ("ALTER TABLE form_events DISABLE TRIGGER form_events_no_update", "FORM_EVENTS_TRIGGER_DISABLED"),
    ("ALTER TABLE form_events ENABLE REPLICA TRIGGER form_events_no_truncate", "FORM_EVENTS_TRIGGER_DISABLED"),
    ("DROP TRIGGER form_events_no_update ON form_events", "FORM_EVENTS_TRIGGER_MISSING"),
    ("DROP TRIGGER form_events_no_update ON form_events; CREATE TRIGGER form_events_no_update BEFORE DELETE "
     "ON form_events FOR EACH ROW EXECUTE FUNCTION coriops_append_only()", "FORM_EVENTS_TRIGGER_CHANGED"),
    ("ALTER TABLE form_events DROP CONSTRAINT uq_form_phase", "FORM_EVENTS_UNIQUE_MISSING"),
    ("ALTER TABLE form_events DROP CONSTRAINT uq_form_phase; "
     "ALTER TABLE form_events ADD UNIQUE (request_id)", "FORM_EVENTS_UNIQUE_MISSING"),
    ("ALTER TABLE lab_cases DISABLE TRIGGER lab_cases_held_no_close", "LAB_HOLD_TRIGGER_DISABLED"),
    ("DROP TRIGGER lab_holds_lock_case ON lab_holds", "LAB_HOLD_TRIGGER_MISSING"),
    # 그 버전에 아직 없는 보호는 요구하지 않는다.
    ("DROP TRIGGER lab_holds_lock_case ON lab_holds; UPDATE alembic_version SET version_num='0010_corrections'", None),
    ("DROP TRIGGER form_events_no_update ON form_events; UPDATE alembic_version SET version_num='0008_lab_holds'", None),
])
def test_guard_check_names_the_cause_for_the_current_version(clean, ddl, fault):
    with clean.connect() as db, db.begin() as transaction:
        for statement in ddl.split("; "):
            db.exec_driver_sql(statement)
        assert version_fault(db) is None and guard_fault(db) == fault
        transaction.rollback()


@pytest.mark.parametrize("ddl,fault", [
    ("INSERT INTO alembic_version VALUES ('0010_corrections')", "MULTIPLE_MIGRATION_VERSIONS"),
    ("DELETE FROM alembic_version", "MIGRATION_VERSION_MISSING"),
])
def test_version_check_never_chooses_a_row(clean, ddl, fault):
    with clean.connect() as db, db.begin() as transaction:
        db.exec_driver_sql(ddl)
        assert version_fault(db) == fault
        transaction.rollback()


def test_upgrade_from_0010_adds_only_the_guard_and_downgrade_keeps_it(logged):
    client, service = logged
    config = auth.alembic_config()
    catalog = """SELECT 'trigger', tgname::text FROM pg_trigger WHERE NOT tgisinternal
        UNION ALL SELECT 'function', proname::text FROM pg_proc WHERE pronamespace='public'::regnamespace
        UNION ALL SELECT contype::text, conrelid::regclass||' '||conname||' '||pg_get_constraintdef(oid) FROM pg_constraint
            WHERE connamespace='public'::regnamespace
        UNION ALL SELECT 'column', table_name||'.'||column_name||' '||data_type||' '||is_nullable
            FROM information_schema.columns WHERE table_schema='public'"""

    def shape():
        with service.engine.connect() as db:
            return set(db.exec_driver_sql(catalog).tuples())

    first, second = pair(client, service)
    command.downgrade(config, "0010_corrections")
    try:
        assert hold(client, first).status_code == 303
        saved, old = rows(service), shape()
    finally:
        command.upgrade(config, "head")
    assert rows(service) == saved
    assert shape() - old == {("trigger", "lab_cases_held_no_close"), ("trigger", "lab_holds_lock_case"),
                             ("function", "coriops_held_no_close"), ("function", "coriops_hold_locks_case")}
    assert not old - shape()
    with pytest.raises(DBAPIError, match="LAB_HOLDS_EXIST"):
        command.downgrade(config, "0010_corrections")
    with service.engine.connect() as db:
        assert db.exec_driver_sql("SELECT version_num FROM alembic_version").scalars().all() == [HEAD]
        assert guard_fault(db) is None
    assert rows(service) == saved and check(client, first, 4).status_code == 409


@pytest.mark.parametrize("target", ["lab_entry", "lab_result", "task_close"])
def test_known_gap_other_writes_survive_an_omitted_audit(logged, target):
    """영향 평가. 3C는 이 경로를 바꾸지 않았다. 고치면 이 시험의 기대값을 함께 바꾼다."""
    client, service = logged
    if target == "task_close":
        service.register("BIOPSY", "T-0910", "테스트할일", date(2026, 11, 4), procedure_type="stomach", specimen_count="1")
        service.tasks.run()
        auth.make_staff(client.app.state.auth, "gapnurse", ["NURSE"])
        assert auth.login(client, "gapnurse").status_code == 303
        task = next(t.id for t in service.tasks.store.tasks() if t.assignee_role == "NURSE")
    elif target == "lab_result":
        assert auth.ordered_intake(client, auth.csrf(client)).status_code == 303
    with auth.insert_fault(service.engine, "access_logs", "RETURN NULL;", f"WHEN (NEW.target_type='{target}')"):
        if target == "lab_entry":
            result = auth.ordered_intake(client, auth.csrf(client))
        elif target == "lab_result":
            result = auth.lab_result(client, auth.csrf(client), UUID(rows(service)["lab_cases"][0]["id"]))
        else:
            result = send(client, f"/tasks/{task}/close", dict(status="DONE", note="합성"))
    assert result.status_code == 303 and audits(service, target) == []
    saved = rows(service)
    assert {"lab_entry": len(saved["lab_cases"]) == 1, "lab_result": saved["lab_cases"] and
            saved["lab_cases"][0]["result_received"], "task_close": any(t["status"] == "DONE" for t in saved["tasks"])}[target]
