"""A42. 사전 원장과 별도 읽기 계정으로 목록에서 사라진 값과 보존할 기록을 구별한다."""

from dataclasses import asdict
from datetime import timedelta
from html import unescape
from itertools import combinations
import json
from urllib.parse import unquote

from fastapi.encoders import jsonable_encoder

from app.kernel.tasks import Candidate, TaskEngine
from ledger_helpers import incomplete_exam
from test_auth_access_log import client_for, csrf, login, make_staff


ROLES = ("NURSE", "ADMIN", "DOCTOR", "PRIVACY_OFFICER")
NOTES = ('A42-OLD-합성<&"', 'A42-DONE-합성<&"', 'A42-DISMISS-합성<&"')


def assert_private(response, code):
    assert response.status_code == code
    # 원문·숨은 속성·리다이렉트·오류 본문·렌더링 전 문맥을 모두 확인한다.
    assert b"A42-" not in response.content
    for surface in (response.text, repr(response.headers), repr(getattr(response, "context", None))):
        decoded = unquote(unescape(surface))
        assert "A42-" not in decoded and "resolution_note" not in decoded


def check_list(client, page, group, visible, ids, counts, bucket, now, follow_links):
    rows = page.context["rows"]
    wanted = {k for k, v in visible.items() if v[1] == bucket or
              (bucket == "open" and v[2] == "OPEN")}
    assert page.context["counts"] == counts
    assert len(rows) == len(wanted)
    assert {r["task"].id for r in rows} == {ids[k] for k in wanted}
    assert ("이 조건의 할 일이 없습니다" in page.text) == (not wanted)
    encoded = json.dumps(jsonable_encoder(rows))
    assert "A42-" not in encoded and "resolution_note" not in encoded
    subjects = {ids[k]: k for k in wanted}
    for row in rows:
        task = row["task"]
        assert "resolution_note" not in asdict(task) and not hasattr(task, "resolution_note")
        key = subjects[task.id]
        role, _, status, by, _, path = visible[key]
        assert (task.assignee_role, task.status, task.resolved_by) == (role, status, by)
        assert task.resolved_at == (None if status == "OPEN" else now)
        can_close = status == "OPEN" and role in group
        assert row["can_close"] == can_close
        assert (f'action="/tasks/{task.id}/close"' in page.text) == can_close
        assert row["source"] == (f"{path}?selected_id={key}" if path else None)
        if path:
            assert f'href="{row["source"]}"' in page.text
            if follow_links:
                detail = client.get(row["source"])
                assert_private(detail, 200)
                assert detail.context["selected"].id == key
        else:
            assert str(key) not in page.text
    return len(wanted)


def test_task_privacy(pair):
    app = pair.a.client.app
    service, now = pair.a.service, pair.clock.now()
    # 같은 차트·날짜의 반복 회차도 별개다. 목록 조회 전에 역할·기한·종결 기대값을 고정한다.
    old, done, dismissed, overdue, today, pending = [
        service.register(kind, "T-0042", "합성목록", now.date(),
                         **(dict(procedure_type="stomach", specimen_count="2") if kind == "BIOPSY" else {}))
        for kind in ("BIOPSY", "BIOPSY", "CLO", "BIOPSY", "STOOL", "CLO")]
    missing = incomplete_exam(service, now.date())
    expected = {
        old: ("NURSE", "done", "DONE", "oldshift", NOTES[0], "/dashboard"),
        done: ("NURSE", "done", "DONE", "shift0", NOTES[1], "/dashboard"),
        dismissed: ("ADMIN", "done", "DISMISSED", "shift1", NOTES[2], "/clo"),
        overdue: ("NURSE", "overdue", "OPEN", None, "", "/dashboard"),
        today: ("DOCTOR", "today", "OPEN", None, "", "/fobt"),
        pending: ("ADMIN", "pending", "OPEN", None, "", "/clo"),
        missing: ("NURSE", "done", "AUTO_RESOLVED", None, "", None),
    }
    # 합성 기한을 주입한다. DB 저장·자동 해소·조회·권한·감사는 실제 경로를 사용한다.
    rules = {"NURSE": "PATH.L01", "ADMIN": "PATH.L02", "DOCTOR": "PATH.L03"}
    due = {"done": -1, "overdue": -1, "today": 0, "pending": 1}
    candidates = [Candidate(rules[role], "exam", key, "synthetic", now + timedelta(days=due[bucket]))
                  for key, (role, bucket, *_) in expected.items()]
    engine = TaskEngine(service.tasks.store, service.tasks.book, lambda _: candidates, pair.clock)
    assert engine.run().created_count == len(expected)

    def read(sql, params=()):
        with pair.reader.connect() as db:
            return db.exec_driver_sql(sql, params).all()

    ids = dict(read("SELECT subject_id,id FROM tasks"))
    assert ids.keys() == expected.keys() and len(set(ids.values())) == len(expected)
    engine.close(ids[old], "DONE", "oldshift", NOTES[0])
    assert read("SELECT resolution_note FROM tasks WHERE status='DONE'") == [(NOTES[0],)]
    missing_url = f"/dashboard?selected_id={missing}"
    view = pair.a.client.get("/tasks?scope=all")
    assert_private(view, 200)
    assert missing_url not in view.text and "원본 업무를 찾을 수 없습니다" in view.text
    detail = pair.a.client.get(missing_url)
    assert_private(detail, 200)
    assert detail.context["selected"].id == missing
    assert "검체 근거 누락" in detail.text and "읽기 전용" in detail.text
    assert service.tasks.run({missing}).resolved_count == 1
    for field in ("bucket", "scope"):
        assert_private(pair.a.client.get("/tasks", params={field: NOTES[0]}), 422)

    def close(client, key, status, note, code):
        response = client.post(f"/tasks/{ids[key]}/close", data=dict(
            status=status, note=note, csrf_token=csrf(client), bucket="overdue", scope="all"),
            follow_redirects=False)
        assert_private(response, code)
        if code == 303:
            assert response.headers["location"] == "/tasks?bucket=overdue&scope=all&notice=closed"
            assert_private(client.get(response.headers["location"]), 200)

    roles = [r for count in range(1, 5) for r in combinations(ROLES, count)]
    staff = [make_staff(app.state.auth, f"shift{i}", list(group)) for i, group in enumerate(roles)]
    for i, key in enumerate((done, dismissed)):
        with client_for(app) as client:
            assert login(client, f"shift{i}").status_code == 303
            if i == 0:
                close(client, dismissed, "DONE", "A42-DENIED", 403)
            else:
                close(client, key, "DISMISSED", " ", 422)
            close(client, key, expected[key][2], expected[key][4], 303)
            close(client, key, "DONE", "A42-REPLAY", 409)

    lists = []
    for i, group in enumerate(roles):
        with client_for(app) as client:
            assert login(client, f"shift{i}").status_code == 303
            home = client.get("/")
            assert_private(home, 200)
            allowed = group != ("PRIVACY_OFFICER",)
            assert ('href="/tasks"' in home.text) == allowed
            for scope in ("mine", "all"):
                visible = {k: v for k, v in expected.items() if scope == "all" or v[0] in group}
                counts = {b: sum(v[1] == b for v in visible.values()) for b in due}
                if scope == "mine":
                    assert home.context.get("task_counts") == (counts if allowed else None)
                for bucket in ("open", *due):
                    page = client.get(f"/tasks?scope={scope}&bucket={bucket}")
                    assert_private(page, 200 if allowed else 403)
                    if not allowed:
                        continue
                    follow = i == 0 and scope == "all" and bucket in ("open", "done")
                    count = check_list(client, page, group, visible, ids, counts, bucket, now, follow)
                    lists.append((staff[i], count))

    saved = read("SELECT id,subject_id,assignee_role,status,resolved_by,resolution_note,resolved_at FROM tasks")
    assert len(saved) == len(expected)
    assert set(saved) == {(ids[k], k, role, status, by, note, None if status == "OPEN" else now)
                          for k, (role, _, status, by, note, _) in expected.items()}
    assert read("SELECT count(*) FROM specimens") == [(6,)]
    assert read("SELECT count(*) FROM specimens WHERE exam_id = %s", (missing,)) == [(0,)]
    assert read("SELECT actor_id,action,outcome,detail_count FROM access_logs "
                "WHERE target_type='task_close' ORDER BY sequence_no") == [
        (staff[0], "DENIED", "DENIED", None), (staff[0], "UPDATE", "OK", 1), (staff[1], "UPDATE", "OK", 1)]
    assert read("SELECT actor_id,detail_count FROM access_logs WHERE target_type='task_list' "
                "AND action='LIST' AND outcome='OK' ORDER BY sequence_no") == [
        (pair.a.actor, 6), (staff[0], 2), (staff[1], 1), *lists]
    assert "A42-" not in repr(read("SELECT * FROM access_logs"))
