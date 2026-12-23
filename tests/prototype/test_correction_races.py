"""정정 요청과 같은 원접수를 다루는 업무가 COMMIT 대기 뒤 살아나지 않는지 확인한다."""

from concurrent.futures import ThreadPoolExecutor, wait
from contextlib import ExitStack
from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient

import test_auth_access_log as auth
import test_corrections as stop
import test_intake_handoff as intake
from uvicorn_helpers import loopback_client, loopback_server


engine, clean, clock, parts, logged = auth.engine, auth.clean, auth.clock, auth.parts, intake.logged


def prepare(a, b, service, kind):
    if kind in ("lab_order", "lab_result"):
        key = uuid4()
        auth.source_order(service.engine, key)
        ref = "TEST-LAB-0101"
        assert auth.lab_intake(a, auth.csrf(a), intake_id=str(key),
                               report_ref=ref if kind == "lab_result" else "").status_code == 303
        path = f"/corrections/lab/{key}"
        work = f"/lab/cases/{key}/"
        body = dict(report_ref=ref, version=1)
        if kind == "lab_order":
            work += "bind-order"
        else:
            work += "result"
            body.update(received_date="2026-11-05", exam_kinds="일반검진6종", report_date="2026-11-05",
                        item_name="AST", item_value="52", item_flag="H")
    else:
        biopsy = kind == "ledger_handoff"
        data = intake.intake(a, "BIOPSY" if biopsy else "STOOL" if kind == "stool_result" else "CLO")
        assert intake.send(a, intake.REGISTER, data).status_code == 303
        key = intake.state(service)[0][0][0]["id"]
        path = f"/corrections/exam/{key}"
        work = intake.HANDOFF if biopsy else f"/ledger/cases/{key}/receive"
        body = intake.handoff(b) if biopsy else dict(result_notation="+")
    return (a, path, dict(stop.form(a, path), csrf_token=auth.csrf(a))), (b, work, dict(body, csrf_token=auth.csrf(b)))


@pytest.mark.parametrize("kind", ["ledger_handoff", "ledger_result", "stool_result", "lab_order", "lab_result"])
@pytest.mark.parametrize("rollback", [False, True])
@pytest.mark.parametrize("mode", ["two_apps", "uvicorn", "reverse"])
def test_stop_race(logged, clock, loopback_listener, kind, rollback, mode):
    a, service = logged
    with ExitStack() as stack:
        if mode == "uvicorn":
            url = stack.enter_context(loopback_server(a.app, {}, loopback_listener))
            a = stack.enter_context(loopback_client(url, "firstshift", auth.PASSWORD))
            b = stack.enter_context(loopback_client(url, "secondshift", auth.PASSWORD))
        elif mode == "reverse":
            # COMMIT 오류가 FastAPI 밖으로 전파되는 원장부도 실제 HTTP 500으로 관찰한다.
            b = stack.enter_context(TestClient(a.app, base_url="https://testserver", client=auth.OFFICE_PC,
                                              raise_server_exceptions=False))
            assert auth.login(b, "secondshift").status_code == 303
            a = stack.enter_context(intake.another(clock, "firstshift"))
        else:
            b = stack.enter_context(intake.another(clock, "secondshift"))
        request, work = prepare(a, b, service, kind)
        leader, follower = (work, request) if mode == "reverse" else (request, work)
        target = ("ledger_result" if kind == "stool_result" else kind) if mode == "reverse" else "correction_correct"
        before = intake.state(service)
        with auth.delayed_review_rollback(service.engine, target, rollback), ThreadPoolExecutor(2) as pool:
            with service.engine.begin() as gate:
                first = auth.wait_for_review_commit(gate, pool, *leader, operation="")
                second = pool.submit(follower[0].post, follower[1], data=follower[2], follow_redirects=False)
                wait([second], timeout=3)
                early = second.done()
                assert not first.done() and intake.state(service) == before
            status = first.result(timeout=10).status_code, second.result(timeout=10).status_code
        after = intake.state(service)
        writes = [r.target_type for r in after[-2] if r not in before[-2]]
        print("STOP_RACE", mode, kind, rollback, early, status, writes, len(after[-1]) - len(before[-1]))
        assert early and status == (500 if rollback else 303, 409)
        assert writes == ([] if rollback else [target])
        assert len(stop.events(service)) == int(not rollback and mode != "reverse")
        assert len(after[-1]) - len(before[-1]) == int(not rollback and target in ("correction_correct", "ledger_handoff"))
        if rollback:
            assert before == after
            # 잠금이 끝난 다음 새로 도착한 요청은 경합한 요청과 구분한다.
            assert intake.send(follower[0], follower[1], follower[2]).status_code == 303
        elif mode != "reverse":
            assert before[1:3] == after[1:3]
            index = 3 if kind.startswith("lab") else 0
            original, changed = before[index][0][0], after[index][0][0]
            assert changed == {**original, "version": original["version"] + 1}
            with service.engine.connect() as db:
                assert not db.exec_driver_sql("SELECT count(*) FROM exam_results").scalar_one()
            assert intake.send(b, work[1], work[2]).status_code == 409


def test_completed_handoff_replay_and_unrelated_case_during_stop(logged, clock):
    a, service = logged
    with intake.another(clock, "secondshift") as b:
        assert intake.send(a, intake.REGISTER, intake.intake(a, "BIOPSY")).status_code == 303
        key = intake.state(service)[0][0][0]["id"]
        done = dict(intake.handoff(b), csrf_token=auth.csrf(b))
        receipt = intake.send(b, intake.HANDOFF, done).headers["location"]
        assert intake.send(a, intake.REGISTER, intake.intake(a, "CLO")).status_code == 303
        other = next(r[0]["id"] for r in intake.state(service)[0] if r[0]["id"] != key)
        path = f"/corrections/exam/{key}"
        data = dict(stop.form(a, path), csrf_token=auth.csrf(a))
        with auth.delayed_review_rollback(service.engine, "correction_correct", False), ThreadPoolExecutor(3) as pool:
            with service.engine.begin() as gate:
                first = auth.wait_for_review_commit(gate, pool, a, path, data, "")
                replay = pool.submit(b.post, intake.HANDOFF, data=done, follow_redirects=False)
                assert replay.result(timeout=3).headers["location"] == receipt and not first.done()
                # 같은 차트의 다른 회차는 공통 감사 순번을 기다릴 수 있으나 거부하면 안 된다.
                result = pool.submit(b.post, f"/ledger/cases/{other}/receive", follow_redirects=False,
                                     data=dict(result_notation="+", csrf_token=done["csrf_token"]))
                wait([result], timeout=0.3)
                assert not first.done() and not result.done()
            assert first.result(timeout=10).status_code == result.result(timeout=10).status_code == 303
        assert len(intake.state(service)[2]) == len(stop.events(service)) == 1
        assert service.stage_of(UUID(other)) == "CLOSED"
