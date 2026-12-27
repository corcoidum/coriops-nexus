"""2B. 실제 XLSX, 발급 세션, 원접수·버전과 성공 감사를 별도 SQL로 대조한다."""

from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta
from threading import Event
import time

from fastapi.testclient import TestClient
import pytest

from app.kernel.access_log import LOCK_KEY
from app.main import create_app
from ledger_helpers import biopsy_row, import_token, period_book, standard_workbook
import test_auth_access_log as auth
import test_corrections as stop
import test_intake_handoff as intake
from uvicorn_helpers import loopback_client, loopback_server


engine, clean, clock, parts, logged = auth.engine, auth.clean, auth.clock, auth.parts, intake.logged
PREVIEW, REVIEW, COMMIT = ("/ledger/import/" + name for name in ("preview", "review", "commit"))
DAY = date(2026, 11, 5)


def book(*charts, ledger="tissue"):
    def row(chart):
        if ledger == "clo":
            return [DAY, chart, "합성대조", "F", "+"]
        return biopsy_row(DAY, "", chart, "합성대조", result="", entrusted=False, count=2)

    return period_book(ledger, *[[row(chart)] for chart in charts or ["T-9111"]])


def upload(client, content=None, ledger="tissue", path=PREVIEW, **extra):
    return client.post(path, data=dict(csrf_token=auth.csrf(client), ledger=ledger, **extra),
                       files={"ledger_file": ("합성.xlsx", content or book(ledger=ledger))}, follow_redirects=False)


def issue(client, *charts, ledger="tissue"):
    return dict(token=import_token(upload(client, book(*charts, ledger=ledger), ledger)), csrf_token=auth.csrf(client))


def state(service):
    with service.engine.connect() as db:
        return tuple(db.exec_driver_sql(f"SELECT to_jsonb(t) FROM {table} t ORDER BY id").scalars().all()
                     for table in ("exams", "specimens", "ledger_import_batches", "exam_results", "ledger_handoffs",
                                   "correction_events", "lab_holds", "tasks", "rule_runs")) + (
            db.exec_driver_sql("SELECT actor_id,subject_ref,detail_count,outcome FROM access_logs "
                               "WHERE target_type='excel_commit' ORDER BY sequence_no").all(),)


def reject(client, data, status):
    for path in (REVIEW, COMMIT):
        response = client.post(path, data=data, follow_redirects=False)
        assert response.status_code == status
        assert all(val not in response.text for val in (data["token"], "합성대조", "T-9111", 'name="token"'))
        assert "자동 재전송하지" in response.text and "교대" in response.text


def test_default_server_and_read_only_paths_never_issue_or_upgrade(logged):
    client, service = logged
    form = issue(client)
    before = state(service)
    remaining = service._previews.copy()
    for path, fields in (("/ledger/preview", {}), ("/ledger/reconcile", dict(start=str(DAY), end=str(DAY)))):
        response = upload(client, path=path, **fields)
        assert response.status_code == 200 and "저장 없음" in response.text
        assert 'name="token"' not in response.text and COMMIT not in response.text
        assert upload(client, path=path, token=form["token"], **fields).status_code == 422
    app = create_app(service, auth=client.app.state.auth, access_log=client.app.state.access_log)
    with auth.client_for(app) as restricted:
        restricted.cookies.update(client.cookies)
        page = restricted.get("/ledger/excel")
        assert PREVIEW not in page.text and "저장용 가져오기 중지" in page.text
        assert upload(restricted).status_code == 403
        reject(restricted, form, 403)
    assert service._previews == remaining and state(service) == before


def test_form_owner_exact_session_logout_and_revoke(logged):
    client, service = logged
    form = issue(client)
    token = form["token"]
    before = state(service)
    for path in ("/ledger/excel", "/ledger/excel/", REVIEW + "/", COMMIT):
        old = client.get(path + "?token=obsolete", follow_redirects=False)
        assert old.status_code == 410 and "obsolete" not in old.text and "location" not in old.headers
    assert client.get(REVIEW).status_code == 405
    for name in ("secondshift", "firstshift"):
        with auth.client_for(client.app) as other:
            assert auth.login(other, name).status_code == 303
            reject(other, form, 403)
            reject(other, dict(form, csrf_token=auth.csrf(other)), 410)
    reject(client, dict(form, token=token + "X"), 410)
    reject(client, dict(form, ledger="clo"), 410)
    assert client.post(COMMIT, data=dict(form, token=[token, token])).status_code == 422
    assert upload(client, b"invalid").status_code == 422
    assert import_token(client.post(REVIEW, data=form)) == token
    assert client.post("/logout", data=form, follow_redirects=False).status_code == 303
    reject(client, form, 401)
    assert auth.login(client, "firstshift").status_code == 303
    reject(client, dict(form, csrf_token=auth.csrf(client)), 410)
    fresh = issue(client)
    login = client.app.state.auth
    auth.make_staff(login, "auditshift", ["PRIVACY_OFFICER"])
    officer, _ = login.login("auditshift", auth.PASSWORD)
    actor = login.resolve(client.cookies["coriops_session"])
    login.set_roles(actor.staff_id, ["NURSE"], by=officer, reason="합성 회수")
    reject(client, fresh, 401)
    assert auth.login(client, "firstshift").status_code == 303
    reject(client, dict(fresh, csrf_token=auth.csrf(client)), 403)
    assert upload(client).status_code == 403
    assert state(service) == before
    assert all(token not in str(row) and "T-9111" not in str(row) for row in auth.logs(service.engine))


def test_expiry_at_boundary_and_replay_after_restart(logged, clock):
    client, service = logged
    form = issue(client)
    clock.moment += timedelta(minutes=14)
    assert import_token(client.post(REVIEW, data=form)) == form["token"]
    clock.moment += timedelta(minutes=1)
    reject(client, form, 410)
    form = issue(client)
    with intake.another(clock, "firstshift") as restarted:
        restarted.cookies.clear()
        restarted.cookies.update(client.cookies)
        reject(restarted, form, 410)
    assert not any(state(service))


@pytest.mark.parametrize("ledger", ["tissue", "clo"])
@pytest.mark.parametrize("mode", ["same", "separate", "staff", "apps"])
def test_two_confirmations_overlapping_sources(logged, clock, mode, ledger):
    a, service = logged
    first = issue(a, ledger=ledger)
    with (intake.another(clock, "secondshift") if mode == "apps" else auth.client_for(a.app)) as other:
        b = a if mode in ("same", "separate") else other
        if mode == "staff":
            assert auth.login(b, "secondshift").status_code == 303
        second = first if mode == "same" else issue(b, "T-9111", "T-9112", ledger=ledger)
        results = intake.race(COMMIT, (a, first), (b, second))
        codes = sorted(r.status_code for r in results)
        assert codes[0] == 200 and codes[1] in ((409, 410) if mode == "same" else (409,))
        saved = state(service)
        size = 1 if mode == "same" or results[0].status_code == 200 else 2
        assert len(saved[0]) == len(saved[1]) == len(saved[-1]) == size and len(saved[2]) == 1
        assert {str(row["patient_id"]) for row in saved[0]} == {row.subject_ref for row in saved[-1]}
        assert all(row.detail_count == size and row.outcome == f"IMPORTED:{saved[2][0]['id']}" for row in saved[-1])
        reject(a, first, 410)
        reject(b, second, 410)
        assert 'name="token"' not in upload(a, ledger=ledger).text
        assert state(service) == saved


@pytest.mark.parametrize("change", ["manual", "result", "correction", "handoff"])
def test_changed_source_holds_entire_import_including_unrelated_row(logged, clock, change):
    a, service = logged
    with intake.another(clock, "secondshift") as b:
        manual = intake.intake(b, "BIOPSY")
        if change != "manual":
            assert intake.send(b, intake.REGISTER, manual).status_code == 303
            if change == "result":
                assert intake.send(b, intake.HANDOFF, intake.handoff(b)).status_code == 303
            key = state(service)[0][0]["id"]
        form = issue(a, "T-9111", "T-9112")
        if change == "manual":
            response = intake.send(b, intake.REGISTER, manual)
        elif change == "result":
            response = intake.send(b, f"/ledger/cases/{key}/receive",
                                   dict(report_ref="T-9811", result_notation="H#1", site_summary="합성 위치"))
        elif change == "correction":
            path = f"/corrections/exam/{key}"
            response = intake.send(b, path, stop.form(b, path))
        else:
            response = intake.send(b, intake.HANDOFF, intake.handoff(b))
        assert response.status_code == 303
        before = state(service)
        stale = a.post(COMMIT, data=form)
        assert stale.status_code == 409 and "다시 대조" in stale.text and state(service) == before
        if change == "correction":
            assert "전체 저장 보류" in upload(a, book("T-9111", "T-9112")).text
        reject(a, form, 410)
        assert state(service) == before


def wait_for_lock(db, key, job):
    deadline = time.monotonic() + 10
    while not db.exec_driver_sql("SELECT EXISTS(SELECT 1 FROM pg_locks WHERE locktype='advisory' "
                                 "AND objid=%s AND NOT granted)", (key,)).scalar_one():
        assert not job.done() and time.monotonic() < deadline
        time.sleep(0.01)


@pytest.mark.parametrize("ledger", ["tissue", "clo"])
@pytest.mark.parametrize("leader", ["import", "manual"])
def test_bidirectional_manual_race_across_apps(logged, clock, ledger, leader):
    a, service = logged
    with intake.another(clock, "secondshift") as b, ThreadPoolExecutor(2) as pool:
        excel = a, COMMIT, issue(a, ledger=ledger)
        kind = "CLO" if ledger == "clo" else "BIOPSY"
        manual = b, intake.REGISTER, dict(intake.intake(b, kind), csrf_token=auth.csrf(b))
        first, second = (excel, manual) if leader == "import" else (manual, excel)
        target = "excel_commit" if leader == "import" else "ledger_entry"
        before = state(service)
        with auth.delayed_review_rollback(service.engine, target, False), service.engine.begin() as gate:
            one = auth.wait_for_review_commit(gate, pool, *first, operation="")
            two = pool.submit(second[0].post, second[1], data=second[2], follow_redirects=False)
            wait_for_lock(gate, 7340013, two)
            assert state(service) == before
        assert one.result(timeout=10).status_code == (200 if leader == "import" else 303)
        blocked = two.result(timeout=10)
        assert blocked.status_code == 409
        if leader == "import":
            assert intake.confirmation(blocked)
        else:
            assert "다시 대조" in blocked.text
        saved = state(service)
        assert len(saved[0]) == len(saved[1]) == 1
        assert len(saved[2]) == len(saved[-1]) == int(leader == "import")
        assert [r.target_type for r in auth.logs(service.engine)
                if r.target_type in ("excel_commit", "ledger_entry") and r.action in ("IMPORT", "CREATE")] == [target]


@pytest.mark.parametrize("wait_on", ["file", "audit", "intake"])
def test_single_uvicorn_excel_waits_do_not_own_shared_lock(logged, loopback_listener, monkeypatch, wait_on):
    client, service = logged
    with (loopback_server(client.app, {}, loopback_listener) as url,
          loopback_client(url, "firstshift", auth.PASSWORD) as a,
          loopback_client(url, "secondshift", auth.PASSWORD) as b, loopback_client(url) as anon,
          ThreadPoolExecutor(6) as pool):
        form = issue(a)
        csrf = auth.csrf(b)
        entered, release = Event(), Event()
        read = service._reader.read

        def delay(*args, **kwargs):
            entered.set()
            assert release.wait(12)
            return read(*args, **kwargs)

        with service.engine.begin() as gate:
            try:
                if wait_on == "file":
                    monkeypatch.setattr(service._reader, "read", delay)
                    work = pool.submit(upload, a)
                    assert entered.wait(10)
                else:
                    key = LOCK_KEY if wait_on == "audit" else 7340013
                    gate.exec_driver_sql("SELECT pg_advisory_xact_lock(%s)", (key,))
                    work = pool.submit(a.post, COMMIT, data=form)
                    wait_for_lock(gate, key, work)
                home = pool.submit(b.get, "/ledger/excel")
                get = pool.submit(anon.get, "/login")
                replay = pool.submit(a.post, COMMIT, data=form)
                denied = pool.submit(b.post, REVIEW, data=dict(form, csrf_token=csrf))
                login = pool.submit(auth.login, anon, "secondshift")
                assert get.result(timeout=3).status_code == home.result(timeout=3).status_code == 200
                assert denied.result(timeout=3).status_code == 410
                assert replay.result(timeout=3).status_code == (200 if wait_on == "file" else 409)
                if wait_on == "audit":
                    wait_for_lock(gate, LOCK_KEY, login)
                    assert not login.done()
                else:
                    assert login.result(timeout=5).status_code == 303
                assert not work.done()
            finally:
                release.set()
        assert work.result(timeout=10).status_code == 200
        assert login.result(timeout=10).status_code == 303
        saved = state(service)
        assert len(saved[0]) == len(saved[-1]) == 1


def test_commit_failure_and_response_loss_no_automatic_replay(logged, clock):
    a, service = logged
    form = issue(a)
    before = state(service)
    with auth.delayed_review_rollback(service.engine, "excel_commit"):
        response = a.post(COMMIT, data=form)
    assert response.status_code == 500 and "자동 재전송하지" in response.text
    assert "SYNTHETIC" not in response.text and form["token"] not in response.text
    assert state(service) == before and import_token(a.post(REVIEW, data=form)) == form["token"]
    sends = []

    async def disconnect(scope, receive, respond):
        async def intercept(message):
            if scope.get("path") == COMMIT and message.get("status") == 200:
                sends.append(200)
                raise ConnectionResetError("SYNTHETIC_LOST_RESPONSE")
            await respond(message)
        await a.app(scope, receive, intercept)

    with TestClient(disconnect, base_url="https://testserver", client=auth.OFFICE_PC) as lost:
        lost.cookies.update(a.cookies)
        with pytest.raises(ConnectionResetError, match="SYNTHETIC_LOST_RESPONSE"):
            lost.post(COMMIT, data=form)
    saved = state(service)
    assert sends == [200] and len(saved[0]) == len(saved[2]) == len(saved[-1]) == 1
    reject(a, form, 410)
    with intake.another(clock, "firstshift") as restarted:
        assert "새로 저장할 행 없음" in upload(restarted).text
        reject(restarted, dict(form, csrf_token=auth.csrf(restarted)), 410)
    assert state(service) == saved


def test_upload_route_previews_and_commit_route_saves(logged):
    client, service = logged
    token = import_token(upload(client, standard_workbook(), ledger=""))
    form = dict(token=token, csrf_token=auth.csrf(client))
    page = client.post(REVIEW, data=form)
    assert "신규 7건 DB에 저장" in page.text and not service._store.entries()
    assert client.post(COMMIT, data=form, follow_redirects=False).status_code == 200
    saved = state(service)
    assert len(saved[0]) == len(saved[1]) == 7 and len(saved[2]) == 1
    assert len(saved[-1]) == 6 and all(item.detail_count == 7 for item in saved[-1])


def test_normal_repeats_and_conflicting_candidates_preserve_evidence(logged):
    a, service = logged
    # 같은 차트·검사일의 별도 근거가 있는 두 회차, 기존 조직 인계·정정 요청과 혈액 보류를 함께 둔다.
    assert intake.send(a, intake.REGISTER, intake.intake(a, "BIOPSY", "T-9222")).status_code == 303
    assert intake.send(a, intake.HANDOFF, intake.handoff(a)).status_code == 303
    path = "/corrections/exam/" + state(service)[0][0]["id"]
    assert intake.send(a, path, stop.form(a, path)).status_code == 303
    key, _ = stop.lab(a)
    assert auth.lab_result(a, auth.csrf(a), key).status_code == 303
    assert intake.send(a, f"/lab/cases/{key}/hold",
                       dict(version=2, confirmed="1", reason="REVIEW_UNKNOWN")).status_code == 303
    before = state(service)
    assert all(before[4:7])
    rows = [biopsy_row(DAY, number, "T-9223", "합성회차") for number in ("T-1101", "T-1102")]
    for conflict in (rows[0], [*rows[0][:3], "합성충돌", *rows[0][4:]], [DAY, "", *rows[0][2:]]):
        page = upload(a, period_book("tissue", [rows[0]], [conflict, rows[1]]))
        assert "파일 전체 저장 보류" in page.text and COMMIT not in page.text
        assert state(service) == before
    form = dict(token=import_token(upload(a, period_book("tissue", rows))))
    assert intake.send(a, COMMIT, form).status_code == 200
    saved = state(service)
    assert len(saved[0]) == 3 and len(saved[-1]) == 1 and saved[-1][0].detail_count == 2
    assert saved[4:7] == before[4:7] and before[0][0] in saved[0] and before[1][0] in saved[1]
    page = upload(a, period_book("tissue", [[DAY, "", *rows[0][2:]]]))
    assert "파일 전체 저장 보류" in page.text and COMMIT not in page.text
    assert state(service) == saved


def test_revoked_session_while_waiting_for_intake_lock_rolls_back(logged):
    client, service = logged
    form = issue(client)
    before = state(service)
    with ThreadPoolExecutor(1) as pool:
        with service.engine.begin() as gate:
            gate.exec_driver_sql("SELECT pg_advisory_xact_lock(7340013)")
            job = pool.submit(client.post, COMMIT, data=form)
            wait_for_lock(gate, 7340013, job)
            client.app.state.auth.logout(client.cookies["coriops_session"])
        assert job.result(timeout=10).status_code == 403
    assert state(service) == before and not service._confirming


def test_task_failure_cannot_leave_an_import_batch_or_success_log(logged, monkeypatch, caplog):
    client, service = logged
    form = issue(client)
    before = state(service)

    def fail(now):
        raise RuntimeError("SYNTHETIC_RULE_ERROR")

    with monkeypatch.context() as patch:
        patch.setattr(service.tasks, "_evaluate", fail)
        failed = client.post(COMMIT, data=form)
    assert failed.status_code == 500 and "SYNTHETIC_RULE_ERROR" not in failed.text + caplog.text
    [event] = [r for r in caplog.records if r.name == "app.kernel.diagnostics"]
    assert "RULE_ATOMIC RuntimeError" in event.message and event.message.split()[-1] in failed.text
    assert state(service) == before
    assert import_token(client.post(REVIEW, data=form)) == form["token"]
    assert client.post(COMMIT, data=form, follow_redirects=False).status_code == 200
    assert len(state(service)[-1]) == 1


def test_expired_while_waiting_for_audit_never_commits(logged, clock):
    client, service = logged
    form = issue(client)
    before = state(service)
    with ThreadPoolExecutor(1) as pool:
        with service.engine.begin() as gate:
            gate.exec_driver_sql("SELECT pg_advisory_xact_lock(%s)", (LOCK_KEY,))
            job = pool.submit(client.post, COMMIT, data=form)
            wait_for_lock(gate, LOCK_KEY, job)
            clock.moment += timedelta(minutes=15)
        assert job.result(timeout=10).status_code == 410
    assert state(service) == before and not service._confirming


def test_missing_specimen_is_not_new_or_a_match(logged):
    client, service = logged
    from ledger_helpers import incomplete_exam

    incomplete_exam(service, DAY, "CLO", "T-9111", ref="")
    before = state(service)
    for path, fields in ((PREVIEW, {}), ("/ledger/preview", {}),
                         ("/ledger/reconcile", dict(start=str(DAY), end=str(DAY)))):
        page = upload(client, ledger="clo", path=path, **fields)
        assert page.status_code == 409 and "검체 근거" in page.text and COMMIT not in page.text
        assert "엑셀에만 있는 행" not in page.text and "비교 항목 일치" not in page.text
    closing = client.get(f"/ledger/closing?start={DAY}&end={DAY}")
    assert "검체 근거 누락" in closing.text and "보류 1회차" in closing.text
    assert state(service) == before and not service._previews


def test_review_rechecks_prior_targets_before_showing_confirmation(logged):
    client, service = logged
    first, stale = issue(client, ledger="clo"), issue(client, ledger="clo")
    assert client.post(COMMIT, data=first).status_code == 200
    before = state(service)
    review = client.post(REVIEW, data=stale)
    assert review.status_code == 409 and "다시 대조" in review.text and "원기록" in review.text
    assert COMMIT not in review.text and "아직 저장 전" not in review.text
    reject(client, stale, 410)
    assert state(service) == before and len(before[2]) == len(before[-1]) == 1


def test_exception_after_real_commit_consumes_form(logged, monkeypatch):
    from contextlib import contextmanager
    from app.modules.endoscopy_pathology import manual_dashboard as dashboard

    client, service = logged
    form = issue(client)
    transaction = dashboard.database_transaction

    @contextmanager
    def lost_confirmation(engine):
        with transaction(engine) as db:
            yield db
        raise RuntimeError("SYNTHETIC_POST_COMMIT")

    with monkeypatch.context() as patch:
        patch.setattr(dashboard, "database_transaction", lost_confirmation)
        response = client.post(COMMIT, data=form)
    assert response.status_code == 500 and "처리 결과를 확인할 수 없습니다" in response.text
    assert "SYNTHETIC" not in response.text and COMMIT not in response.text
    before = state(service)
    assert len(before[0]) == len(before[2]) == len(before[-1]) == 1
    reject(client, form, 410)
    assert state(service) == before
