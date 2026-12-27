"""공유 연결·savepoint·요청별 격리와 commit 실패를 실제 시험 DB에서 확인한다."""

from concurrent.futures import ThreadPoolExecutor
from contextvars import copy_context
from threading import Barrier

import pytest
from sqlalchemy import create_engine, event, text
from sqlalchemy.exc import DBAPIError

from app.kernel.database import after_commit, connection, on_rollback, track_outcome, transaction
from app.modules.endoscopy_pathology.ledger_db import database_url


@pytest.fixture
def engine():
    engine = create_engine(database_url())
    yield engine
    engine.dispose()


def test_nested_database_error_rolls_back_only_its_savepoint(engine):
    with transaction(engine) as outer:
        with connection(engine) as reader:
            assert reader is outer
        with pytest.raises(DBAPIError):
            with transaction(engine) as nested:
                assert nested is outer
                nested.execute(text("SELECT 1 / 0"))
        assert outer.execute(text("SELECT 1")).scalar_one() == 1


def test_concurrent_work_uses_separate_connections(engine):
    barrier = Barrier(2)

    def worker():
        with transaction(engine) as outer:
            barrier.wait(timeout=10)
            with connection(engine) as reader:
                assert reader is outer
                return reader.execute(text("SELECT pg_backend_pid()")).scalar_one()

    with ThreadPoolExecutor(max_workers=2) as executor:
        futures = [executor.submit(worker) for _ in range(2)]
        assert len({future.result(timeout=15) for future in futures}) == 2


def test_different_engine_cannot_escape_the_current_transaction(engine):
    other = create_engine(database_url())
    try:
        with transaction(engine):
            with pytest.raises(RuntimeError, match="TRANSACTION_ENGINE_MISMATCH"):
                with transaction(other):
                    pytest.fail("다른 엔진을 열면 안 됩니다")
    finally:
        other.dispose()


def test_rollback_actions_follow_their_savepoint_and_outer_transaction(engine):
    undone = []
    with pytest.raises(ValueError):
        with transaction(engine):
            on_rollback(lambda: undone.append("outer"))
            with pytest.raises(ValueError):
                with transaction(engine):
                    on_rollback(lambda: undone.append("inner"))
                    raise ValueError("SYNTHETIC_INNER_FAILURE")
            assert undone == ["inner"]
            raise ValueError("SYNTHETIC_OUTER_FAILURE")
    assert undone == ["inner", "outer"]


def test_after_commit_skips_failed_savepoint_and_never_undoes_committed_work(engine):
    events = []
    with pytest.raises(RuntimeError, match="TRANSACTION_REQUIRED"):
        after_commit(engine, lambda: events.append("outside"))

    def publish():
        with transaction(engine) as new:
            assert new is not outer
        events.append("publish")
        raise ValueError("SYNTHETIC_PUBLISH_FAILURE")

    with pytest.raises(ValueError, match="SYNTHETIC_PUBLISH_FAILURE"):
        with transaction(engine) as outer:
            on_rollback(lambda: events.append("undo"))
            with pytest.raises(ValueError):
                with transaction(engine):
                    after_commit(engine, lambda: events.append("discarded"))
                    raise ValueError()
            with transaction(engine):
                after_commit(engine, publish)
            assert not events
    assert events == ["publish"]


def test_commit_failure_runs_cleanup_and_releases_the_context(engine):
    undone = []

    def fail_commit(connection):
        raise RuntimeError("SYNTHETIC_COMMIT_FAILURE")

    event.listen(engine, "commit", fail_commit)
    try:
        with pytest.raises(RuntimeError, match="SYNTHETIC_COMMIT_FAILURE"):
            with transaction(engine):
                on_rollback(lambda: undone.append("cleanup"))
                after_commit(engine, lambda: undone.append("unexpected"))
    finally:
        event.remove(engine, "commit", fail_commit)
    assert undone == ["cleanup"]
    with connection(engine) as reader:
        assert reader.execute(text("SELECT 1")).scalar_one() == 1


@pytest.mark.parametrize("fault,rejected", [
    ("RAISE EXCEPTION 'SYNTHETIC';", True),
    ("RAISE unique_violation;", True),
    ("RAISE serialization_failure;", False),  # 분류하지 않은 거부는 결과 불명으로 남긴다.
    ("PERFORM pg_terminate_backend(pg_backend_pid()); PERFORM pg_sleep(1); RETURN NEW;", False),
])
def test_commit_error_is_cancelled_only_when_postgres_says_so(engine, fault, rejected):
    with engine.begin() as db:
        db.exec_driver_sql("CREATE TABLE outcome_probe(id int)")
        db.exec_driver_sql(f"CREATE FUNCTION outcome_fail() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN {fault} END; $$")
        db.exec_driver_sql("CREATE CONSTRAINT TRIGGER outcome_fail AFTER INSERT ON outcome_probe "
                           "DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION outcome_fail()")
    try:
        outcome = track_outcome()
        with pytest.raises(DBAPIError):
            with transaction(engine) as db:
                db.exec_driver_sql("INSERT INTO outcome_probe VALUES (1)")
        assert outcome.nothing_saved is rejected and outcome.unknown is not rejected
        with connection(engine) as reader:
            assert reader.exec_driver_sql("SELECT count(*) FROM outcome_probe").scalar_one() == 0
    finally:
        with engine.begin() as db:
            db.exec_driver_sql("DROP TABLE outcome_probe")
            db.exec_driver_sql("DROP FUNCTION outcome_fail()")


def test_outcome_needs_a_confirmed_rollback_and_no_earlier_commit(engine):
    def fail():
        with transaction(engine) as db:
            db.exec_driver_sql("SELECT 1")
            raise ValueError("SYNTHETIC")

    outcome = track_outcome()
    assert not outcome.nothing_saved  # 아무 근거가 없으면 결과 불명
    with ThreadPoolExecutor(1) as pool:
        # 스레드풀처럼 복사된 문맥에서도 같은 요청의 결과로 남는다.
        with pytest.raises(ValueError):
            pool.submit(copy_context().run, fail).result()
    assert outcome.nothing_saved
    with transaction(engine):
        pass
    assert not outcome.nothing_saved

    outcome = track_outcome()
    with pytest.raises(DBAPIError):
        with transaction(engine) as db:
            db.exec_driver_sql("SELECT pg_terminate_backend(pg_backend_pid())")
    assert outcome.unknown and not outcome.nothing_saved

    outcome = track_outcome()
    with pytest.raises(ValueError):
        with transaction(engine):
            after_commit(engine, lambda: int("x"))
    assert outcome.committed and not outcome.nothing_saved
