"""4B: 이관 전 접속 확인과 단계 근거의 판정. 실제 역할·구버전 서버·이관은 cutover_rehearsal이 새 PG16에서 확인한다."""

from io import StringIO
import json

from alembic.script import ScriptDirectory
import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.pool import NullPool

from app.modules.endoscopy_pathology.ledger_db import database_url
from app.schema_check import HEAD
from scripts import cutover_cases as cases
from scripts import migration_cutover as cutover
from scripts.prepare_db import APPEND, CHILDREN, EDIT, INSERT, TABLES, VERSION_TABLES, app_grants
import test_auth_access_log as auth


engine, clean = auth.engine, auth.clean
CORRECTIONS, FORMS, HOLDS = "0010_corrections", "0009_form_events", "0008_lab_holds"


def receipt(**changes):
    return dict({"status": "CLOSED", "cluster": "nx-cutover-000000000000-chain", "from": CORRECTIONS, "to": HEAD,
                 "version": CORRECTIONS, "rows": {"staff": [1, "0" * 32]}, "audit": [3, "0" * 64],
                 "reissued": False, "decision": "HOLD_EXCEL"}, **changes)


@pytest.fixture
def single(clean):
    """풀에 남은 연결이 접속 수에 섞이지 않는 연결."""
    clean.dispose()
    other = create_engine(database_url(), poolclass=NullPool)
    yield other
    other.dispose()


def test_steps_follow_the_existing_migration_chain():
    script = ScriptDirectory.from_config(auth.alembic_config())
    for start, target in cutover.STEPS - {(cutover.EMPTY, HEAD), (cutover.SAME, cutover.SAME), (HEAD, HEAD)}:
        assert script.get_revision(target).down_revision == start
    versions = [version for _, version in cases.STAGES]
    assert set(zip(versions, versions[1:])) == cutover.STEPS - {(cutover.EMPTY, HEAD), (HEAD, HEAD)}


def test_grants_at_head_are_the_same_table_as_before():
    def names(*lists):
        return set(", ".join(lists).split(", "))

    assert app_grants(HEAD) == {"SELECT": names(TABLES), "INSERT": names(APPEND, INSERT, "staff_roles", EDIT, CHILDREN),
                                "UPDATE": names(EDIT, CHILDREN), "DELETE": names("staff_roles", CHILDREN)}
    for version in (HOLDS, FORMS, CORRECTIONS):
        granted = app_grants(version)
        assert granted["SELECT"] == names(VERSION_TABLES[version])
        assert set().union(*granted.values()) == granted["SELECT"]
        assert not granted["UPDATE"] & names(APPEND) and not granted["DELETE"] & names(APPEND)


@pytest.mark.parametrize("changes", [
    {"status": "OPENED_FOR_CHECK"}, {"from": HOLDS}, {"to": CORRECTIONS, "from": HEAD}, {"version": HEAD}, {"rows": []},
    {"rows": {"staff": [1]}}, {"rows": {"staff": ["1", "x"]}}, {"audit": 3}, {"audit": ["3", "x"]}, {"cluster": None}, {"reissued": 0}, {"extra": 1}])
def test_broken_receipts_stop_without_echo(changes):
    with pytest.raises(cutover.CutoverStop) as stop:
        cutover.read_receipt(json.dumps(receipt(**changes)))
    assert str(stop.value) == "INVALID_RECEIPT"


@pytest.mark.parametrize("raw", ["", "[]", "null", "{", '{"status": "CLOSED"}'])
def test_missing_receipt_stops(raw):
    with pytest.raises(cutover.CutoverStop, match="^INVALID_RECEIPT$"):
        cutover.read_receipt(raw)


def test_receipt_binds_the_version_that_may_be_opened(single):
    closed = cutover.read_receipt(json.dumps(receipt()))
    # DB를 열기 전에 멈춘다. 이관하지 않은 근거로 새 버전을, 이관한 근거로 옛 버전을 열 수 없다.
    for before, version in ((closed, HEAD), (receipt(status="MIGRATED", version=HEAD), CORRECTIONS),
                            (receipt(**{"from": cutover.EMPTY, "version": cutover.EMPTY}), cutover.EMPTY)):
        with pytest.raises(cutover.CutoverStop, match="^VERSION_MISMATCH$"):
            cutover.open_app(single, before, version, "x" * 32, 0)
    for password in ("", "short", "가" * 32, "x" * 23 + " "):
        with pytest.raises(cutover.CutoverStop, match="^NEW_APP_PASSWORD_REQUIRED$"):
            cutover.open_app(single, closed, CORRECTIONS, password, 0)


def test_other_databases_are_refused_before_any_change(single, monkeypatch):
    monkeypatch.setenv("SYNTHETIC_CUTOVER_PROJECT", "nx-cutover-000000000000")
    for step in (lambda: cutover.close(single, CORRECTIONS, HEAD, 0), lambda: cutover.migrate(single, receipt(), 0),
                 lambda: cutover.open_app(single, receipt(), CORRECTIONS, "x" * 32, 0)):
        with pytest.raises(cutover.CutoverStop, match="^SYNTHETIC_CUTOVER_REQUIRED$"):
            step()
    with single.connect() as db:
        assert not cutover.sealed(db)


def test_reconnect_after_the_first_look_is_seen_in_the_same_transaction(single):
    with single.begin() as db:
        assert cutover.connection_fault(db) is None
        with single.connect() as other:
            other.exec_driver_sql("SELECT 1")
            assert cutover.connection_fault(db) == "OTHER_CLIENT_CONNECTED"
            with pytest.raises(cutover.CutoverStop, match="^OTHER_CLIENT_CONNECTED$"):
                cutover.require_quiet(db, 0.3)
            assert other.exec_driver_sql("SELECT 1").scalar_one() == 1  # 남의 연결을 끊지 않는다.
        cutover.require_quiet(db, 5)


def test_connection_count_without_full_visibility_is_not_zero(single):
    with single.connect() as db, db.begin() as attempt:
        db.exec_driver_sql("CREATE ROLE synthetic_reader")
        db.exec_driver_sql("SET LOCAL ROLE synthetic_reader")
        assert cutover.connection_fault(db) == "CONNECTIONS_UNREADABLE"
        attempt.rollback()


def test_password_reuse_is_found_from_the_stored_verifier(single):
    with single.connect() as db:
        verifier = db.connection.driver_connection.pgconn.encrypt_password(
            b"synthetic-old-password-01", b"nexus_app", b"scram-sha-256").decode()
    assert cutover.same_password(verifier, "synthetic-old-password-01")
    assert not cutover.same_password(verifier, "synthetic-new-password-02")
    assert not cutover.same_password(None, "synthetic-old-password-01")


@pytest.mark.parametrize("sql,code", [("SET LOCAL statement_timeout = 50; SELECT pg_sleep(5)", "TIME_LIMIT_EXCEEDED"),
                                      ("SELECT 1/0", "STEP_FAILED")])
def test_database_errors_become_fixed_codes(single, sql, code):
    with pytest.raises(DBAPIError) as error, single.begin() as db:
        db.exec_driver_sql(sql)
    assert cutover.cause(error.value) == code


def test_table_lock_wait_is_bounded(single, monkeypatch):
    monkeypatch.setattr(cutover, "LOCK_WAIT", "200ms")
    monkeypatch.setattr(cutover, "require_target", lambda db: "synthetic")
    with single.begin() as holder:
        holder.exec_driver_sql("LOCK TABLE lab_cases IN ROW EXCLUSIVE MODE")
        with pytest.raises(DBAPIError) as error, single.begin() as db:
            cutover.begin(db)
            cutover.lock_tables(db)
    assert cutover.cause(error.value) == "LOCK_WAIT_EXCEEDED"


def test_preparation_and_cutover_exclude_each_other(single, monkeypatch):
    monkeypatch.setattr(cutover, "require_target", lambda db: "synthetic")
    with single.begin() as preparing:
        preparing.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": cutover.PREPARE_LOCK})
        with single.begin() as db, pytest.raises(cutover.CutoverStop, match="^PREPARATION_IN_PROGRESS$"):
            cutover.begin(db)


def test_command_prints_only_a_fixed_code(monkeypatch, capsys):
    monkeypatch.setattr("sys.argv", ["migration_cutover", "migrate"])
    monkeypatch.setattr("sys.stdin", StringIO('{"MARKER": "합성표식"}'))
    with pytest.raises(SystemExit) as stop:
        cutover.main()
    assert str(stop.value) == "CUTOVER_STOPPED (INVALID_RECEIPT)" and not capsys.readouterr().out


def test_expected_ledger_never_closes_held_or_corrected_receipts():
    for stage in range(cases.LAST + 1):
        for resumed in (False, True):
            found = cases.ledger(stage, resumed=resumed)
            assert not any(closed and (reason or corrections) for closed, reason, corrections in found["receipts"].values())
            assert sum(bool(row[1]) for row in found["receipts"].values()) == stage + 1
