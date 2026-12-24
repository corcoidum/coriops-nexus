"""두 앱의 실제 업무 저장 직전·직후를 구분하는 합성 시험 제어점."""

from contextlib import contextmanager
from threading import Event

from sqlalchemy import event

from app.kernel.web import UserError
from test_intake_handoff import send


def change(staff, path, fields, target, commit):
    # 정상 업무 INSERT 뒤 저장을 거부해 동일 트랜잭션의 업무·감사 롤백을 확인한다.
    observed = []

    def inserted(db, cursor, sql, values, *args):
        if sql.startswith("INSERT INTO access_logs") and values["target_type"] == target:
            observed.append(values["actor_id"])
            if not commit:
                raise UserError("합성 동시 변경 취소", 409)

    event.listen(staff.engine, "after_cursor_execute", inserted)
    try:
        response = send(staff.client, path, fields)
    finally:
        event.remove(staff.engine, "after_cursor_execute", inserted)
    assert observed == [staff.actor]
    assert response.status_code == (303 if commit else 409)


@contextmanager
def pause_call(obj, method, *, after=False):
    # 한 앱의 특정 호출만 멈춘다. 다른 앱의 실제 SQL·HTTP와 COMMIT은 그대로 수행한다.
    from unittest.mock import patch

    entered, release = Event(), Event()
    original = getattr(obj, method)

    def paused(*args, **kwargs):
        if after:
            result = original(*args, **kwargs)
        entered.set()
        assert release.wait(20)
        return result if after else original(*args, **kwargs)

    with patch.object(obj, method, paused):
        try:
            yield entered
        finally:
            release.set()
