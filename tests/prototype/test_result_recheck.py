"""확정 응답을 놓친 뒤의 PDF 재확정·일괄 지시 재전송. 재제출을 권하지 않고 원장부로 되돌린다."""

from http.client import HTTPConnection
import re
import time
from datetime import timedelta
from urllib.parse import urlencode
from uuid import uuid4

import pytest

from app.kernel.access_log import LOCK_KEY
from app.kernel.database import after_commit
import test_excel_safety as excel
from pdf_helpers import pdf_bytes
from uvicorn_helpers import loopback_client, loopback_server


engine, clean, clock, parts, logged = excel.engine, excel.clean, excel.clock, excel.parts, excel.logged
auth = excel.auth
GUIDE = "앞서 확정을 눌렀다면 저장됐을 수 있으니 다시 제출하지 말고 혈액 장부에서 같은 회차를 재조회하세요."
BULK, BULK_GUIDE = "/ledger/bulk-decide", "원래 장부에서 선택한 건을 모두 재조회하세요"


def lab_case(client, service):
    case_id, kinds = uuid4(), ("일반검진6종", "추가b형간염", "추가c형간염")
    auth.source_order(service.engine, case_id, "TEST-PDF-0001", chart="T-PDF0001", name="테스트PDF", kinds=kinds)
    assert auth.lab_intake(client, auth.csrf(client), intake_id=str(case_id), report_ref="TEST-PDF-0001",
                           chart_no="T-PDF0001", patient_name="테스트PDF", exam_kinds=list(kinds)).status_code == 303
    return case_id


def preview(client, case_id):
    result = client.post(f"/lab/pdf/preview/{case_id}", data=dict(csrf_token=auth.csrf(client)),
                         files={"file": ("synthetic.pdf", pdf_bytes())}, follow_redirects=False)
    assert result.status_code == 303
    return result.headers["location"]


def commit(client, page):
    return client.post(page.replace("/preview/", "/commit/"),
                       data=dict(csrf_token=auth.csrf(client), acknowledged="1"), follow_redirects=False)


def saved(service, target="lab_pdf_commit"):
    """결과가 있는 회차, 원장 지시, 성공 감사의 전체 행. 재시도가 하나라도 바꾸면 달라진다."""
    with service.engine.connect() as db:
        return [db.exec_driver_sql(sql).all() for sql in (
            "SELECT to_jsonb(t) FROM lab_cases t WHERE result_received ORDER BY id",
            "SELECT to_jsonb(t) FROM doctor_reviews t ORDER BY id",
            f"SELECT to_jsonb(t) FROM access_logs t WHERE target_type='{target}' ORDER BY sequence_no")]


def abandon(service, client, path, data):
    """서버가 감사 잠금을 기다리는 동안 직원 쪽 연결을 끊는다. 서버는 끝까지 처리하지만 응답은 받지 못한다."""
    with service.engine.begin() as gate:
        gate.exec_driver_sql("SELECT pg_advisory_xact_lock(%s)", (LOCK_KEY,))
        connection = HTTPConnection("127.0.0.1", client.base_url.port, timeout=10)
        connection.request("POST", path, body=urlencode(data, doseq=True), headers={
            "Cookie": client.headers["Cookie"], "Content-Type": "application/x-www-form-urlencoded"})
        deadline = time.monotonic() + 10
        while not gate.exec_driver_sql("SELECT EXISTS(SELECT 1 FROM pg_locks WHERE locktype='advisory' AND objid=%s "
                                       "AND NOT granted)", (LOCK_KEY,)).scalar_one():
            assert time.monotonic() < deadline
            time.sleep(0.01)
        connection.close()


def wait_saved(service, target, count):
    deadline = time.monotonic() + 10
    while len(saved(service, target)[2]) != count:
        assert time.monotonic() < deadline
        time.sleep(0.02)
    return saved(service, target)


def stopped(response, status, *hidden):
    assert response.status_code == status and response.headers["cache-control"] == "no-store"
    assert GUIDE in response.text and "다시 올려 주세요" not in response.text and "<form" not in response.text
    assert not any(str(word) in response.text for word in hidden)


def test_pdf_commit_without_response_then_retry_from_every_old_tab(logged, loopback_listener):
    first, service = logged
    case_id = lab_case(first, service)
    with (loopback_server(first.app, {}, loopback_listener) as url,
          loopback_client(url, "firstshift", auth.PASSWORD) as a, loopback_client(url, "secondshift", auth.PASSWORD) as b):
        page, other = preview(a, case_id), preview(a, case_id)
        assert "대조한 결과 저장" in a.get(page).text  # 정상 최초 입력 화면은 그대로다.
        abandon(service, a, page.replace("/preview/", "/commit/"), dict(csrf_token=auth.csrf(a), acknowledged="1"))
        before = wait_saved(service, "lab_pdf_commit", 1)
        assert len(before[0]) == 1
        # 확정에 쓴 토큰과 다른 직원의 세션에는 회차·환자·저장 여부를 알리지 않고 장부로만 보낸다.
        for browser in (a, b):
            for response in (commit(browser, page), browser.get(page)):
                stopped(response, 404, case_id, "T-PDF0001", "테스트PDF", "이미 결과")
                assert "재제출 중지" in response.text and 'href="/lab"' in response.text
        # 같은 직원이 열어 둔 다른 탭은 소유자가 확인되므로 같은 회차로 돌아간다.
        old = a.get(other)
        assert old.status_code == 200 and GUIDE in old.text and "대조한 결과 저장" not in old.text
        assert "다른 파일로" not in old.text and f'href="/lab?selected_id={case_id}"' in old.text
        retried = commit(a, other)
        stopped(retried, 422, "T-PDF0001", "테스트PDF")
        assert f'href="/lab?selected_id={case_id}"' in retried.text
        upload = a.get(f"/lab/pdf/{case_id}")
        assert "다시 올리지 말고" in upload.text and 'type="file"' not in upload.text
        assert a.get(f"/lab?selected_id={case_id}").status_code == 200
        assert saved(service) == before


def test_pdf_unknown_response_keeps_the_same_case_guide(logged, monkeypatch):
    client, service = logged
    case_id, logger = lab_case(client, service), client.app.state.access_log
    page, original = preview(client, case_id), logger.record

    def lost():
        raise RuntimeError("PRIVATE_LOST")

    def record(**values):
        original(**values)
        if values["target_type"] == "lab_pdf_commit":
            after_commit(service.engine, lost)

    with monkeypatch.context() as patch:
        patch.setattr(logger, "record", record)
        failed = commit(client, page)
    assert failed.status_code == 500 and "미저장으로 단정할 수 없습니다" in failed.text
    before = saved(service)
    assert [len(part) for part in before] == [1, 0, 1]
    old = client.get(page)
    assert old.status_code == 200 and GUIDE in old.text and "다시 올려 주세요" not in old.text
    stopped(commit(client, page), 422)
    assert saved(service) == before


@pytest.mark.parametrize("confirmed", [False, True])
def test_pdf_expired_preview_and_lost_session_go_back_to_the_ledger(logged, clock, confirmed):
    client, service = logged
    case_id = lab_case(client, service)
    pages = [preview(client, case_id) for _ in range(3)]
    if confirmed:
        assert commit(client, pages.pop()).status_code == 303
    before = saved(service)
    assert [len(part) for part in before] == [int(confirmed), 0, int(confirmed)]
    for minutes in (8, 8):  # 로그인은 유지하고 미리보기만 15분을 넘긴다.
        clock.moment += timedelta(minutes=minutes)
        auth.csrf(client)
    # 저장 전이든 후든 같은 문구다. 만료만으로 저장 여부를 말하지 않는다.
    for response in (client.get(pages[0]), commit(client, pages[1])):
        stopped(response, 410, case_id, "T-PDF0001", "이미 결과")
        assert 'href="/lab"' in response.text
    client.cookies.clear()
    ended = client.post(pages[0].replace("/preview/", "/commit/"), data=dict(csrf_token="x", acknowledged="1"))
    assert ended.status_code == 401 and str(case_id) not in ended.text and 'href="/lab"' in ended.text
    assert saved(service) == before


def reported(service, kind, *charts):
    keys = [service.register(kind, chart, "합성일괄", excel.DAY) for chart in charts]
    for key in keys:
        service.receive(key, "", "Negative 1", "")
    return keys


@pytest.mark.parametrize("partly", [False, True])
def test_bulk_resend_does_not_claim_completion(logged, loopback_listener, partly):
    client, service = logged
    auth.make_staff(client.app.state.auth, "bulkdoctor", ["DOCTOR"])
    keys = reported(service, "STOOL", "T-9821", "T-9822")
    sent = keys[:1] if partly else keys
    with (loopback_server(client.app, {}, loopback_listener) as url,
          loopback_client(url, "bulkdoctor", auth.PASSWORD) as doctor):
        form = dict(entry_ids=[str(k) for k in sent], reason="합성 지시", ledger="fobt", csrf_token=auth.csrf(doctor))
        abandon(service, doctor, BULK, form)
        before = wait_saved(service, "ledger_decision_bulk", len(sent))
        assert len(before[1]) == len(sent)
        resent = doctor.post(BULK, data={**form, "entry_ids": [str(k) for k in keys]})
        assert resent.status_code == 400 and resent.headers["cache-control"] == "no-store"
        assert BULK_GUIDE in resent.text and "처리됐을 수 있으니" in resent.text and "결과 입력 후" not in resent.text
        assert 'href="/fobt?stage=ALL"' in resent.text and "<form" not in resent.text
        assert not any(word in resent.text for word in (*map(str, keys), "T-9821", "합성일괄", "합성 지시"))
        ledger = doctor.get("/fobt?stage=ALL").text
        assert "T-9821" in ledger and "T-9822" in ledger
        # 정해지지 않은 장부 이름은 주소로 쓰지 않고, 다른 장부를 원래 장부라고 하지도 않는다.
        unknown = doctor.post(BULK, data={**form, "ledger": "//evil"}).text
        assert "확인할 수 없습니다" in unknown and 'href="/">' in unknown and "evil" not in unknown
        assert saved(service, "ledger_decision_bulk") == before
    auth.make_staff(client.app.state.auth, "bulknurse", ["NURSE"])
    assert auth.login(client, "bulknurse").status_code == 303
    denied = client.post(BULK, data={**form, "csrf_token": auth.csrf(client)})
    assert denied.status_code == 403 and saved(service, "ledger_decision_bulk")[1] == before[1]


@pytest.mark.parametrize("operation", ["bulk", "bulk-one", "pdf"])
def test_omitted_success_audit_cancels_the_business_change(logged, operation):
    client, service = logged
    if operation == "pdf":
        target, case_id = "lab_pdf_commit", lab_case(client, service)
        page = preview(client, case_id)

        def send():
            return commit(client, page)
    else:
        target = "ledger_decision_bulk"
        auth.make_staff(client.app.state.auth, "bulkdoctor", ["DOCTOR"])
        keys = reported(service, "STOOL", "T-9831", "T-9832")
        assert auth.login(client, "bulkdoctor").status_code == 303
        form = dict(entry_ids=[str(k) for k in keys], reason="합성 지시", ledger="fobt", csrf_token=auth.csrf(client))

        def send():
            return client.post(BULK, data=form, follow_redirects=False)
    before = saved(service, target)
    assert before == [[], [], []]
    when = f"NEW.target_type='{target}'" + (" AND NEW.subject_ref='T-9832'" if operation == "bulk-one" else "")
    with auth.insert_fault(service.engine, "access_logs", "RETURN NULL;", f"WHEN ({when})"):
        failed = send()
    assert failed.status_code == 500 and "이번 제출은 저장되지 않았습니다" in failed.text
    assert "SUCCESS_AUDIT_MISSING" not in failed.text and saved(service, target) == before
    if operation != "pdf":
        assert 'href="/fobt?stage=ALL"' in failed.text and "모두 재조회" in failed.text
    assert send().status_code == 303
    assert [len(part) for part in saved(service, target)] == ([1, 0, 1] if operation == "pdf" else [0, 2, 2])


OLD_BULK = "앞서 지시를 보냈다면 저장됐을 수 있으니 다시 보내지 말고"
OLD_PDF = "앞서 확정을 눌렀다면 저장됐을 수 있으니 다시 제출하거나 올리지 말고"


def pending(service, ledger, *charts):
    if ledger == "fobt":
        return reported(service, "STOOL", *charts)
    keys = [service.register("BIOPSY", chart, "합성일괄", excel.DAY, procedure_type="stomach", specimen_count="1")
            for chart in charts]
    service.handoff("합성접수", "합성인계", "합성수령", len(keys))
    for number, key in enumerate(keys):
        service.receive(key, f"T971{charts[number][2:]}", "H#1", "합성 위치")
    return keys


def denials(service):
    with service.engine.connect() as db:
        return db.exec_driver_sql("SELECT count(*) FROM access_logs WHERE action='DENIED'").scalar_one()


def refused(response, guide, address, *hidden):
    """403과 안내를 확인하고 실제 버튼 주소를 돌려준다. 대상·입력값·저장 여부를 말하지 않는다."""
    assert response.status_code == 403 and response.headers["cache-control"] == "no-store"
    assert guide in response.text and "재제출 중지 · 장부 재조회" in response.text
    assert not any(word in response.text for word in ("다시 입력", "다시 올려", "<form", "이미 저장", *map(str, hidden)))
    [link] = re.findall(r'<a class="button primary" href="([^"]+)"', response.text)
    assert link == address
    return link


@pytest.mark.parametrize("ledger,address", [("fobt", "/fobt?stage=ALL"), ("tissue", "/dashboard?stage=ALL")])
def test_bulk_permission_denial_returns_to_the_same_ledger(logged, ledger, address):
    client, service = logged
    keys = pending(service, ledger, "T-9841", "T-9842")
    auth.make_staff(client.app.state.auth, "bulknurse", ["NURSE"])
    assert auth.login(client, "bulknurse").status_code == 303
    path = address.split("?")[0]
    page = client.get(f"{path}?stage=DOCTOR_PENDING").text
    assert f'name="ledger" value="{ledger}"' in page  # 권한이 없어도 이 폼이 보인다.
    form = dict(entry_ids=[str(k) for k in keys], reason="합성 지시", ledger=ledger, csrf_token=auth.csrf(client))
    before, denied = saved(service, "ledger_decision_bulk"), denials(service)
    link = refused(client.post(BULK, data=form), OLD_BULK, address, *keys, "T-9841", "합성일괄", "합성 지시")
    assert saved(service, "ledger_decision_bulk") == before == [[], [], []] and denials(service) == denied + 1
    arrived = client.get(link)
    assert arrived.status_code == 200 and "T-9841" in arrived.text and "T-9842" in arrived.text
    # 폼 확인값이 먼저 거부되면 종전처럼 권한 검사와 그 접속기록까지 가지 않는다.
    refused(client.post(BULK, data={**form, "csrf_token": "old"}), OLD_BULK, address)
    assert denials(service) == denied + 1


@pytest.mark.parametrize("ledger,address", [("fobt", "/fobt?stage=ALL"), ("tissue", "/dashboard?stage=ALL")])
def test_bulk_old_tab_after_relogin_is_sent_to_the_ledger(logged, loopback_listener, ledger, address):
    client, service = logged
    auth.make_staff(client.app.state.auth, "bulkdoctor", ["DOCTOR"])
    keys = pending(service, ledger, "T-9851", "T-9852", "T-9853")
    with loopback_server(client.app, {}, loopback_listener) as url:
        with loopback_client(url, "bulkdoctor", auth.PASSWORD) as doctor:
            form = dict(entry_ids=[str(k) for k in keys[:2]], reason="합성 지시", ledger=ledger,
                        csrf_token=auth.csrf(doctor))
            abandon(service, doctor, BULK, form)
            before = wait_saved(service, "ledger_decision_bulk", 2)
            assert len(before[1]) == 2
            assert doctor.post("/logout", data=dict(csrf_token=form["csrf_token"])).status_code == 303
        with loopback_client(url, "bulkdoctor", auth.PASSWORD) as doctor:
            link = refused(doctor.post(BULK, data=form), OLD_BULK, address, *keys, "T-9851", "합성일괄", "합성 지시")
            assert saved(service, "ledger_decision_bulk") == before
            arrived = doctor.get(link)
            assert arrived.status_code == 200 and all(f"T-985{i}" in arrived.text for i in (1, 2, 3))
            # 새 화면의 정상 최초 요청은 남은 건만 한 번 저장한다.
            fresh = doctor.post(BULK, data={**form, "entry_ids": [str(keys[2])], "csrf_token": auth.csrf(doctor)})
            assert fresh.status_code == 303 and "notice=bulk" in fresh.headers["location"]
            assert [len(part) for part in saved(service, "ledger_decision_bulk")] == [0, 3, 3]


@pytest.mark.parametrize("confirmed", [False, True])
def test_pdf_old_tab_after_relogin_is_sent_to_the_blood_ledger(logged, loopback_listener, confirmed):
    client, service = logged
    case_id = lab_case(client, service)
    with loopback_server(client.app, {}, loopback_listener) as url:
        with loopback_client(url, "firstshift", auth.PASSWORD) as a:
            path = preview(a, case_id).replace("/preview/", "/commit/")
            form = dict(csrf_token=auth.csrf(a), acknowledged="1")
            if confirmed:
                abandon(service, a, path, form)
                wait_saved(service, "lab_pdf_commit", 1)
            before = saved(service)
            assert [len(part) for part in before] == [int(confirmed), 0, int(confirmed)]
            assert a.post("/logout", data=dict(csrf_token=form["csrf_token"])).status_code == 303
        with loopback_client(url, "firstshift", auth.PASSWORD) as a:
            # 저장 전이든 후든, 없는 토큰이든 화면이 같아 저장 여부를 알 수 없다.
            old = a.post(path, data=form)
            link = refused(old, OLD_PDF, "/lab", case_id, "T-PDF0001", "테스트PDF", path.rsplit("/", 1)[1])
            assert a.post("/lab/pdf/commit/unknown", data=form).text == old.text
            assert saved(service) == before
            arrived = a.get(link)
            assert arrived.status_code == 200 and str(case_id) in arrived.text and "혈액검체 장부" in arrived.text
            if not confirmed:
                assert commit(a, preview(a, case_id)).status_code == 303
                assert [len(part) for part in saved(service)] == [1, 0, 1]
    # 권한 거부도 같은 안내와 혈액 장부로 보내고, 거부 접속기록만 남긴다.
    auth.make_staff(client.app.state.auth, "pdfnurse", ["NURSE"])
    assert auth.login(client, "pdfnurse").status_code == 303
    before, denied = saved(service), denials(service)
    refused(client.post(path, data={**form, "csrf_token": auth.csrf(client)}), OLD_PDF, "/lab", case_id, "T-PDF0001")
    assert saved(service) == before and denials(service) == denied + 1


def test_refusals_before_login_and_other_routes_are_unchanged(logged):
    client, service = logged
    form = dict(entry_ids=[str(uuid4())], ledger="fobt", csrf_token="old")
    for path in (BULK, "/lab/pdf/commit/unknown"):
        # 출처·로그인 확인 전에는 입력한 장부도 앞선 제출도 언급하지 않는다.
        foreign = client.post(path, data=form, headers={"origin": "https://other.invalid"})
        assert foreign.status_code == 403 and "다른 사이트에서 보낸 요청" in foreign.text
        assert "앞서" not in foreign.text and "/fobt" not in foreign.text
    # 앞선 저장이 없는 다른 경로의 폼 확인 문구는 그대로다.
    for path in ("/ledger/register", f"/lab/pdf/preview/{uuid4()}"):
        kwargs = dict(files={"file": ("synthetic.pdf", b"x")}) if "pdf" in path else {}
        other = client.post(path, data=dict(csrf_token="old"), **kwargs)
        assert other.status_code == 403 and "화면을 새로 열고 다시 입력해 주세요." in other.text
    client.cookies.clear()
    for path in (BULK, "/lab/pdf/commit/unknown"):
        ended = client.post(path, data=form)
        assert ended.status_code == 401 and "앞서" not in ended.text and "/fobt" not in ended.text
