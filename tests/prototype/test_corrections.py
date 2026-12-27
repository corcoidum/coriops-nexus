"""2A 합성 PostgreSQL. 원자료·미결·폼 완료·감사를 별도 연결에서 대조한다."""

from concurrent.futures import ThreadPoolExecutor
from datetime import date
import re
from uuid import UUID, uuid4

from alembic import command
import pytest
from ledger_helpers import import_token
from sqlalchemy.exc import DBAPIError

import test_auth_access_log as auth
import test_intake_handoff as intake


engine, clean, clock, parts, logged = auth.engine, auth.clean, auth.clock, auth.parts, intake.logged
send = intake.send


def form(client, path, **changes):
    page = client.get(path)
    assert page.status_code == 200
    data = dict(re.findall(r'name="(request_id|version|reason)" value="([^"]+)"', page.text))
    assert "request_id" in data
    return {"action": "CORRECT", "reason": "INTAKE", "evidence": "REGISTER", "confirmed": "1", **data, **changes}


def events(service):
    with service.engine.connect() as db:
        rows = db.exec_driver_sql("""
            SELECT e.id, e.action, e.actor_label, e.source_version, e.reason, e.evidence, e.basis, e.step
            FROM correction_events e JOIN form_events f ON f.request_id=e.id AND f.phase='DONE'
                 AND f.actor_id=e.actor_id AND f.result_id=coalesce(e.lab_id,e.exam_id)
            ORDER BY e.step
        """).all()
        assert len(rows) == db.exec_driver_sql("SELECT count(*) FROM correction_events").scalar_one()
        assert len(rows) == db.exec_driver_sql("""
            SELECT count(*) FROM access_logs WHERE action='CREATE' AND target_type LIKE 'correction_%%'
        """).scalar_one()
        return rows


def lab(client):
    assert auth.ordered_intake(client, auth.csrf(client)).status_code == 303
    [case] = client.app.state.lab_service.snapshot()["cases"]
    return case.id, f"/corrections/lab/{case.id}"


def test_upgrade_0009_keeps_completed_intake_and_issued_handoff(logged):
    a, service = logged
    data = intake.intake(a, "BIOPSY")
    location = send(a, intake.REGISTER, data).headers["location"]
    handoff = intake.handoff(a)
    config = auth.alembic_config()

    def rows():
        with service.engine.connect() as db:
            return [db.exec_driver_sql(f"SELECT to_jsonb(t) FROM {table} t ORDER BY id").all()
                    for table in ("exams", "specimens", "patients", "form_events", "access_logs")]

    command.downgrade(config, "0009_form_events")
    try:
        before = rows()
        assert all(before)
    finally:
        command.upgrade(config, "head")
    assert rows() == before and events(service) == []
    assert send(a, intake.REGISTER, data).headers["location"] == location
    assert send(a, intake.HANDOFF, handoff).status_code == 303


@pytest.mark.parametrize("rollback", [True, False])
def test_pending_commit_prevents_concurrent_check_even_on_rollback(logged, clock, rollback):
    a, service = logged
    with intake.another(clock, "secondshift") as b:
        base, mark, close, before = auth.ready_for_re_review(a, b, a.app, service.engine, reported=False)
        path = f"/corrections/lab/{before[0].id}"
        data = dict(form(a, path), csrf_token=mark["csrf_token"])
        with auth.delayed_review_rollback(service.engine, "correction_correct", rollback), ThreadPoolExecutor(2) as pool:
            with service.engine.begin() as gate:
                first = auth.wait_for_review_commit(gate, pool, a, path, data, "")
                second = pool.submit(b.post, base + "check", data=close, follow_redirects=False)
                assert second.result(timeout=3).status_code == 409 and not first.done()
                assert events(service) == []
            result = first.result(timeout=10)
        if rollback:
            assert result.status_code == 500 and events(service) == []
            assert a.app.state.lab_service.case(before[0].id) == before[0]
            assert send(a, path, data).status_code == 303
        else:
            assert result.status_code == 303
        assert send(b, base + "check", {"version": 4}).status_code == 409
        assert len(events(service)) == 1 and not any(r.target_type == "lab_check" for r in auth.logs(service.engine))


def test_late_mismatch_detected_without_submit_and_rollback_recovery(logged):
    a, service = logged
    key = uuid4()
    assert auth.lab_intake(a, auth.csrf(a), intake_id=str(key)).status_code == 303
    path = f"/corrections/lab/{key}"
    stale = form(a, path)
    assert str(key) not in a.get("/corrections").text
    auth.source_order(service.engine, key, day=date(2026, 11, 4))
    assert send(a, path, stale).status_code == 409
    assert "미결 및 원자료 대조 1건" in a.get("/").text
    assert "원의뢰 불일치" in a.get("/corrections").text
    assert "번호 고정" not in a.get(f"/lab?selected_id={key}").text
    data = form(a, path, reason="ORDER", evidence="ORDER")
    before = intake.state(service)
    with service.engine.begin() as db:
        db.exec_driver_sql("""
            CREATE FUNCTION stop_fail() RETURNS trigger LANGUAGE plpgsql AS $$
            BEGIN RAISE EXCEPTION 'SYNTHETIC_STOP_FAIL'; END; $$;
            CREATE CONSTRAINT TRIGGER stop_fail AFTER INSERT ON correction_events
            DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION stop_fail()
        """)
    try:
        failed = send(a, path, data)
        assert failed.status_code == 500 and "SYNTHETIC_STOP_FAIL" not in failed.text
        assert "수기 중지대장" in failed.text
        auth.check_recovery(a, failed, f'{path}?prior={data["request_id"]}')
        assert "요청 미등록" in a.get(path).text and str(key) in a.get("/corrections").text
        assert not events(service) and intake.state(service) == before
    finally:
        with service.engine.begin() as db:
            db.exec_driver_sql("DROP TRIGGER stop_fail ON correction_events; DROP FUNCTION stop_fail()")
    assert send(a, path, form(a, path, reason="ORDER", evidence="ORDER")).status_code == 303
    assert events(service)[0].basis["flags"] == ["ORDER"]


def test_pre_result_stop_replay_restart_and_handover(logged, clock):
    a, service = logged
    key, path = lab(a)
    data = form(a, path, action="CANCEL", reason="DUPLICATE")
    with intake.another(clock, "firstshift") as other:
        assert [r.status_code for r in intake.race(path, (a, data), (other, data))] == [303, 303]
    with intake.another(clock, "firstshift") as restarted, intake.another(clock, "secondshift") as b:
        assert send(restarted, path, data).headers["location"] == path
        assert send(restarted, path, {**data, "reason": "UNKNOWN"}).status_code == 409
        foreign = send(b, path, data)
        assert foreign.status_code == 409 and path not in foreign.text
        assert send(a, f"/corrections/lab/{uuid4()}", data).status_code == 409
        assert 'name="request_id"' not in a.get(path).text
        takeover = form(b, path, action="TAKEOVER", evidence="STOP")
        assert send(b, path, {**takeover, "action": "CANCEL"}).status_code == 409
        assert send(b, path, takeover).status_code == 303
        check = form(b, path, action="RECHECK", evidence="ORDER")
        assert send(b, path, check).status_code == send(b, path, check).status_code == 303
        assert send(a, path, data).status_code == 303
        assert "재확인 기록 · 미결" in a.get("/corrections").text
    saved = events(service)
    assert [(r.action, r.actor_label, r.source_version, r.step) for r in saved] == [
        ("CANCEL", "firstshift", 1, 1), ("TAKEOVER", "secondshift", 2, 2), ("RECHECK", "secondshift", 3, 3)]
    assert saved[0].id == UUID(data["request_id"])
    assert auth.lab_result(a, auth.csrf(a), key, version=4).status_code == 409
    case = a.app.state.lab_service.case(key)
    assert case.stage == "HOLD" and not case.record.received and case.version == 4
    assert not case.review_history and case.record.report_ref == "TEST-LAB-0101"
    with pytest.raises(DBAPIError, match="CORRECTION_EVENTS_EXIST"):
        command.downgrade(auth.alembic_config(), "0009_form_events")
    assert events(service) == saved


def test_wrong_existing_target_never_becomes_recovery_link(logged):
    a, service = logged
    key, path = lab(a)
    other = uuid4()
    assert auth.lab_intake(a, auth.csrf(a), intake_id=str(other), repeat=True).status_code == 303
    wrong = send(a, f"/corrections/lab/{other}", form(a, path))
    assert wrong.status_code == 409 and str(other) not in wrong.text and str(key) not in wrong.text
    assert not events(service)


def test_missing_response_after_real_commit_returns_to_saved_event(logged, monkeypatch):
    a, service = logged
    key, path = lab(a)
    data = form(a, path)
    corrections = a.app.state.corrections
    submit = corrections.submit

    def lose_response(*args):
        submit(*args)
        raise ConnectionError("SYNTHETIC_RESPONSE_LOSS")

    with monkeypatch.context() as patch:
        patch.setattr(corrections, "submit", lose_response)
        failed = send(a, path, data)
    auth.check_recovery(a, failed, f'{path}?prior={data["request_id"]}')
    assert data["request_id"] in a.get(path).text
    saved = intake.state(service)
    assert send(a, path, data).status_code == 303
    assert len(events(service)) == 1 and intake.state(service) == saved
    assert a.app.state.lab_service.case(key).correction_pending


def test_two_staff_only_one_request_and_denied_controls(logged, parts, clock):
    a, service = logged
    key, path = lab(a)
    auth.make_staff(parts[1], "viewonly", ["NURSE"])
    data = form(a, path)
    with intake.another(clock, "secondshift") as b, intake.another(clock, "viewonly") as nurse:
        assert 'name="request_id"' not in nurse.get(path).text
        assert send(nurse, path, data).status_code == 403
        assert a.post(path, data={**data, "csrf_token": "wrong"}).status_code == 403
        for change in ({"confirmed": ""}, {"evidence": "HANDOFF"}, {"reason": "ORDER"}, {"by": "forged"}):
            assert send(a, path, {**data, **change}).status_code == 422
        assert send(a, path, {**data, "action": "RELEASE"}).status_code == 409
        assert not events(service)
        responses = intake.race(path, (a, data), (b, form(b, path, action="CANCEL")))
        assert sorted(r.status_code for r in responses) == [303, 409]
    assert len(events(service)) == 1 and a.app.state.lab_service.case(key).version == 2


def test_held_previous_note_and_audit_failure(logged, parts, clock, monkeypatch):
    a, service = logged
    key, path = lab(a)
    base = f"/lab/cases/{key}/"
    assert auth.lab_result(a, auth.csrf(a), key).status_code == 303
    assert send(a, base + "mark-critical", dict(version=2, no_critical="1")).status_code == 303
    assert send(a, base + "check", dict(version=3, followup_note="합성확인비고")).status_code == 303
    stale = form(a, path)
    assert send(a, base + "hold", dict(version=4, reason="LATE_REPLY", confirmed="1")).status_code == 303
    assert send(a, path, stale).status_code == 409
    before = intake.state(service)
    data = form(a, path, reason="HOLD")
    original = parts[2].record

    def fail(**kwargs):
        original(**kwargs)
        if kwargs["target_type"] == "correction_correct":
            raise RuntimeError("SYNTHETIC_AUDIT")

    with monkeypatch.context() as patch:
        patch.setattr(parts[2], "record", fail)
        assert send(a, path, data).status_code == 500
    assert not events(service) and intake.state(service) == before
    assert send(a, path, data).status_code == 303
    case = a.app.state.lab_service.case(key)
    assert case.hold.version == 5 and case.stage == "HOLD" and case.checked_by == "firstshift"
    assert "보류 이전 비고 합성확인비고" in a.get(case_link := f"/lab?selected_id={key}").text
    auth.make_staff(parts[1], "nurse2a", ["NURSE"])
    with intake.another(clock, "nurse2a") as nurse:
        for page in (case_link, "/lab/paper", path):
            assert "합성확인비고" not in nurse.get(page).text


def test_pending_does_not_hide_critical_or_allow_closure(logged):
    a, service = logged
    key, path = lab(a)
    base = f"/lab/cases/{key}/"
    assert auth.lab_result(a, auth.csrf(a), key, item_name=["AST", "Hb"], item_flag=["H", "L"],
                           item_value=["52", "8"]).status_code == 303
    assert send(a, base + "mark-critical", dict(version=2, critical_items=["AST"])).status_code == 303
    assert send(a, path, form(a, path, reason="REPLY", evidence="REPORT")).status_code == 303
    assert str(key) in a.get("/critical").text
    assert send(a, base + "report-critical", dict(version=4, reported_items=["AST"])).status_code == 303
    assert send(a, base + "mark-critical", dict(version=5, critical_items=["AST", "Hb"])).status_code == 303
    assert send(a, base + "report-critical", dict(version=7, reported_items=["AST", "Hb"])).status_code == 303
    assert send(a, base + "check", dict(version=8)).status_code == 409
    case = a.app.state.lab_service.case(key)
    assert case.stage == "HOLD" and not case.checked_at and len(case.review_history) == 5
    assert len(events(service)) == 1


@pytest.mark.parametrize("kind", ["BIOPSY", "CLO", "STOOL"])
def test_exam_stop_keeps_original_and_blocks_outdated_work(logged, kind):
    a, service = logged
    assert send(a, intake.REGISTER, intake.intake(a, kind)).status_code == 303
    key = intake.state(service)[0][0][0]["id"]
    path = f"/corrections/exam/{key}"
    if kind == "BIOPSY":
        handoff = intake.handoff(a)
    before = intake.state(service)
    assert send(a, path, form(a, path, action="CANCEL")).status_code == 303
    if kind == "BIOPSY":
        assert send(a, intake.HANDOFF, handoff).status_code == 409
        assert 'action="/ledger/handoff"' not in a.get("/dashboard?q=other").text
    else:
        assert send(a, f"/ledger/cases/{key}/receive", dict(result_notation="+")).status_code == 409
    assert intake.state(service)[1:5] == before[1:5]
    assert events(service)[0].source_version == 0


def test_past_handoff_distinguishes_unknown_source_and_owner(logged, clock):
    a, service = logged
    for chart in ("T-2A01", "T-2A02"):
        assert send(a, intake.REGISTER, intake.intake(a, "BIOPSY", chart)).status_code == 303
    data = intake.handoff(a, "4")
    path = send(a, intake.HANDOFF, data).headers["location"]
    with service.engine.begin() as db:
        key = db.exec_driver_sql("""
            UPDATE specimens SET specimen_count=NULL WHERE exam_id=(SELECT id FROM exams LIMIT 1) RETURNING exam_id
        """).scalar_one()
    before = intake.state(service)
    page = a.get(path).text
    assert "당시 인계 합계" in page and "2건 4병" in page and "병 수 미상 1건" in page
    assert str(key) in a.get("/corrections").text
    assert send(a, intake.HANDOFF, data).headers["location"] == path
    with intake.another(clock, "secondshift") as b:
        assert b.get(path).status_code == 409
    assert before == intake.state(service)


@pytest.mark.parametrize("same_patient", [True, False])
@pytest.mark.parametrize("received", [True, False])
def test_0006_number_belongs_to_another_order(logged, same_patient, received):
    a, service = logged
    lab_service = a.app.state.lab_service
    key, other = uuid4(), uuid4()
    ref = "TEST-LAB-0101"
    auth.source_order(service.engine, key)
    lab_service.register(chart_no="T-L0101", patient_name="테스트혈액", received_date=date(2026, 11, 5),
                         exam_kinds=["일반검진6종"], registered_by="firstshift", intake_id=key, report_ref=ref)
    if received:
        assert auth.lab_result(a, auth.csrf(a), key).status_code == 303
    config = auth.alembic_config()
    command.downgrade(config, "0006_export_actor")
    try:
        with service.engine.connect() as db:
            assert db.exec_driver_sql("SELECT report_ref FROM lab_cases").scalar_one() == ref
    finally:
        command.upgrade(config, "head")
    before = lab_service.case(key)
    assert before.order_state == "ABSENT"
    if received:
        assert before.missing_review_basis
    details = {} if same_patient else dict(chart="T-9998", name="합성대조금지")
    auth.source_order(service.engine, other, **details)
    path = f"/lab/cases/{key}/"
    if received:
        assert send(a, path + "mark-critical", dict(version=2, critical_items="AST")).status_code == 303
        assert str(key) in a.get("/critical").text
        assert send(a, path + "report-critical", dict(version=3, reported_items="AST")).status_code == 303
        saved = lab_service.case(key)
        assert saved.reported
        result = send(a, path + "check", dict(version=4))
        print("LEGACY_CONFLICT", saved.order_state, saved.stage, result.status_code)
        assert result.status_code == 409 and lab_service.case(key) == saved
    else:
        assert auth.lab_result(a, auth.csrf(a), key).status_code == 422
        assert send(a, path + "bind-order", dict(report_ref=ref, version=1)).status_code == 422
    case = lab_service.case(key)
    assert case.order_state == "MISMATCH" and case.stage == "HOLD" and case.record.report_ref == ref
    assert case.record.received == received and not case.checked_at
    for url in ("/corrections", f"/corrections/lab/{key}", f"/lab?selected_id={key}"):
        html = a.get(url).text
        assert str(key) in html and "원의뢰 불일치" in html
        assert all(v not in html for v in ("T-9998", "합성대조금지", str(other)))
    assert not any(row.target_type == "lab_check" for row in auth.logs(service.engine))


def test_unbound_and_absent_order_are_not_number_conflicts(logged):
    a, service = logged
    key = uuid4()
    assert auth.lab_intake(a, auth.csrf(a), intake_id=str(key)).status_code == 303
    lab_service = a.app.state.lab_service
    auth.source_order(service.engine, uuid4())
    assert lab_service.case(key).order_state == "ABSENT"
    auth.source_order(service.engine, key, "TEST-OWN")
    assert lab_service.case(key).order_state == "MATCH" and lab_service.case(key).record.report_ref == ""
    assert str(key) not in a.get("/corrections").text
    assert send(a, f"/lab/cases/{key}/bind-order", dict(report_ref="TEST-OWN", version=1)).status_code == 303
    assert lab_service.case(key).order_state == "MATCH"


def test_new_audit_keys_disambiguate_repeats_and_preserve_old_unlinked_event(logged, parts, clock, monkeypatch):
    from app.kernel.database import transaction
    from app.kernel.form_requests import digest
    from app.modules.corrections.log import events as journal

    a, service = logged
    key, path = lab(a)
    # 0010 초기 버전의 추가 전용 행과 키 없는 OK 감사. 기존 행을 갱신하지 않는다.
    old = form(a, path)
    request = UUID(old["request_id"])
    with transaction(service.engine) as db:
        actor, targets = db.exec_driver_sql("SELECT actor_id, targets FROM form_events WHERE request_id=%s",
                                            (request,)).one()
        db.exec_driver_sql("UPDATE lab_cases SET version=2 WHERE id=%s", (key,))
        db.execute(journal.insert().values(id=request, lab_id=key, source_version=1, step=1, action="CORRECT",
                   reason="INTAKE", evidence="REGISTER", basis=targets[3], actor_id=actor, actor_label="firstshift",
                   created_at=clock.now(), updated_at=clock.now()))
        a.app.state.forms.append(request, actor, "STOP_lab", "DONE", digest({k: [v] for k, v in old.items()}),
                                 result_id=key)
        parts[2].record(actor_id=actor, actor_label="firstshift", client_ip="127.0.0.1", action="CREATE",
                        target_type="correction_correct", subjects=["T-L0101"])
    saved = events(service)[0]
    assert "감사 연결 미상" in a.get(path).text and send(a, path, old).status_code == 303
    for i in range(2):
        repeat = uuid4()
        assert auth.lab_intake(a, auth.csrf(a), intake_id=str(repeat), repeat=True).status_code == 303
        link = f"/corrections/lab/{repeat}"
        data = form(a, link)
        with monkeypatch.context() as patch:
            patch.setattr(parts[2], "record", lambda **kwargs: None)
            assert send(a, link, data).status_code == 500
        assert send(a, link, data).status_code == send(a, link, data).status_code == 303
    with intake.another(clock, "secondshift") as b:
        takeover = form(b, path, action="TAKEOVER")
        assert send(b, path, takeover).status_code == 303
        html = b.get(path).text
        assert html.count("감사 연결 미상") == html.count("감사 연결 번호 있음") == 1
    with service.engine.connect() as db:
        rows = db.exec_driver_sql("""
            SELECT e.id, e.lab_id, a.outcome FROM correction_events e
            JOIN access_logs a ON a.id=e.id AND a.actor_id=e.actor_id
            WHERE a.outcome='OK:'||e.id::text AND a.target_type='correction_'||lower(e.action)
        """).all()
        assert len(rows) == len({r.lab_id for r in rows}) == 3 and request not in {r.id for r in rows}
        assert next(e for e in events(service) if e.id == request) == saved
        assert parts[2].verify()["ok"]


def test_imported_entrustment_is_not_a_pending_or_verified_app_handoff(logged):
    a, service = logged
    rows = [intake.biopsy_row(date(2026, 11, day), "", f"T-98{i:02}", "합성이관", result="",
                              entrusted=explicit, count=count, note="")
            for i, (day, explicit, count) in enumerate(((5, True, None), (4, False, 2), (5, False, 1)))]
    rows[2][7] = rows[2][11] = rows[2][12] = ""
    preview = a.post("/ledger/import/preview", data={"csrf_token": auth.csrf(a)},
                     files={"ledger_file": ("test.xlsx", intake.workbook_bytes(biopsy=rows, extra_sheet=False))},
                     follow_redirects=False)
    token = import_token(preview)
    assert send(a, "/ledger/import/commit", {"token": token}).status_code == 200
    entries = sorted(service._store.entries(), key=lambda item: item.chart_no)
    assert len(entries) == 3
    for entry in entries[:2]:
        link = f"/corrections/exam/{entry.id}"
        page = a.get(link).text
        assert "앱 인계표 미연결" in page and "일자 보충 가능" in page and str(entry.entrusted_on) in page
        assert "인계 전" not in page and "전체 인계가 중지" not in page and "인계 오류" in page
        assert entry.handoff_id is None and f'href="/dashboard?selected_id={entry.id}"' in page
        before = intake.state(service)
        data = form(a, link, reason="HANDOFF", evidence="HANDOFF")
        assert send(a, link, data).status_code == 303
        assert intake.state(service)[1:3] == before[1:3]
        row = next(e for e in events(service) if e.id == UUID(data["request_id"]))
        assert row.basis["entrusted_on"] == str(entry.entrusted_on) and row.basis["source"] == "IMPORT"
    path = f"/corrections/exam/{entries[2].id}"
    pending = a.get(path).text
    assert "인계 전" in pending and "전체 인계가 중지" in pending and "인계 오류" not in pending
    assert send(a, intake.HANDOFF, intake.handoff(a, "1")).status_code == 303
    linked = a.get(path).text
    assert "앱 인계표 연결" in linked and "전체 인계가 중지" not in linked and "인계 오류" in linked


@pytest.mark.parametrize(("kind", "ledger"), [("CLO", "/clo"), ("STOOL", "/fobt")])
def test_old_result_tab_returns_only_to_exact_repeat(logged, clock, parts, kind, ledger):
    a, service = logged
    auth.make_staff(parts[1], "observer", ["NURSE"])
    assert send(a, intake.REGISTER, intake.intake(a, "BIOPSY", "T-9807")).status_code == 303
    assert send(a, intake.REGISTER, intake.intake(a, kind)).status_code == 303
    second = intake.intake(a, kind)
    second["confirm_repeat"] = intake.confirmation(send(a, intake.REGISTER, second))
    location = send(a, intake.REGISTER, second).headers["location"]
    key = re.search(r"selected_id=([a-f0-9-]{36})", location).group(1)
    original = f"{ledger}?selected_id={key}"
    path, work = f"/corrections/exam/{key}", f"/ledger/cases/{key}/receive"
    with intake.another(clock, "secondshift") as b, intake.another(clock, "observer") as observer:
        assert f'action="{work}"' in b.get(original).text
        assert send(a, path, form(a, path, action="CANCEL")).status_code == 303
        saved = intake.state(service)
        response = send(b, work, dict(result_notation="+", kind="BIOPSY", next="/dashboard"))
        assert response.status_code == 409 and 'href="/dashboard"' not in response.text
        assert re.findall(r'<a [^>]*href="([^"]+)"', response.text) == [original]
        html = b.get(original).text
        assert f"회차 {key}" in html and f'href="{path}"' in html and f'action="{work}"' not in html
        for reply in (send(observer, work, dict(result_notation="+")),
                      b.post(work, data={"csrf_token": "wrong"}),
                      send(b, f"/ledger/cases/{uuid4()}/receive", dict(result_notation="+"))):
            assert reply.status_code in (403, 404) and key not in reply.text and "<a " not in reply.text
        with auth.client_for(a.app) as expired:
            denied = expired.post(work, data={"result_notation": "+"})
            assert denied.status_code == 401 and key not in denied.text and "<a " not in denied.text
        assert intake.state(service) == saved and len(events(service)) == 1


def test_held_completed_biopsy_preserves_readonly_details_after_takeover(logged, parts, clock):
    a, service = logged
    auth.make_staff(parts[1], "readbiopsy", ["NURSE"])
    assert send(a, intake.REGISTER, intake.intake(a, "BIOPSY")).status_code == 303
    assert send(a, intake.HANDOFF, intake.handoff(a)).status_code == 303
    key = intake.state(service)[0][0][0]["id"]
    base, path = f"/ledger/cases/{key}/", f"/corrections/exam/{key}"
    assert send(a, base + "receive", dict(report_ref="TEST-7878", result_notation="H#1",
                                          sydney_notation="HP-/IM+", site_summary="합성위치")).status_code == 303
    assert send(a, base + "decide", dict(mode="not_required", reason="합성기존지시")).status_code == 303
    original = f"/dashboard?selected_id={key}"

    def verify(client):
        html = client.get(original).text
        assert all(text in html for text in ("H#1", "HP-/IM+", "합성기존지시", "기록: firstshift"))
        assert f'action="{base}' not in html

    def source():
        with service.engine.connect() as db:
            return [db.exec_driver_sql(f"SELECT to_jsonb(t) FROM {name} t").all()
                    for name in ("exam_results", "doctor_reviews", "specimens")]

    verify(a)
    snapshot = source()
    assert send(a, path, form(a, path, reason="REPLY")).status_code == 303
    with intake.another(clock, "secondshift") as b, intake.another(clock, "readbiopsy") as nurse:
        assert send(b, path, form(b, path, action="TAKEOVER")).status_code == 303
        for client in (a, b, nurse):
            verify(client)
        assert source() == snapshot and len(events(service)) == 2


@pytest.mark.parametrize("kind", ["BIOPSY", "CLO", "STOOL", "LAB"])
def test_recovery_without_source_flags_disambiguates_old_and_new_numbers(logged, parts, clock, monkeypatch, kind):
    a, service = logged
    if kind == "LAB":
        key, path = lab(a)
    else:
        assert send(a, intake.REGISTER, intake.intake(a, kind)).status_code == 303
        key = intake.state(service)[0][0][0]["id"]
        path = f"/corrections/exam/{key}"
    auth.make_staff(parts[1], "observer", ["NURSE"])
    corrections = a.app.state.corrections
    assert str(key) not in a.get("/corrections").text
    original = form(a, path, action="CANCEL", reason="DUPLICATE")
    prior = original["request_id"]
    link = f"{path}?prior={prior}"
    saved = intake.state(service)
    with monkeypatch.context() as patch:
        patch.setattr(parts[2], "record", lambda **kwargs: None)
        failed = send(a, path, original)
        recovery = auth.check_recovery(a, failed, link)
        with auth.client_for(a.app) as other:
            assert auth.login(other, "firstshift").status_code == 303
            assert other.get(recovery).status_code == 410
    assert saved == intake.state(service) and not events(service)
    page = a.get(link).text
    assert prior in page and "미저장으로 단정하지" in page and 'name="request_id"' not in page
    assert "현재 등록된 요청 없음" in page and "수기 중지대장" in page and "개인정보 책임자" in page
    fresh = form(a, path, action="CANCEL", reason="DUPLICATE")
    assert prior != fresh["request_id"] and "새 폼 번호 (미제출)" in a.get(path).text
    submit = corrections.submit

    def lost(*args):
        submit(*args)
        raise ConnectionError("SYNTHETIC_RESPONSE_LOSS")

    with monkeypatch.context() as patch:
        patch.setattr(corrections, "submit", lost)
        assert send(a, path, fresh).status_code == 500
    saved = intake.state(service)
    verified = a.get(path, params={"prior": fresh["request_id"]}).text
    assert "해당 번호의 처리 이력이 있습니다" in verified and "재등록하지" in verified
    assert "해당 번호의 이력을 현재 찾을 수 없습니다" in a.get(link).text
    with intake.another(clock, "observer") as nurse, intake.another(clock, "secondshift") as b:
        with auth.client_for(a.app) as expired:
            bad = [expired.post(path, data=original), send(nurse, path, original), nurse.get(path), nurse.get(link),
                   a.post(path, data={**original, "csrf_token": "wrong"}), b.get(link), send(b, path, original)]
        for reply in bad:
            assert reply.status_code in (401, 403, 409)
            assert "수기 중지대장" in reply.text and "별도 보고" in reply.text
            assert all(v not in reply.text for v in (str(key), prior, fresh["request_id"], "중복 의심", path))
        assert all(v not in nurse.get("/corrections").text for v in (str(key), "중복 의심", prior))
    assert saved == intake.state(service) and len(events(service)) == 1


@pytest.mark.parametrize("critical, previous, expected", [
    ([], [], "REVIEW_PENDING"),
    (["AST"], [], "CRITICAL_PENDING"),
    (["AST", "Hb"], [("REPORT", ["AST"])], "CRITICAL_PENDING"),
    (["AST", "Hb"], [("REPORT", ["AST", "Hb"]), ("REVIEW", ["AST", "Hb"])], "CRITICAL_PENDING"),
    (["AST", "Hb"], [("REPORT", ["Hb", "AST"])], "CRITICAL_PENDING"),
    (["AST", "Hb"], [("REPORT", ["AST", "Hb"])], "REVIEW_PENDING"),
])
def test_backup_sql_uses_last_confirmed_items_before_consecutive_starts(engine, critical, previous, expected):
    from psycopg.types.json import Jsonb
    from scripts.backup_lab_check import REVIEW_STAGE_SQL

    items = [dict(name=name, critical=name in critical) for name in ("AST", "Hb", "GGT", "ALT")]
    history = [dict(action=action, items=names) for action, names in previous]
    history.extend(dict(action="REVIEW_STARTED", items=critical + extra) for extra in (["GGT"], ["GGT", "ALT"]))
    with engine.connect() as db:
        stage = db.exec_driver_sql(f"""
            SELECT CASE {REVIEW_STAGE_SQL} ELSE 'HOLD' END
            FROM (SELECT %s::jsonb AS items, %s::jsonb AS review_history) l
        """, (Jsonb(items), Jsonb(history))).scalar_one()
    assert stage == expected
