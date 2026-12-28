"""2C. 사전에 정한 합성 원행과 두 직원의 응답·파일·독립 SQL을 비교한다."""

from datetime import timedelta
from hashlib import sha256
import re
from uuid import uuid4

from openpyxl import load_workbook
import pytest

from app.main import create_app
from app.modules.endoscopy_pathology.manual_dashboard import ManualDashboardService
from app.modules.endoscopy_pathology.ledger_db import PostgresStore
from ledger_helpers import import_token
import test_auth_access_log as auth
import test_corrections as corrections
import test_excel_safety as excel
import test_intake_handoff as intake


engine, clean, clock, parts, logged = auth.engine, auth.clean, auth.clock, auth.parts, intake.logged
send = intake.send
DAY = excel.DAY


def output_form(client, ledger="clo"):
    html = client.get("/ledger/excel").text
    forms = re.findall(r'<form action="/ledger/export".*?</form>', html, re.S)
    form, = [f for f in forms if f'name="ledger" value="{ledger}"' in f]
    return dict(re.findall(r'name="(request_id|ledger|reviewed_id)" value="([^"]+)"', form))


def test_staff_shift_source_file_sql_and_changed_tab(logged, tmp_path, clock):
    a, service = logged
    source = ("T-9911", "합성대조", "F", "+")
    preview = excel.upload(a, excel.book(source[0], ledger="clo"), "clo")
    ref = preview.context["preview"]["reference"]
    form = dict(token=import_token(preview))
    assert send(a, excel.COMMIT, form).status_code == 200
    assert send(a, excel.COMMIT, form).status_code == 410
    with service.engine.connect() as db:
        db.exec_driver_sql("SET TRANSACTION READ ONLY")
        saved = db.exec_driver_sql("""
            SELECT e.id, p.chart_no,p.name,e.sex,r.result_code,f.targets,a.detail_count
            FROM exams e JOIN patients p ON e.patient_id=p.id JOIN exam_results r ON r.exam_id=e.id
            JOIN form_events f ON f.result_id=e.import_batch_id
            JOIN access_logs a ON a.outcome='IMPORTED:'||e.import_batch_id::text
             AND a.actor_id=f.actor_id AND a.subject_ref=e.patient_id::text AND a.action='IMPORT'
        """).one()
        assert tuple(saved[1:5]) == source and saved.detail_count == 1
        assert saved.targets == [dict(key=str(saved.id), kind="CLO", sheet="시트 1", row=2, version=0)]
    lookup = "/ledger/import/lookup"
    export = "/ledger/export"
    check = "/ledger/output-check"
    other = ManualDashboardService(clock=clock, store=PostgresStore(service.engine), export_dir=tmp_path)
    with auth.client_for(create_app(other, auth=a.app.state.auth)) as b:
        auth.login(b, "secondshift")
        page = send(b, lookup, dict(reference=ref))
        assert "성공 감사 일치" in page.text and f"/clo?selected_id={saved.id}" in page.text
        assert "확인 불가" in send(b, lookup, dict(reference="0" * 12)).text
        first, competing = output_form(a), output_form(b)
        assert send(b, export, first).status_code == 409
        assert send(a, export, dict(first, ledger="tissue")).status_code in (409, 422)
        results = intake.race(export, (a, first), (b, competing))
        assert sorted(r.status_code for r in results) == [303, 409]
        original, = service._store.exports()
        path, = tmp_path.glob("*.xlsx")
        assert tuple(load_workbook(path).active.values)[1][1:] == source
        assert "실제 파일 내용 일치" in send(b, check, dict(output_id=str(original.id))).text
        clock.moment += timedelta(seconds=2)
        retry = output_form(a)
        assert send(a, export, retry).status_code == 409
        assert send(a, export, dict(retry, reason="HANDOVER")).status_code == 303
        copies = list(tmp_path.glob("*.xlsx"))
        assert len(copies) == 2
        with service.engine.connect() as db:
            db.exec_driver_sql("SET TRANSACTION READ ONLY")
            proof = db.exec_driver_sql("""
              SELECT targets FROM form_events WHERE operation='OUTPUT' AND phase='DONE'
              AND targets->>'reason'='HANDOVER'
            """).scalar_one()
        assert proof["prior"] == str(original.id) and proof["printed"] == [[str(saved.id), 0, []]]
        assert proof["file"] == sha256((tmp_path / proof["name"]).read_bytes()).hexdigest()
        before = a.get("/ledger/closing").context["key"]
        stale = output_form(a)
        stop = f"/corrections/exam/{saved.id}"
        assert send(b, stop, corrections.form(b, stop)).status_code == 303
        assert send(a, export, dict(stale, reason="UPDATED")).status_code == 409
        current = a.get(f"/ledger/closing?prior={before}")
        assert "변경 감지" in current.text and "보류 1회차" in current.text
        assert current.context["rows"][0]["flags"] == ["CORRECTION"]
        assert a.get("/ledger/closing?q=hidden").status_code == 422
        assert "미결" in send(a, lookup, dict(reference=ref)).text
        assert "엑셀을 저장했습니다" not in a.get("/ledger/excel?notice=exported").text
    auth.make_staff(a.app.state.auth, "nurseshift", ["NURSE"])
    with auth.client_for(a.app) as nurse:
        auth.login(nurse, "nurseshift")
        for path, data in [(lookup, dict(reference=ref)), (check, dict(output_id=str(original.id)))]:
            response = send(nurse, path, data)
            assert response.status_code == 403 and str(saved.id) not in response.text and ref not in response.text


@pytest.mark.parametrize("case", ["legacy", "duplicate", "conflicting-audit"])
def test_import_lookup_does_not_infer_missing_or_ambiguous_link(logged, case):
    client, service = logged
    form = excel.issue(client, ledger="clo")
    assert client.post(excel.COMMIT, data=form).status_code == 200
    entry, = service._store.entries()
    batch = entry.import_batch_id
    reference = batch.hex[:12]
    path = "/ledger/import/lookup"
    assert "성공 감사 일치" in send(client, path, dict(reference=reference)).text
    if case == "conflicting-audit":
        with service.engine.connect() as db:
            actor = db.exec_driver_sql("SELECT id FROM staff WHERE username='firstshift'").scalar_one()
        client.app.state.access_log.record(actor_id=actor, actor_label="firstshift", client_ip="local",
                                           action="IMPORT", target_type="excel_preview",
                                           subjects=[str(entry.patient_id)], detail_count=1,
                                           outcome=f"IMPORTED:{batch}")
    else:
        if case == "legacy":
            reference = ("f" if reference[0] != "f" else "e") + reference[1:]
        with service.engine.begin() as db:
            db.exec_driver_sql("""
                INSERT INTO ledger_import_batches
                    (id, committed_at, digest, accepted, skipped, sheet_counts, created_at, updated_at)
                SELECT %s::uuid, committed_at, %s, accepted, skipped, sheet_counts, created_at, updated_at
                  FROM ledger_import_batches WHERE id=%s
            """, (reference + uuid4().hex[12:], sha256(b"synthetic historical batch").hexdigest(), batch))
    page = send(client, path, dict(reference=reference))
    assert "묶음 확인 불가" in page.text and "성공 감사 일치" not in page.text
    assert str(entry.id) not in page.text and str(batch) not in page.text


@pytest.mark.parametrize("damage", ["file", "missing", "orphan", "audit", "wrong-version"])
def test_output_fails_closed_after_restart(logged, clock, tmp_path, damage):
    a, service = logged
    key = service.register("CLO", "T-9900", "합성대조", DAY)
    form = output_form(a)
    path = "/ledger/export"
    if damage == "orphan":
        (tmp_path / "CLO대장_20261105_090000.xlsx").write_bytes(b"SYNTHETIC")
    elif damage == "wrong-version":
        service.receive(key, "", "+", "")
    else:
        assert send(a, path, form).status_code == 303
        original, = service._store.exports()
        file = tmp_path / original.file_name
        if damage == "file":
            file.write_bytes(b"SYNTHETIC_CHANGED")
        elif damage == "missing":
            file.rename(tmp_path / "preserved.xlsx")
        else:
            a.app.state.access_log.record(actor_id=original.actor_id, actor_label="firstshift", client_ip="local",
                                         action="EXPORT", target_type="excel_export", subjects=[str(uuid4())],
                                         detail_count=1, outcome=f"PREPARED:{original.id}")
    before = {p.name: p.read_bytes() for p in tmp_path.iterdir()}
    clock.moment += timedelta(seconds=5)
    reopened = ManualDashboardService(clock=clock, store=PostgresStore(service.engine), export_dir=tmp_path)
    with auth.client_for(create_app(reopened, auth=a.app.state.auth)) as b:
        auth.login(b, "firstshift")
        if damage not in ("orphan", "wrong-version"):
            form = dict(output_form(b), reason="CHECK", reviewed_id=str(original.id))
        assert send(b, path, form).status_code == 409
    assert {p.name: p.read_bytes() for p in tmp_path.iterdir()} == before


def test_lab_collision_both_sides_without_disclosing_other_id(logged):
    a, service = logged
    first, second = uuid4(), uuid4()
    for key, chart in ((first, "T-9922"), (second, "T-9923")):
        assert auth.lab_intake(a, auth.csrf(a), chart_no=chart, intake_id=str(key)).status_code == 303
    with service.engine.begin() as db:
        db.exec_driver_sql("UPDATE lab_cases SET report_ref='TEST-LAB-0101' WHERE id=%s", (first,))
    auth.source_order(service.engine, second, chart="T-9923")
    lab = a.app.state.lab_service
    for key, other in ((first, second), (second, first)):
        assert lab.case(key).order_state == "MISMATCH"
        detail = a.get(f"/corrections/lab/{key}").text
        assert "원의뢰 불일치" in detail and str(other) not in detail
    assert a.get("/ledger/closing").context["held"] == 2


def test_handoff_symbols_and_multilingual_letters(logged):
    a, service = logged
    service.register("BIOPSY", "T-9944", "합성인계", DAY, procedure_type="colon", specimen_count="2")
    form = intake.handoff(a)
    for name in ("…", "★+!", "👤", "１２３・", "⁕\u0301"):
        assert send(a, intake.HANDOFF, dict(form, receiver_name=name)).status_code == 422
    assert not service._store.handoffs()
    assert send(a, intake.HANDOFF, dict(form, registered_by="合成", handed_by="합성नमस्ते",
                                       receiver_name="테스트É")).status_code == 303


def test_closing_preserves_overlapping_critical_hold_and_correction(logged):
    a, service = logged
    key, path = corrections.lab(a)
    assert auth.lab_result(a, auth.csrf(a), key).status_code == 303
    case = f"/lab/cases/{key}/"
    assert send(a, case + "mark-critical", dict(version=2, critical_items="AST")).status_code == 303
    assert send(a, case + "hold", dict(version=3, reason="CORRECTION", confirmed="1")).status_code == 303
    assert send(a, path, corrections.form(a, path)).status_code == 303
    before = a.get("/ledger/closing")
    assert set(before.context["rows"][0]["flags"]) == {"CRITICAL", "HOLD", "CORRECTION"}
    assert send(a, case + "report-critical", dict(version=5, reported_items="AST")).status_code == 303
    now = a.get(f"/ledger/closing?prior={before.context['key']}")
    assert set(now.context["rows"][0]["flags"]) == {"HOLD", "CORRECTION"}
    assert "변경 감지" in now.text and "위급 미보고" in now.text


def test_missing_child_preserves_cancel_and_blocks_partial_handoff_and_paper(logged, tmp_path):
    from ledger_helpers import incomplete_exam

    client, service = logged
    good = service.register("BIOPSY", "T-9182", "합성정상", DAY, procedure_type="colon", specimen_count="3")
    old = intake.handoff(client, "3")
    service.register("CLO", "T-9181", "합성대조", DAY)
    lost = incomplete_exam(service, DAY, cancelled=True)
    before = excel.state(service)
    for query in ("", "?q=T-9182", "?stage=CLOSED&q=hidden"):
        html = client.get("/dashboard" + query).text
        assert 'action="/ledger/handoff"' not in html and str(lost) in html and "전체 인계 중지" in html
    assert "3병" in client.get(f"/dashboard?selected_id={good}").text
    assert send(client, intake.HANDOFF, old).status_code == 409
    assert send(client, intake.HANDOFF, dict(old, request_id=str(uuid4()))).status_code == 409
    detail = client.get(f"/dashboard?selected_id={lost}")
    assert detail.status_code == 200 and "검체 근거 누락" in detail.text and "읽기 전용" in detail.text
    assert str(lost) in client.get("/corrections").text
    stop = client.get(f"/corrections/exam/{lost}").text
    assert "취소 요청 미결" in stop and "검체 근거 누락" in stop and 'name="request_id"' not in stop
    closing = client.get("/ledger/closing")
    row, = [r for r in closing.context["rows"] if r["key"] == str(lost)]
    assert row["version"] == 1 and set(row["flags"]) == {"INCOMPLETE", "CORRECTION", "BOTTLES"}
    for form in ("pathology", "specimen"):
        page = client.get(f"/ledger/paper?form={form}&date_from={DAY}&date_to={DAY}")
        assert "검체 근거 누락" in page.text and str(lost) in page.text and ">N<" not in page.text
        assert "이 기간에 기록이 없습니다" not in page.text
        assert send(client, "/ledger/paper/export", dict(form=form, date_from=str(DAY), date_to=str(DAY),
                    request_id=str(uuid4()))).status_code == 409
    issued = output_form(client, "tissue")
    assert send(client, "/ledger/export", issued).status_code == 409
    with service.engine.connect() as db:
        claims = db.exec_driver_sql("SELECT targets FROM form_events WHERE request_id=%s",
                                     (issued["request_id"],)).scalar_one()
        assert any(k == str(lost) and v == 1 and "INCOMPLETE" in f for k, v, f in claims["versions"])
        assert db.exec_driver_sql("SELECT count(*) FROM form_events WHERE operation='HANDOFF'").scalar_one() == 1
        assert not db.exec_driver_sql("SELECT 1 FROM access_logs WHERE action IN ('EXPORT','EXPORT_FILE') "
                                      "OR target_type='ledger_handoff'").first()
    assert excel.state(service) == before and not service._store.exports() and not list(tmp_path.glob("*.xlsx"))


@pytest.mark.parametrize("mode,change", [("ROW EXCLUSIVE", "normal"), ("SHARE UPDATE EXCLUSIVE", "normal"),
                                         ("ROW EXCLUSIVE", "version"), ("ROW EXCLUSIVE", "timeout")])
def test_publication_wait_is_bounded_and_rechecks_sources(logged, tmp_path, monkeypatch, mode, change):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event
    from time import monotonic, sleep

    import app.modules.endoscopy_pathology.manual_dashboard as dashboard

    a, service = logged
    key = service.register("CLO", "T-9520", "합성대기", DAY)
    form = output_form(a)
    ready, resume = Event(), Event()
    original = dashboard.after_commit

    def schedule(engine, action):
        def before_publish():
            ready.set()
            assert resume.wait(5)
            action()
        original(engine, before_publish)

    monkeypatch.setattr(dashboard, "after_commit", schedule)
    with ThreadPoolExecutor(2) as pool, auth.client_for(a.app) as b:
        job = pool.submit(send, a, "/ledger/export", form)
        assert ready.wait(5)
        with service.engine.begin() as gate:
            gate.exec_driver_sql(f"LOCK TABLE exams IN {mode} MODE")
            resume.set()
            deadline = monotonic() + 2
            while not gate.exec_driver_sql("SELECT 1 FROM pg_locks WHERE relation='exams'::regclass "
                                           "AND mode='ShareLock' AND NOT granted").first():
                assert not job.done() and monotonic() < deadline
                sleep(.01)
            assert pool.submit(auth.login, b, "secondshift").result(timeout=2).status_code == 303
            assert pool.submit(b.get, "/clo").result(timeout=2).status_code == 200
            assert not list(tmp_path.glob("*.xlsx"))
            if change == "timeout":
                assert "대기 시간" in job.result(timeout=6).text
            else:
                if change == "version":
                    gate.exec_driver_sql("UPDATE exams SET version=version+1 WHERE id=%s", (key,))
                sleep(1)
        response = job.result(timeout=5)
    ok = change == "normal"
    assert response.status_code == (303 if ok else 409)
    with service.engine.connect() as db:
        assert db.exec_driver_sql("SHOW lock_timeout").scalar_one() == "0"
        assert db.exec_driver_sql("SHOW statement_timeout").scalar_one() == "0"
        assert db.exec_driver_sql("SELECT outcome FROM access_logs WHERE action='EXPORT_FILE' AND target_type=%s",
                                  (form["request_id"],)).scalars().all() == ["PUBLISHED" if ok else "FAILED"]
    assert len(list(tmp_path.glob("*.xlsx"))) == int(ok)
    if not ok:
        assert send(a, "/ledger/export", output_form(a)).status_code == 409
        assert not list(tmp_path.glob("*.xlsx"))


@pytest.mark.parametrize("timing", ["insert", "commit"])
def test_closing_audit_and_evidence_rollback_together(logged, caplog, timing):
    from sqlalchemy import event

    a, service = logged
    key = service.register("CLO", "T-9721", "합성감사", DAY)
    seen = set()

    def observe(db, cursor, statement, *args):
        if statement.startswith("INSERT INTO access_logs"):
            seen.add(db)
            if timing == "insert":
                raise RuntimeError(f"PRIVATE_SQL T-9721 {key}")

    def commit(db):
        if db in seen:
            raise RuntimeError(f"PRIVATE_SQL T-9721 {key}")

    event.listen(service.engine, "before_cursor_execute", observe)
    event.listen(service.engine, "commit", commit)
    try:
        page = a.get("/ledger/closing")
    finally:
        event.remove(service.engine, "before_cursor_execute", observe)
        event.remove(service.engine, "commit", commit)
    assert seen and page.status_code == 500 and "no-store" in page.headers["cache-control"]
    assert "마감 대조 다시 조회" in page.text and "CLOSE_CHECK RuntimeError" in caplog.text
    assert all(word not in page.text + caplog.text for word in ("T-9721", str(key), "PRIVATE_SQL"))
    with service.engine.connect() as db:
        assert not db.exec_driver_sql("SELECT 1 FROM form_events WHERE operation='CLOSE_CHECK'").first()
        assert not db.exec_driver_sql("SELECT 1 FROM access_logs WHERE target_type='closing'").first()


@pytest.mark.parametrize("table,when", [
    ("form_events", "NEW.operation = 'CLOSE_CHECK'"), ("access_logs", "NEW.target_type = 'closing'")])
def test_closing_never_keeps_only_evidence_or_only_audit(logged, caplog, table, when):
    # INSERT가 오류 없이 생략되는 경우다(G22). 근거와 감사를 함께 취소하고 대조 번호를 보여 주지 않는다.
    a, service = logged
    service.register("CLO", "T-9723", "합성근거", DAY)

    def count():
        with service.engine.connect() as db:
            return db.exec_driver_sql("""SELECT (SELECT count(*) FROM form_events WHERE operation='CLOSE_CHECK'),
                (SELECT count(*) FROM access_logs WHERE target_type='closing')""").one()

    with auth.insert_fault(service.engine, table, "RETURN NULL;", f"WHEN ({when})"):
        page = a.get("/ledger/closing")
        assert page.status_code == 500 and "마감 보류를 유지" in page.text
        assert "CLOSE_CHECK RuntimeError" in caplog.text and "T-9723" not in page.text + caplog.text
        assert not re.search(r"[a-f0-9]{8}-[a-f0-9-]{27}", page.text + caplog.text) and count() == (0, 0)
    assert a.get("/ledger/closing").status_code == 200 and count() == (1, 1)


@pytest.mark.parametrize("session", ["logout", "expired", "inactive", "denied", "valid"])
def test_closing_rechecks_after_real_audit_wait(logged, clock, monkeypatch, session):
    from concurrent.futures import ThreadPoolExecutor

    from app.kernel.access_log import LOCK_KEY
    from app.kernel.web import SESSION_COOKIE

    a, service = logged
    auth_service = a.app.state.auth
    key = service.register("CLO", "T-9722", "합성세션", DAY)
    with ThreadPoolExecutor(1) as pool:
        with service.engine.begin() as gate:
            gate.exec_driver_sql("SELECT pg_advisory_xact_lock(%s)", (LOCK_KEY,))
            job = pool.submit(a.get, "/ledger/closing")
            excel.wait_for_lock(gate, LOCK_KEY, job)
            if session == "logout":
                auth_service.logout(a.cookies[SESSION_COOKIE])
            elif session == "expired":
                clock.moment += timedelta(days=1)
            elif session == "inactive":
                from sqlalchemy import false, select
                import app.kernel.auth as auth_db

                # 계정은 변경하지 않는다. 재확인 SELECT의 합성 직원만 비활성으로 읽는다.
                inactive = select(*(false().label("active") if c.name == "active" else c
                                    for c in auth_db.staff.c)).subquery()
                monkeypatch.setattr(auth_db, "staff", inactive)
            elif session == "denied":
                # 실제 계정의 권한을 바꾸지 않고 재조회 결과만 대체한다.
                monkeypatch.setattr(auth_service, "_roles", lambda *_: frozenset())
            else:
                gate.exec_driver_sql("UPDATE exams SET version=version+1 WHERE id=%s", (key,))
        page = job.result(timeout=5)
    assert "no-store" in page.headers["cache-control"]
    if session == "valid":
        assert page.status_code == 200 and page.context["rows"][0]["version"] == 0
        assert a.get("/ledger/closing").context["rows"][0]["version"] == 1
    else:
        assert page.status_code == 403 and str(key) not in page.text and "현재 조회 근거" not in page.text


def test_stale_result_invalid_input_and_output_typo_return_only_to_verified_source(logged, tmp_path):
    a, service = logged
    clo = service.register("CLO", "T-9261", "합성구탭", DAY)
    stool = service.register("STOOL", "T-9262", "합성형식", DAY)
    path = f"/ledger/cases/{clo}/receive"
    assert send(a, path, dict(result_notation="+")).status_code == 303
    before = excel.state(service)
    for key, ledger, action, value, code in (
            (clo, "clo", "receive", "-", 409), (stool, "fobt", "receive", "PRIVATE!", 422),
            (stool, "fobt", "decide", "", 400)):
        page = send(a, f"/ledger/cases/{key}/{action}", dict(result_notation=value, kind="BIOPSY"))
        assert page.status_code == code and "no-store" in page.headers["cache-control"]
        assert all(v not in page.text for v in ("T-9261", "T-9262", "PRIVATE!", "합성구탭", "합성형식"))
        url = f"/{ledger}?selected_id={key}"
        assert f'href="{url}"' in page.text and page.text.count("selected_id=") == 1
        assert a.get(url).context["selected"].id == key
    for invalid in ("PRIVATE!", str(uuid4())):
        page = send(a, "/ledger/output-check", dict(output_id=invalid))
        assert invalid not in page.text and "재출력" in page.text and 'href="/ledger/excel' in page.text
        assert "별도 사본만 수정" not in page.text and "selected_id=" not in page.text
        if invalid == "PRIVATE!":
            assert page.status_code == 422 and 'href="/ledger/excel#output-check"' in page.text
            assert 'href="/dashboard"' not in page.text
    missing = uuid4()
    page = send(a, f"/ledger/cases/{missing}/receive", dict(result_notation="-"))
    assert page.status_code == 404 and str(missing) not in page.text and "selected_id=" not in page.text
    # GET 복귀가 갱신하는 규칙 실행 이력과 별개로 원접수·검체·결과·인계는 그대로다.
    assert excel.state(service)[:7] == before[:7] and not list(tmp_path.glob("*.xlsx"))
    assert len([r for r in auth.logs(service.engine) if r.target_type == "ledger_result"]) == 1


def paper_form(client, form, start=DAY, end=DAY):
    page = client.get(f"/ledger/paper?form={form}&date_from={start}&date_to={end}")
    element = page.text.split('action="/ledger/paper/export"', 1)[1].split("</form>", 1)[0]
    return dict(re.findall(r'name="(form|date_from|date_to|request_id|reviewed_id)" value="([^"]+)"', element))


def published_locations(client, service, folder, data, path="/ledger/paper/export"):
    from zipfile import ZipFile
    assert send(client, path, data).status_code == 303
    page = send(client, "/ledger/output-check", dict(output_id=data["request_id"]))
    assert "실제 파일 내용 일치" in page.text
    proof = page.context["proof"]
    file = folder / proof["record"].file_name
    with ZipFile(file) as archive:
        xml = b"".join(archive.read(name) for name in archive.namelist())
        assert all(str(e.id).encode() not in xml for e in service._store.entries())
    rows = proof["rows"]
    assert re.findall(r'selected_id=([a-f0-9-]+)', page.text) == [row["key"] for row in rows]
    return load_workbook(file).active, rows


def test_printed_positions_follow_actual_pairs_repeats_and_changed_copy(logged, tmp_path, clock):
    client, service = logged
    expected = []
    for chart, n in (("T-9531", 2), ("T-9532", 1)):
        for kind in ["BIOPSY"] + ["CLO"] * n:
            expected.append(service.register(kind, chart, "합성반복", DAY, procedure_type="stomach",
                                             specimen_count="3" if kind == "BIOPSY" else ""))
            clock.moment += timedelta(seconds=2)
    paper = paper_form(client, "specimen")
    sheet, rows = published_locations(client, service, tmp_path, paper)
    assert [r["key"] for r in rows] == list(map(str, expected))
    assert [r["row"] for r in rows] == [4, 5, 6, 7, 7]
    assert all(r["sheet"] == sheet.title and r["slot"] == "" and r["version"] == 0 for r in rows)
    assert "미시행" in sheet["A2"].value and "3병" in sheet["E4"].value and sheet["F4"].value == "N"
    assert sheet["E5"].value == sheet["E6"].value == "N"
    assert sheet["F5"].value == sheet["F6"].value == sheet["F7"].value == "Y"
    assert "3병" in sheet["E7"].value
    first = output_form(client)
    original, links = published_locations(client, service, tmp_path, first, "/ledger/export")
    assert original["E2"].value is None and original["E3"].value is None
    assert {r["key"] for r in links[:2]} == {str(expected[1]), str(expected[2])}
    service.receive(expected[1], "", "+", "")
    clock.moment += timedelta(seconds=2)
    with auth.client_for(client.app) as other:
        auth.login(other, "secondshift")
        new = dict(output_form(other), reason="HANDOVER")
        copy, links = published_locations(other, service, tmp_path, new, "/ledger/export")
    assert new["reviewed_id"] == first["request_id"]
    assert [r["row"] for r in links] == [2, 3, 4]
    for r in links:
        changed = r["key"] == str(expected[1])
        assert r["version"] == int(changed)
        assert copy.cell(r["row"], 5).value == ("+" if changed else None)
    assert original["E2"].value is None and original["E3"].value is None


def test_two_up_actual_cells_across_page_break(logged, tmp_path, clock):
    client, service = logged
    ids = {}
    for index in range(41):
        chart = f"T-96{index:02d}"
        ids[chart] = str(service.register("STOOL", chart, "합성좌우", DAY))
        clock.moment += timedelta(seconds=1)
    sheet, links = published_locations(client, service, tmp_path, paper_form(client, "fobt"))
    assert len(links) == 41 and links[-1]["row"] == 24 and links[-1]["slot"] == "왼쪽"
    assert {(r["row"], r["slot"]) for r in links[:2]} == {(4, "왼쪽"), (4, "오른쪽")}
    for r in links:
        chart = sheet.cell(r["row"], 2 if r["slot"] == "왼쪽" else 9).value
        assert ids[chart] == r["key"] and r["sheet"] == sheet.title


def test_overlapping_paper_reprint_race_and_independent_day(logged, tmp_path, clock):
    from paper_evidence import PaperLedger, Source

    a, service = logged
    sources = []
    for i in range(2):
        chart, day = f"T-98{i}1", DAY - timedelta(days=i)
        key = service.register("BIOPSY", chart, "합성기간", day, procedure_type="stomach", specimen_count="3")
        sources.append(Source(key, day, chart))
    plan = PaperLedger(service.engine, tmp_path, sources)
    path = "/ledger/paper/export"
    original = paper_form(a, "pathology")
    first = plan.plan(original, "firstshift")
    first.response(send(a, path, original), 303, "PUBLISHED")
    plan.check()
    clock.moment += timedelta(seconds=2)
    other = ManualDashboardService(clock=clock, store=PostgresStore(service.engine), export_dir=tmp_path)
    with auth.client_for(create_app(other, auth=a.app.state.auth)) as b:
        auth.login(b, "secondshift")
        old_day = DAY - timedelta(days=1)
        separate = paper_form(b, "pathology", old_day, old_day)
        second = plan.plan(separate, "secondshift")
        second.response(send(b, path, separate), 303, "PUBLISHED")
        plan.check()
        clock.moment += timedelta(seconds=2)
        one = dict(paper_form(a, "pathology", old_day), reason="HANDOVER")
        two = dict(paper_form(b, "pathology", old_day), reason="CHECK")
        history = [first.key, second.key]
        requests = [plan.plan(one, "firstshift", history, prior=second.key, reason="HANDOVER"),
                    plan.plan(two, "secondshift", history, prior=second.key, reason="CHECK")]
        results = intake.race(path, (a, one), (b, two))
        assert sorted(r.status_code for r in results) == [303, 409]
        for attempt, reply in zip(requests, results, strict=True):
            attempt.response(reply, reply.status_code, "PUBLISHED" if reply.status_code == 303 else "ISSUED")
        before = plan.check()
        assert len(plan.frozen) == 3
        assert send(a, path, one).status_code == send(b, path, two).status_code == 409
        assert plan.check() == before


def test_incomplete_only_takes_priority_over_empty_export(logged, tmp_path):
    from ledger_helpers import incomplete_exam

    a, service = logged
    lost = incomplete_exam(service, DAY)
    assert send(a, "/ledger/export", output_form(a, "tissue")).status_code == 409
    for form in ("specimen", "pathology"):
        data = paper_form(a, form)
        assert send(a, "/ledger/paper/export", data).status_code == 409
        with service.engine.connect() as db:
            issued = db.exec_driver_sql("SELECT targets FROM form_events WHERE request_id=%s",
                                        (data["request_id"],)).scalar_one()
        assert issued["versions"] == [[str(lost), 0, ["BOTTLES", "INCOMPLETE"]]]
    with service.engine.connect() as db:
        assert not db.exec_driver_sql("SELECT 1 FROM access_logs WHERE action IN ('EXPORT','EXPORT_FILE')").first()
        assert not db.exec_driver_sql("SELECT 1 FROM specimens").first()
    assert not service._store.exports() and not list(tmp_path.glob("*.xlsx"))


def test_older_unordered_output_cannot_authorize_a_new_copy(logged, clock, tmp_path):
    from dataclasses import replace

    from app.kernel.form_requests import FormJournal, digest

    a, service = logged
    key = service.register("CLO", "T-9726", "합성과거", DAY)
    first = output_form(a)
    assert send(a, "/ledger/export", first).status_code == 303
    file, = tmp_path.glob("*.xlsx")
    original = file.read_bytes()
    # 이전 형식의 근거를 별도 append-only 요청에 기록한다. 현재 이력은 변경하지 않는다.
    with service.engine.connect() as db:
        actor, current = db.exec_driver_sql("""
            SELECT actor_id, targets FROM form_events WHERE request_id=%s AND phase='DONE'
        """, (first["request_id"],)).one()
    record, = service._store.exports()
    past = tmp_path / f"{record.scope}_20261104_121212.xlsx"
    past.write_bytes(original)
    prior = replace(record, id=uuid4(), file_name=past.name, exported_at=record.exported_at - timedelta(days=1))
    service._store.write(export=prior)
    old = {k: v for k, v in current.items() if k != "locations"}
    old["name"] = past.name
    forms = FormJournal(service.engine, clock)
    forms.append(prior.id, actor, "OUTPUT", "ISSUED", targets=old["binding"])
    forms.append(prior.id, actor, "OUTPUT", "DONE", digest(old), old, prior.id)
    a.app.state.access_log.record(actor_id=actor, actor_label="firstshift", client_ip="local",
                                  action="EXPORT", target_type=old["target"], subjects=old["subjects"],
                                  detail_count=1, outcome=f"PREPARED:{prior.id}")
    a.app.state.access_log.record(actor_id=actor, actor_label="firstshift", client_ip="local",
                                  action="EXPORT_FILE", target_type=str(prior.id), detail_count=1, outcome="PUBLISHED")
    assert service._store.exports(prior.id)[0].publication == "PUBLISHED"
    page = send(a, "/ledger/output-check", dict(output_id=str(prior.id)))
    assert "근거 확인 불가" in page.text and str(key) not in page.text
    clock.moment += timedelta(seconds=2)
    assert send(a, "/ledger/export", dict(output_form(a), reason="CHECK")).status_code == 409
    assert set(tmp_path.glob("*.xlsx")) == {file, past} and file.read_bytes() == past.read_bytes() == original


def test_stale_first_form_racing_reviewed_copy_cannot_publish(logged, clock, tmp_path):
    a, service = logged
    service.register("CLO", "T-9729", "합성사본", DAY)
    other = ManualDashboardService(clock=clock, store=PostgresStore(service.engine), export_dir=tmp_path)
    with auth.client_for(create_app(other, auth=a.app.state.auth)) as b:
        auth.login(b, "secondshift")
        stale = output_form(a)
        first = output_form(b)
        assert send(b, "/ledger/export", first).status_code == 303
        file, = tmp_path.glob("*.xlsx")
        original = file.read_bytes()
        clock.moment += timedelta(seconds=2)
        copy = dict(output_form(b), reason="CHECK")
        assert copy["reviewed_id"] == first["request_id"]
        responses = intake.race("/ledger/export", (a, stale), (b, copy))
        assert [r.status_code for r in responses] == [409, 303]
    assert file.read_bytes() == original and len(list(tmp_path.glob("*.xlsx"))) == 2
    with service.engine.connect() as db:
        rows = db.exec_driver_sql("""
            SELECT x.id::text, f.targets->>'prior', a.outcome FROM ledger_exports x
            JOIN form_events f ON f.request_id=x.id AND f.phase='DONE'
            JOIN access_logs a ON a.action='EXPORT_FILE' AND a.target_type=x.id::text
            ORDER BY x.exported_at
        """).all()
    assert rows == [(first["request_id"], None, "PUBLISHED"),
                    (copy["request_id"], first["request_id"], "PUBLISHED")]


@pytest.mark.parametrize("case", ["tissue", "followups", "paper"])
def test_output_capacity_follows_auth_and_precedes_preparation(parts, tmp_path, case):
    from contextlib import ExitStack

    app, accounts, logger, service = parts
    actor = auth.make_staff(accounts, "exporter", ["ADMIN"])
    auth.make_staff(accounts, "viewer", ["NURSE"])
    path, fields = auth._export_case(service, case, actor)
    with auth.client_for(app) as client, auth.client_for(app) as viewer:
        with ExitStack() as occupied:
            for _ in range(service.maximum_outputs):
                assert service._output_slots.acquire(blocking=False)
                occupied.callback(service._output_slots.release)
            assert client.post(path, data=fields).status_code == 401
            assert auth.login(viewer, "viewer").status_code == 303
            assert send(viewer, path, fields).status_code == 403
            assert auth.login(client, "exporter").status_code == 303
            assert client.post(path, data=fields).status_code == 403
            page = send(client, path, fields)
            assert page.status_code == 409 and "동시 출력" in page.text and "재전송·재출력 중지" in page.text
            assert not list(tmp_path.iterdir())
            with service.engine.connect() as db:
                assert db.exec_driver_sql("SELECT phase FROM form_events WHERE request_id=%s",
                                          (fields["request_id"],)).scalars().all() == ["ISSUED"]
                assert not db.exec_driver_sql("SELECT 1 FROM ledger_exports").first()
                assert not db.exec_driver_sql("SELECT 1 FROM access_logs WHERE action IN ('EXPORT','EXPORT_FILE')").first()
                assert db.exec_driver_sql("SELECT count(*) FROM access_logs WHERE action='DENIED' "
                                          "AND target_type='excel.export'").scalar_one() == 1
    assert logger.verify()["ok"]


def test_output_lock_preserves_existing_timeouts(clean):
    from app.modules.endoscopy_pathology.output_control import _bounded_statement

    with clean.begin() as db:
        db.exec_driver_sql("SET LOCAL statement_timeout = '375ms'")
        db.exec_driver_sql("SET LOCAL lock_timeout = '125ms'")
        # 4C 제한보다 짧은 기존 시한을 문장 안에서도 유지하고 성공 뒤 원복한다.
        _bounded_statement(db, "SELECT 1 / (current_setting('statement_timeout') = '375ms')::int", 2000)
        _bounded_statement(db, "SELECT 1 / (current_setting('statement_timeout') = '200ms')::int", 200)
        assert db.exec_driver_sql("SHOW statement_timeout").scalar_one() == "375ms"
        assert db.exec_driver_sql("SHOW lock_timeout").scalar_one() == "125ms"
