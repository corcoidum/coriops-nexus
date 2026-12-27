"""1B 합성 PostgreSQL. 서로 다른 앱과 로그인, 별도 SQL 연결로 쓰기와 감사 대조."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import date, datetime, timezone
import re
from threading import Barrier
import unicodedata
from uuid import uuid4

from alembic import command
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.exc import DBAPIError

from app.kernel.access_log import AccessLogger
from app.kernel.auth import Actor, AuthService
from app.kernel.form_requests import digest
from app.main import create_app
from app.modules.endoscopy_pathology.ledger_db import PostgresStore, database_url
from app.modules.endoscopy_pathology.manual_dashboard import ManualDashboardService
from app.schema_check import HEAD
from ledger_helpers import import_token, biopsy_row, request_fields, workbook_bytes
from pdf_helpers import pdf_bytes
import test_auth_access_log as fixtures


engine, clean, clock, parts = fixtures.engine, fixtures.clean, fixtures.clock, fixtures.parts
REGISTER = "/ledger/register"
HANDOFF = "/ledger/handoff"
LAB = "/lab/cases"


@contextmanager
def another(clock, username):
    other = create_engine(database_url())
    try:
        app = create_app(ManualDashboardService(clock=clock, store=PostgresStore(other)),
                         auth=AuthService(other, clock), access_log=AccessLogger(other, clock), synthetic_imports=True)
        with fixtures.client_for(app) as client:
            assert fixtures.login(client, username).status_code == 303
            yield client
    finally:
        other.dispose()


@pytest.fixture
def logged(parts):
    app, auth, logger, service = parts
    for name in ("firstshift", "secondshift"):
        fixtures.make_staff(auth, name, ["ADMIN"])
    with fixtures.client_for(app) as client:
        assert fixtures.login(client, "firstshift").status_code == 303
        yield client, service
    assert logger.verify()["ok"]


def intake(client, kind, chart="T-9111", day="2026-11-05"):
    path = LAB if kind == "LAB" else REGISTER
    data = dict(chart_no=chart, patient_name="합성대조", **request_fields(client, path, kind))
    if kind == "LAB":
        data.update(received_date=day, intake_id=str(uuid4()), exam_kinds=["일반검진6종"])
    else:
        data.update(exam_date=day, kind=kind)
        if kind == "BIOPSY":
            data.update(procedure_type="stomach", specimen_count="2")
    return data


def handoff(client, count="2"):
    return dict(registered_by="합성접수", handed_by="합성인계", receiver_name="합성수령",
                confirmed_count=count, **request_fields(client, HANDOFF))


def send(client, path, data):
    return client.post(path, data={**data, "csrf_token": fixtures.csrf(client)}, follow_redirects=False)


def race(path, *pairs):
    gate = Barrier(len(pairs), timeout=10)

    def submit(pair):
        client, data = pair
        token = fixtures.csrf(client)
        gate.wait()
        return client.post(path, data={**data, "csrf_token": token}, follow_redirects=False)

    with ThreadPoolExecutor(len(pairs)) as pool:
        return list(pool.map(submit, pairs))


def confirmation(response):
    assert response.status_code == 409
    return re.search(r'name="confirm_repeat" value="([^"]+)"', response.text).group(1)


def state(service):
    # 불변 비교는 응답이나 서비스 snapshot을 재사용하지 않는다.
    with service.engine.connect() as db:
        return [db.exec_driver_sql(f"SELECT to_jsonb(t) FROM {table} t ORDER BY id").all()
                for table in ("exams", "specimens", "ledger_handoffs", "lab_cases", "lab_orders")] + [
            db.exec_driver_sql("SELECT * FROM access_logs WHERE action IN ('CREATE','UPDATE') ORDER BY sequence_no").all(),
            db.exec_driver_sql("SELECT * FROM form_events WHERE phase='DONE' ORDER BY id").all()]


@pytest.mark.parametrize("kind", ["BIOPSY", "CLO", "STOOL", "LAB"])
def test_identical_post_race_restart_and_other_actor(logged, clock, kind):
    a, service = logged
    path = LAB if kind == "LAB" else REGISTER
    data = intake(a, kind)
    with another(clock, "secondshift") as b:
        assert send(b, path, data).status_code == 409
    with another(clock, "firstshift") as b:
        responses = race(path, (a, data), (b, data))
        assert [r.status_code for r in responses] == [303, 303]
        location = responses[0].headers["location"]
        assert responses[1].headers["location"] == location
    saved = state(service)
    assert len(saved[3 if kind == "LAB" else 0]) == len(saved[-2]) == len(saved[-1]) == 1
    [audit] = saved[-2]
    assert audit.action == "CREATE" and audit.outcome == "OK"
    assert audit.target_type == ("lab_entry" if kind == "LAB" else "ledger_entry")
    with another(clock, "firstshift") as restarted:
        assert send(restarted, path, data).headers["location"] == location
        changed = send(restarted, path, {**data, "patient_name": "테스트변경"})
        assert changed.status_code == 409
        assert all(v not in changed.text for v in ("합성대조", "테스트변경", data["chart_no"], data["request_id"]))
    with another(clock, "secondshift") as b:
        assert send(b, path, data).status_code == 409
    assert state(service) == saved


@pytest.mark.parametrize("kind", ["BIOPSY", "CLO", "STOOL", "LAB"])
def test_shift_race_and_explicit_repeat_with_stale_candidate_set(logged, clock, kind):
    a, service = logged
    path = LAB if kind == "LAB" else REGISTER
    with another(clock, "secondshift") as b:
        pairs = [(c, intake(c, kind)) for c in (a, b)]
        replies = race(path, *pairs)
        assert sorted(r.status_code for r in replies) == [303, 409]
        index = next(i for i, r in enumerate(replies) if r.status_code == 409)
        client, data = pairs[index]
        token = confirmation(replies[index])
        saved = state(service)
        assert len(saved[-2]) == len(saved[-1]) == 1
        assert confirmation(send(client, path, data)) == token
        assert send(client, path, {**data, "confirm_repeat": "yes"}).status_code == 409
        assert send(client, path, {**data, "confirm_repeat": token, "chart_no": "T-9112"}).status_code == 409
        stale = intake(a, kind)
        stale["confirm_repeat"] = confirmation(send(a, path, stale))
        assert state(service) == saved
        confirmed = {**data, "confirm_repeat": token}
        for _ in range(2):
            assert send(client, path, confirmed).status_code == 303
        assert send(a, path, stale).status_code == 409
        rows = state(service)
        assert len(rows[3 if kind == "LAB" else 0]) == len(rows[-2]) == len(rows[-1]) == 2
        if kind == "LAB":
            assert all(not row[0]["review_history"] and row[0]["version"] == 1 for row in rows[3])
        else:
            day = date(2026, 11, 5)
            paper = service.paper_rows("fobt" if kind == "STOOL" else "specimen", day, day)["rows"]
            assert len(paper) == 2
            if kind == "STOOL":
                assert [row["chart_no"] for row in paper] == ["T-9111"] * 2
                assert service.snapshot(ledger="fobt")["counts"]["RESULT_PENDING"] == 2
                assert service.snapshot()["pickup"]["pending_specimens"] == 0
                assert not rows[2]
                assert {str(r.result_id) for r in rows[-1]} == {row[0]["id"] for row in rows[0]}
                assert all(r.operation == "STOOL" for r in rows[-1])
                assert all(r.action == "CREATE" and r.outcome == "OK" for r in rows[-2])
            elif kind == "BIOPSY":
                assert [r["biopsy_text"] for r in paper] == ["Y · 2병"] * 2
                assert service.snapshot()["pickup"]["pending_specimens"] == 4
            else:
                assert [r["rut_done"] for r in paper] == ["Y"] * 2


@pytest.mark.parametrize("kind, label, summary", [
    ("BIOPSY", "조직검체 장부", "위내시경 조직검사 · 2병"),
    ("CLO", "CLO 대장", "RUT(CLO) 검사"),
    ("STOOL", "분변잠혈 대장", "분변잠혈 제출"),
    ("LAB", "혈액 장부", "일반검진6종 · 번호 대조 전"),
])
def test_repeat_displays_only_verified_candidates_with_view_permission(logged, clock, monkeypatch,
                                                                       kind, label, summary):
    client, service = logged
    path = LAB if kind == "LAB" else REGISTER
    assert send(client, path, intake(client, kind)).status_code == 303
    data = intake(client, kind)
    before = state(service)
    first = str(before[-1][0].result_id)
    warning = send(client, path, data)
    token = confirmation(warning)
    visible = warning.text.split('<section class="panel detail-body">')[1].split("<form")[0]
    assert all(v in visible for v in (label, "••9111", "원내 접수일 2026-11-05", f"회차 {first}",
                                       "새 접수 요청 · 미저장", summary))
    assert all(v not in visible for v in (data["chart_no"], data["patient_name"], data["request_id"], token))
    if kind == "LAB":
        assert f'입력한 원의뢰 회차 {data["intake_id"]}' in visible
    else:
        assert "검사 회차는 저장 후" in visible
    with service.engine.connect() as db:
        assert db.exec_driver_sql("SELECT count(*) FROM access_logs a JOIN patients p "
                                  "ON a.subject_ref=p.id::text WHERE action='LIST'").scalar_one() == 1
    with monkeypatch.context() as patch:
        can = Actor.can
        patch.setattr(Actor, "can", lambda self, key: key != "ledger.view" and can(self, key))
        for attempt in (data, {**data, "confirm_repeat": token}):
            denied = send(client, path, attempt)
            assert denied.status_code == 403 and first not in denied.text
    confirmed = {**data, "confirm_repeat": token}
    with another(clock, "secondshift") as other:
        denied = send(other, path, confirmed)
        assert denied.status_code == 409 and first not in denied.text
    changed = send(client, path, {**confirmed, "patient_name": "합성변경"})
    assert changed.status_code == 409 and first not in changed.text
    assert state(service) == before
    second = send(client, path, confirmed).headers["location"]
    assert send(client, path, confirmed).headers["location"] == second
    after = state(service)
    assert len(after[-1]) == len(after[-2]) == 2
    third = send(client, path, intake(client, kind))
    assert third.status_code == 409 and "기존 접수 2건" in third.text
    assert all(f"회차 {r.result_id}" in third.text for r in after[-1])


@pytest.mark.parametrize("kind", ["CLO", "BIOPSY"])
def test_result_form_and_selected_row_show_same_repeat_id(logged, kind):
    client, service = logged
    locations = []
    for _ in range(2):
        data = intake(client, kind)
        if kind == "BIOPSY":
            data["specimen_count"] = "5"
        if locations:
            data["confirm_repeat"] = confirmation(send(client, REGISTER, data))
        locations.append(send(client, REGISTER, data).headers["location"])
        if kind == "BIOPSY":
            assert send(client, HANDOFF, handoff(client, "5")).status_code == 303
    first, second = [url.split("selected_id=")[1].split("&")[0] for url in locations]
    page = client.get(locations[1]).text
    selected = page.split('<tr class="selected-row">')[1].split("</tr>")[0]
    assert f"회차 {second}" in selected and f"회차 {first}" not in selected
    assert page.count(f"회차 {first}") == 1 and page.count(f"회차 {second}") == 2
    path = f"/ledger/cases/{second}/receive"
    assert f"결과 입력 대상 · {second}" in page.split(f'action="{path}"')[1].split("</form>")[0]
    result = (dict(report_ref="T9899999", result_notation="H#1", site_summary="합성위치")
              if kind == "BIOPSY" else dict(result_notation="+"))
    assert send(client, path, result).status_code == 303
    with service.engine.connect() as db:
        assert db.exec_driver_sql("SELECT exam_id::text FROM exam_results").scalars().all() == [second]
        assert db.exec_driver_sql("SELECT count(*) FROM access_logs WHERE action='UPDATE' "
                                  "AND target_type='ledger_result'").scalar_one() == 1


def test_stool_requires_issued_key_for_correct_ledger_and_preserves_repeat(logged):
    client, service = logged
    data = intake(client, "STOOL")
    before = state(service)
    missing = {k: v for k, v in data.items() if k != "request_id"}
    assert send(client, REGISTER, missing).status_code == 422
    for key in [str(uuid4()), *(intake(client, k)["request_id"] for k in ("BIOPSY", "CLO", "LAB"))]:
        denied = send(client, REGISTER, {**data, "request_id": key})
        assert denied.status_code == 409
        assert all(v not in denied.text for v in (key, data["patient_name"], data["chart_no"]))
    assert send(client, REGISTER, {**data, "kind": "CLO"}).status_code == 409
    assert state(service) == before
    location = send(client, REGISTER, data).headers["location"]
    assert location.startswith("/fobt?selected_id=")
    repeat = intake(client, "STOOL")
    warning = send(client, REGISTER, repeat)
    repeat["confirm_repeat"] = confirmation(warning)
    assert 'href="/fobt"' in warning.text
    assert len(state(service)[0]) == 1
    second = send(client, REGISTER, repeat).headers["location"]
    assert location != second and second.startswith("/fobt?selected_id=")
    saved = state(service)
    assert send(client, REGISTER, data).headers["location"] == location
    assert send(client, REGISTER, repeat).headers["location"] == second
    assert state(service) == saved
    for url in (location, second):
        key = url.split("selected_id=")[1].split("&")[0]
        html = client.get(url).text
        assert html.count(f"회차 {key}") == 2 and f'action="/ledger/cases/{key}/receive"' in html
    with service.engine.connect() as db:
        events = db.exec_driver_sql("""
            SELECT request_id, array_agg(phase ORDER BY phase) FROM form_events
            WHERE operation='STOOL' GROUP BY request_id
        """)
        assert {str(key): phases for key, phases in events} == {
            data["request_id"]: ["DONE", "ISSUED"], repeat["request_id"]: ["DONE", "ISSUED", "REPEAT"]}


def test_year_end_handoff_replay_after_restart_and_same_count_replacement(logged, clock):
    a, service = logged
    clock.moment = datetime(2026, 12, 31, 5, tzinfo=timezone.utc)
    assert fixtures.login(a, "firstshift").status_code == 303
    assert send(a, REGISTER, intake(a, "BIOPSY", day="2026-12-31")).status_code == 303
    old, stale = handoff(a), handoff(a)
    with another(clock, "secondshift") as b:
        assert send(b, HANDOFF, old).status_code == 409
    with another(clock, "firstshift") as b:
        first, second = race(HANDOFF, (a, old), (b, old))
        assert first.status_code == second.status_code == 303
        location = first.headers["location"]
        assert second.headers["location"] == location
    with another(clock, "secondshift") as b:
        assert b.get(location).status_code == 409
        assert send(b, HANDOFF, old).status_code == 409
    clock.moment = datetime(2027, 1, 1, 5, tzinfo=timezone.utc)
    with another(clock, "firstshift") as restarted:
        assert send(restarted, REGISTER, intake(restarted, "BIOPSY", day="2027-01-01")).status_code == 303
        saved = state(service)
        retry = send(restarted, HANDOFF, old)
        assert retry.headers["location"] == location
        assert "2026.12.31 14:00 · 1건 2병" in restarted.get(location).text
        for change in ({"confirmed_count": "1"}, {"target_digest": "changed"}, {"handed_by": "합성교대"}):
            assert send(restarted, HANDOFF, {**old, **change}).status_code == 409
        assert send(restarted, HANDOFF, stale).status_code == 409
        assert state(service) == saved
        assert len(saved[2]) == 1 and len(saved[-2]) == 3
        assert sorted(str(r[0]["entrusted_on"]) for r in saved[1]) == ["2026-12-31", "None"]
        assert send(restarted, HANDOFF, handoff(restarted)).status_code == 303
        assert len(state(service)[2]) == 2


def test_handoff_names_reject_controls_and_decomposed_defaults_before_writing(logged):
    client, service = logged
    assert send(client, REGISTER, intake(client, "BIOPSY")).status_code == 303
    form = handoff(client)
    before = state(service)
    defaults = [unicodedata.normalize("NFD", s) for s in ("테스트 접수자", "테스트 인계자", "테스트 수령인")]
    for field in ("registered_by", "handed_by", "receiver_name"):
        for bad in (*defaults, "테스트 수령인\u200b", "\u200b", "합성\u2060직원", "합성\t", "\n합성",
                    " ", "", "가" * 21):
            assert send(client, HANDOFF, {**form, field: bad}).status_code == 422
        assert state(service) == before
        pickup = service.snapshot()["pickup"]
        assert (pickup["pending_cases"], pickup["pending_specimens"]) == (1, 2)
    name = "합성" * 10
    valid = {**form, "handed_by": unicodedata.normalize("NFD", name)}
    response = send(client, HANDOFF, valid)
    assert response.status_code == 303
    saved = state(service)
    assert len(saved[2]) == 1 and saved[2][0][0]["handed_by"] == name
    assert len(saved[-1]) == len(saved[-2]) == 2
    assert send(client, HANDOFF, valid).headers["location"] == response.headers["location"]
    assert send(client, HANDOFF, {**valid, "handed_by": name}).status_code == 409
    assert state(service) == saved


def test_handoff_invisible_names_and_disguised_defaults_keep_entire_batch_pending(logged):
    client, service = logged
    assert send(client, REGISTER, intake(client, "BIOPSY")).status_code == 303
    form = handoff(client)
    before = state(service)
    for field, default in (("registered_by", "테스트 접수자"), ("handed_by", "테스트 인계자"),
                           ("receiver_name", "테스트 수령인")):
        for char in "\u3164\uffa0\u115f\u1160\u034f\ufe00\ufe0f\U000e0100\U000e01ef\u2800\u0301":
            for bad in (char, char + default, default[:1] + char + default[1:], default + char):
                assert send(client, HANDOFF, {**form, field: bad}).status_code == 422
                assert state(service) == before
                pickup = service.snapshot()["pickup"]
                assert (pickup["pending_cases"], pickup["pending_specimens"]) == (1, 2)
    all_fillers = dict.fromkeys(("registered_by", "handed_by", "receiver_name"), "\u3164")
    assert send(client, HANDOFF, {**form, **all_fillers}).status_code == 422
    assert state(service) == before
    valid = {**form, "registered_by": unicodedata.normalize("NFD", "합성Café"),
             "handed_by": "합성नमस्ते", "receiver_name": "합성森\U000e0100\u2801"}
    response = send(client, HANDOFF, valid)
    assert response.status_code == 303
    saved = state(service)
    [record] = saved[2]
    for field in ("registered_by", "handed_by", "receiver_name"):
        assert record[0][field] == unicodedata.normalize("NFC", valid[field])
    assert len(saved[-1]) == len(saved[-2]) == 2
    assert saved[-2][-1].target_type == "ledger_handoff"
    assert send(client, HANDOFF, valid).headers["location"] == response.headers["location"]
    assert state(service) == saved


def test_known_count_is_not_labelled_unknown(logged):
    client, service = logged
    key = service.register("BIOPSY", "T-9703", "합성병수", date(2026, 11, 5),
                           procedure_type="stomach", specimen_count="3")
    page = client.get("/dashboard?q=hidden").text
    assert f"검사 {key} (v0)" in page and "3병" in page
    assert "병 수 미상" not in page and 'action="/ledger/handoff"' in page


@pytest.mark.parametrize("counts", [(None,), (None, 2), (None, 3)])
def test_import_unknown_count_blocks_whole_handoff_even_after_filtering(logged, counts):
    client, service = logged
    rows = []
    for i, count in enumerate(counts, 1):
        row = biopsy_row(date(2026, 11, 5), "", f"T-970{i}", "합성병수", result="",
                         entrusted=False, count=count, note="")
        row[7] = row[11] = row[12] = ""
        rows.append(row)
    preview = client.post("/ledger/import/preview", data={"csrf_token": fixtures.csrf(client)},
                          files={"ledger_file": ("test.xlsx", workbook_bytes(biopsy=rows, extra_sheet=False))},
                          follow_redirects=False)
    token = import_token(preview)
    assert send(client, "/ledger/import/commit", {"token": token}).status_code == 200
    before = state(service)
    view = service.snapshot()
    assert view["pickup"]["pending_cases"] == len(counts)
    assert view["pickup"]["pending_specimens"] is None
    for entry in view["pending_entries"]:
        label = "병 수 미상" if entry.specimen_count is None else "병 수 기록됨"
        assert label in view["alerts"][entry.id].text
    page = client.get("/dashboard?q=T-9702").text
    assert "병 수 미상" in page and "원자료" in page and "T-9701" in page
    assert page.count("(v0)</a> · 병 수 미상") == 1
    if len(counts) > 1:
        assert f"이 회차는 {counts[1]}병으로 기록됐습니다" in page
    assert 'action="/ledger/handoff"' not in page
    with service.engine.connect() as db:
        assert not db.exec_driver_sql("SELECT count(*) FROM form_events WHERE operation='HANDOFF'").scalar_one()
        actor = db.exec_driver_sql("SELECT id FROM staff WHERE username='firstshift'").scalar_one()
    # 구버전에서 그대로 발급한 전체 집합과 일치해도 수량을 임의로 추정하지 않는다.
    targets = service.handoff_targets(view["pending_entries"])
    key = client.app.state.forms.issue(actor, "HANDOFF", targets)
    for total in (sum(n or 0 for n in counts), sum(n or 1 for n in counts)):
        data = dict(registered_by="합성접수", handed_by="합성인계", receiver_name="합성수령",
                    confirmed_count=str(total), request_id=str(key), ledger="tissue", target_digest=digest(targets))
        response = send(client, HANDOFF, data)
        assert response.status_code == 409 and "원자료" in response.text
        assert state(service) == before


def test_unknown_after_issue_blocks_new_handoff_but_not_completed_replays(logged):
    client, service = logged
    receipts = []
    for i, counts in enumerate(((1,), (2, 3), (2, 3))):
        for j, count in enumerate(counts):
            data = intake(client, "BIOPSY", chart=f"T-98{i}{j}")
            assert send(client, REGISTER, {**data, "specimen_count": str(count)}).status_code == 303
        form = handoff(client, str(sum(counts)))
        if i < 2:
            response = send(client, HANDOFF, form)
            assert response.status_code == 303
            receipts.append((form, response.headers["location"]))
    with service.engine.begin() as db:
        assert db.exec_driver_sql("UPDATE specimens SET specimen_count=NULL "
                                  "WHERE entrusted_on IS NULL AND specimen_count=3").rowcount == 1
        assert db.exec_driver_sql("SELECT case_count, specimen_count FROM ledger_handoffs ORDER BY 1").all() == [
            (1, 1), (2, 5)]
    before = state(service)
    response = send(client, HANDOFF, form)
    assert response.status_code == 409 and "원자료" in response.text
    for data, location in receipts:
        assert send(client, HANDOFF, data).headers["location"] == location
    assert state(service) == before
    pickup = service.snapshot()["pickup"]
    assert pickup["pending_cases"] == 2 and pickup["pending_specimens"] is None


def test_handoff_forgeries_defaults_and_changed_pending_set(logged):
    client, service = logged
    assert send(client, REGISTER, intake(client, "BIOPSY")).status_code == 303
    form = handoff(client)
    before = state(service)
    for change in ({"registered_by": "테스트 접수자"}, {"handed_by": "테스트 인계자"},
                   {"receiver_name": "테스트 수령인"}, {"receiver_name": ""}, {"confirmed_count": "1"},
                   {"ledger": "clo"}, {"ledger": ""}, {"ledger": "fobt"}):
        assert send(client, HANDOFF, {**form, **change}).status_code == 422
    assert send(client, HANDOFF, {**form, "target_digest": "changed"}).status_code == 409
    assert state(service) == before
    with service.engine.begin() as db:
        db.exec_driver_sql("UPDATE exams SET version=version+1")
    assert send(client, HANDOFF, form).status_code == 409
    current = handoff(client)
    with service.engine.begin() as db:
        db.exec_driver_sql("UPDATE specimens SET specimen_count=3")
    assert send(client, HANDOFF, {**current, "confirmed_count": "3"}).status_code == 409
    current = handoff(client, "3")
    assert send(client, REGISTER, intake(client, "BIOPSY", chart="T-9112")).status_code == 303
    assert send(client, HANDOFF, {**current, "confirmed_count": "5"}).status_code == 409
    assert not state(service)[2]
    assert send(client, HANDOFF, handoff(client, "5")).status_code == 303
    assert len(state(service)[2]) == 1


def test_new_lab_http_requires_receipt_uuid_and_retries_same_request(logged):
    client, service = logged
    data = intake(client, "LAB")
    key = data["intake_id"]
    before = state(service)
    for value in (None, "", "  ", "not-a-uuid", "00000000-0000-0000-0000-000000000000", "0" * 32):
        bad = {**data, "intake_id": value}
        if value is None:
            del bad["intake_id"]
        response = send(client, LAB, bad)
        assert response.status_code == 422
        assert "not-a-uuid" not in response.text and data["chart_no"] not in response.text
        assert state(service) == before
        with service.engine.connect() as db:
            assert db.exec_driver_sql("SELECT count(*) FROM patients").scalar_one() == 0
            assert db.exec_driver_sql("SELECT phase FROM form_events").scalars().all() == ["ISSUED"]
    accepted = send(client, LAB, data)
    assert accepted.status_code == 303 and key in accepted.headers["location"]
    fixtures.source_order(service.engine, key, chart=data["chart_no"], name=data["patient_name"])
    bind = send(client, f"/lab/cases/{key}/bind-order", dict(version=1, report_ref="TEST-LAB-0101"))
    assert bind.status_code == 303
    saved = state(service)
    assert len(saved[3]) == len(saved[-1]) == 1
    assert saved[3][0][0]["report_ref"] == "TEST-LAB-0101" and not saved[3][0][0]["review_history"]
    assert [r.action for r in saved[-2]] == ["CREATE", "UPDATE"]
    assert send(client, LAB, data).headers["location"] == accepted.headers["location"]
    assert state(service) == saved


def test_late_mismatched_order_blocks_manual_and_pdf_without_changing_original(logged):
    a, service = logged
    data = intake(a, "LAB", chart="T-PDF0001")
    data.update(patient_name="테스트PDF", exam_kinds=["일반검진6종", "추가b형간염", "추가c형간염"])
    assert send(a, LAB, data).status_code == 303
    key, ref = data["intake_id"], "TEST-PDF-0001"
    fixtures.source_order(service.engine, key, ref, chart="T-PDF0001", name="테스트PDF", day=date(2026, 11, 4),
                          kinds=data["exam_kinds"])
    saved = state(service)
    assert send(a, LAB, data).status_code == 303
    assert send(a, f"/lab/cases/{key}/bind-order", dict(version=1, report_ref=ref)).status_code == 422
    assert fixtures.lab_result(a, fixtures.csrf(a), key, exam_kinds=data["exam_kinds"], report_ref=ref).status_code == 422
    preview = a.post(f"/lab/pdf/preview/{key}", data={"csrf_token": fixtures.csrf(a)},
                     files={"file": ("synthetic.pdf", pdf_bytes())}, follow_redirects=False)
    path = preview.headers["location"]
    assert "/lab/pdf/commit/" not in a.get(path).text
    assert send(a, path.replace("/preview/", "/commit/"), {"acknowledged": "1"}).status_code == 422
    assert state(service) == saved and not saved[3][0][0]["review_history"]
    assert not any(r.target_type == "lab_pdf_commit" for r in fixtures.logs(service.engine))


def test_form_downgrade_refuses_issued_and_completed_requests(logged):
    client, service = logged
    data = intake(client, "BIOPSY")
    config = fixtures.alembic_config()
    with pytest.raises(DBAPIError, match="FORM_EVENTS_EXIST"):
        command.downgrade(config, "0008_lab_holds")
    first = send(client, REGISTER, data)
    assert first.status_code == 303
    before = state(service)
    with pytest.raises(DBAPIError, match="FORM_EVENTS_EXIST"):
        command.downgrade(config, "0008_lab_holds")
    assert send(client, REGISTER, data).headers["location"] == first.headers["location"]
    assert confirmation(send(client, REGISTER, intake(client, "BIOPSY")))
    assert state(service) == before


def test_upgrade_0008_keeps_original_review_hold_and_audit(logged):
    client, service = logged
    config = fixtures.alembic_config()
    lab = client.app.state.lab_service

    def rows():
        with service.engine.connect() as db:
            return [db.exec_driver_sql(f"SELECT to_jsonb(t) FROM {table} t ORDER BY id").all()
                    for table in ("patients", "lab_orders", "lab_cases", "lab_holds", "access_logs")]

    # 최신 앱은 head를 요구한다. 폼 없이 1A 행을 준비하고 0008에서 원본을 다시 읽는다.
    # 0011의 종결 차단은 보류가 생긴 뒤에는 되돌릴 수 없으므로 보류 전에 0010으로 맞춘다.
    try:
        command.downgrade(config, "0010_corrections")
        key = uuid4()
        fixtures.source_order(service.engine, key)
        lab.register(intake_id=key, report_ref="TEST-LAB-0101", chart_no="T-L0101", patient_name="테스트혈액",
                     received_date=date(2026, 11, 5), exam_kinds=["일반검진6종"], registered_by="firstshift")
        assert fixtures.lab_result(client, fixtures.csrf(client), key).status_code == 303
        path = f"/lab/cases/{key}/"
        assert send(client, path + "mark-critical", dict(version=2, critical_items=["AST"])).status_code == 303
        assert send(client, path + "hold", dict(version=3, reason="CORRECTION", confirmed="1")).status_code == 303
        original = rows()
        command.downgrade(config, "0008_lab_holds")
        before = rows()
        assert before == original
        assert before[2][0][0]["review_history"] and len(before[3]) == 1
        with pytest.raises(DBAPIError, match="LAB_HOLDS_EXIST"):
            command.downgrade(config, "0007_lab_safety")
    finally:
        command.upgrade(config, "head")
    assert rows() == before
    assert lab.alert_counts() == dict(critical=1, holds=1, unreported_reviews=0, other_reviews=0)
    with service.engine.connect() as db:
        assert db.exec_driver_sql("SELECT count(*) FROM form_events").scalar_one() == 0
        assert db.exec_driver_sql("SELECT version_num FROM alembic_version").scalar_one() == HEAD


def test_repeat_without_number_keeps_13_columns_and_blank_signatures(logged):
    client, service = logged
    ids = []
    for _ in range(2):
        data = intake(client, "LAB")
        if ids:
            data["confirm_repeat"] = confirmation(send(client, LAB, data))
        assert send(client, LAB, data).status_code == 303
        ids.append(data["intake_id"])
    html = client.get("/lab/paper?start=2026-11-05&end=2026-11-05").text
    rows = re.findall(r"<tr>(.*?)</tr>", html.split("<tbody>")[1])
    assert html.count('<th scope="col">') == 13 and len(rows) == 2
    for key in ids:
        [row] = [r for r in rows if f"번호 대조 전 · 회차 {key}" in r]
        cells = re.findall(r"<td>(.*?)</td>", row)
        assert len(cells) == 13 and all(cells[i] == "" for i in (6, 8, 9))
        assert f'/lab?selected_id={key}' in cells[3]
    assert len(state(service)[-2]) == 2


@pytest.mark.parametrize("kind", ["BIOPSY", "CLO", "STOOL", "LAB", "HANDOFF"])
def test_commit_failure_then_lost_response_and_retry_after_restart(logged, clock, kind):
    a, service = logged
    if kind == "HANDOFF":
        assert send(a, REGISTER, intake(a, "BIOPSY")).status_code == 303
        path, data = HANDOFF, handoff(a)
    else:
        path, data = LAB if kind == "LAB" else REGISTER, intake(a, kind)
    before = state(service)
    with service.engine.begin() as db:
        db.exec_driver_sql("""
            CREATE FUNCTION synthetic_form_failure() RETURNS trigger LANGUAGE plpgsql AS $$
            BEGIN RAISE EXCEPTION 'SYNTHETIC_FAILURE'; END; $$
        """)
        db.exec_driver_sql("""
            CREATE CONSTRAINT TRIGGER synthetic_form_failure AFTER INSERT ON access_logs
            DEFERRABLE INITIALLY DEFERRED FOR EACH ROW WHEN (NEW.action IN ('CREATE','UPDATE'))
            EXECUTE FUNCTION synthetic_form_failure()
        """)
    try:
        with TestClient(a.app, base_url="https://testserver", client=fixtures.OFFICE_PC,
                        raise_server_exceptions=False) as failing:
            fixtures.login(failing, "firstshift")
            assert send(failing, path, data).status_code == 500
        assert state(service) == before
    finally:
        with service.engine.begin() as db:
            db.exec_driver_sql("DROP TRIGGER synthetic_form_failure ON access_logs")
            db.exec_driver_sql("DROP FUNCTION synthetic_form_failure()")

    # 실제 최상위 COMMIT 뒤 성공 응답이 브라우저에 닿기 전에 전송 계층만 끊는다.
    async def disconnect(scope, receive, respond):
        async def intercept(message):
            if scope.get("path") == path and message.get("status") == 303:
                raise ConnectionResetError("SYNTHETIC_LOST_RESPONSE")
            await respond(message)
        await a.app(scope, receive, intercept)

    with TestClient(disconnect, base_url="https://testserver", client=fixtures.OFFICE_PC) as lost:
        fixtures.login(lost, "firstshift")
        with pytest.raises(ConnectionResetError, match="SYNTHETIC_LOST_RESPONSE"):
            send(lost, path, data)
    saved = state(service)
    assert len(saved[-1]) == len(before[-1]) + 1 and len(saved[-2]) == len(before[-2]) + 1
    with another(clock, "firstshift") as restarted:
        assert send(restarted, path, data).status_code == 303
        assert state(service) == saved
