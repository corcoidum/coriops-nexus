"""병리 양식의 기간별 최초·사본 경합. 다른 장부 이력이나 대기 시간으로 승자를 추정하지 않는다."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import timedelta
from threading import Event
from unittest.mock import patch

import pytest

from app.modules.endoscopy_pathology import manual_dashboard as dashboard
from paper_evidence import PaperLedger, Source
from race_support import change, pause_call
from test_close_reprint import paper_form
from test_corrections import form
from test_excel_safety import DAY, wait_for_lock
from test_intake_handoff import HANDOFF, REGISTER, handoff, intake, send


PATH = "/ledger/paper/export"
D1, D2, D3 = [DAY.replace(day=i) for i in (1, 2, 3)]


@contextmanager
def prepared(staff):
    # 준비 트랜잭션이 실제 커밋되고 연결이 반환된 직후, 게시 트랜잭션 직전에만 멈춘다.
    waiting, release = Event(), Event()
    original = dashboard.after_commit

    def hook(engine, callback):
        def pause():
            waiting.set()
            assert release.wait(20)
            callback()
        original(engine, pause if engine is staff.engine else callback)

    with patch.object(dashboard, "after_commit", hook):
        try:
            yield waiting
        finally:
            release.set()


def seed(pair, days):
    rows = []
    for day in days:
        chart = f"T-935{day.day}"
        key = pair.a.service.register("BIOPSY", chart, "합성기간", day, procedure_type="stomach", specimen_count="2")
        rows.append(Source(key, day, chart))
    return PaperLedger(pair.reader, pair.folder, rows)


@pytest.mark.parametrize("stage", ["writing", "committed"])
@pytest.mark.parametrize("scenario", ["partial", "partial_copy", "independent"])
def test_concurrent_periods(pair, stage, scenario):
    a, b = pair.a, pair.b
    plan = seed(pair, [D1, D2, D3])
    independent = scenario == "independent"
    prior, reason, history = None, "", []
    if scenario == "partial_copy":
        # 3일의 기존 출력은 1~2일 최초 요청과 독립이다. 2~3일 사본은 두 범위 모두와 겹친다.
        existing = paper_form(b.client, "pathology", D3, D3)
        issued = plan.plan(existing, "secondshift")
        issued.response(send(b.client, PATH, existing), 303, "PUBLISHED")
        plan.check()
        prior, reason, history = issued.key, "CHECK", [issued.key]
        pair.clock.moment += timedelta(seconds=2)
    one = paper_form(a.client, "pathology", D1, D1 if independent else D2)
    two = paper_form(b.client, "pathology", D3 if independent else D2, D3)
    if reason:
        two["reason"] = reason
    first = plan.plan(one, "firstshift")
    second = plan.plan(two, "secondshift", history, prior=prior, reason=reason)
    gate = pause_call(a.service._store, "write", after=True) if stage == "writing" else prepared(a)
    with ThreadPoolExecutor(2) as pool:
        with gate as waiting:
            leader = pool.submit(send, a.client, PATH, one)
            assert waiting.wait(10)
            if stage == "committed":
                first.state = "PREPARED"
            plan.check()
            follower = pool.submit(send, b.client, PATH, two)
            if stage == "writing":
                with pair.reader.connect() as db:
                    wait_for_lock(db, 7340014, follower)
            else:
                reply = follower.result(timeout=10)
                if independent:
                    second.response(reply, 303, "PUBLISHED")
                else:
                    second.response(reply, 409, "ISSUED")
                    # 준비만 보이는 시점에 새로 받은 폼도 최초·사본 어느 쪽으로도 사용할 수 없다.
                    late = paper_form(b.client, "pathology", D2, D3)
                    blocked = plan.plan(late, "secondshift", [*history, first.key])
                    for data in (late, dict(late, reviewed_id=first.key, reason="HANDOVER")):
                        blocked.response(send(b.client, PATH, data), 409, "ISSUED")
                plan.check()
        first.response(leader.result(timeout=10), 303, "PUBLISHED")
        second.response(follower.result(timeout=10), 303 if independent else 409,
                        "PUBLISHED" if independent else "ISSUED")
    before = plan.check()
    pair.clock.moment += timedelta(seconds=5)
    assert send(a.client, PATH, one).status_code == send(b.client, PATH, two).status_code == 409
    assert plan.check() == before


@pytest.mark.parametrize("stage", ["issued", "prepared", "published"])
@pytest.mark.parametrize("commit", [False, True])
@pytest.mark.parametrize("operation", ["new", "correction", "result", "handoff"])
def test_same_range_change_and_publication(pair, operation, commit, stage):
    a, b = pair.a, pair.b
    chart = "T-9500"
    key = a.service.register("BIOPSY", chart, "합성대조", DAY, procedure_type="stomach", specimen_count="2")
    initial = 0
    if operation == "result":
        assert send(a.client, HANDOFF, handoff(a.client)).status_code == 303
        initial = 1
        path = f"/ledger/cases/{key}/receive"
        data = dict(report_ref="X9500", result_notation="H#1", site_summary="합성위치")
        target = "ledger_result"
    elif operation == "handoff":
        path, data, target = HANDOFF, handoff(b.client), "ledger_handoff"
    elif operation == "new":
        path, data, target = REGISTER, intake(b.client, "BIOPSY", "T-9501"), "ledger_entry"
    else:
        path = f"/corrections/exam/{key}"
        data, target = form(b.client, path), "correction_correct"

    plan = PaperLedger(pair.reader, pair.folder, [Source(key, DAY, chart, initial)])
    before = a.client.get("/ledger/closing")
    assert before.context["rows"] == [dict(key=str(key), version=initial, kind="BIOPSY", day=str(DAY), flags=[])]
    fields = paper_form(a.client, "pathology")
    request = plan.plan(fields, "firstshift")
    if stage == "issued":
        change(b, path, data, target, commit)
        result = send(a.client, PATH, fields)
    elif stage == "prepared":
        with ThreadPoolExecutor(1) as pool:
            with prepared(a) as waiting:
                job = pool.submit(send, a.client, PATH, fields)
                assert waiting.wait(10)
                request.state = "PREPARED"
                plan.check()
                change(b, path, data, target, commit)
            result = job.result(timeout=10)
    else:
        result = send(a.client, PATH, fields)
        request.response(result, 303, "PUBLISHED")
        plan.check()
        change(b, path, data, target, commit)
    if commit and stage != "published":
        request.response(result, 409, "FAILED" if stage == "prepared" else "ISSUED")
    else:
        request.response(result, 303, "PUBLISHED")
    evidence = plan.check()
    pair.clock.moment += timedelta(seconds=5)
    assert send(a.client, PATH, fields).status_code == 409
    after = a.client.get(f"/ledger/closing?prior={before.context['key']}")
    assert after.context["before"].targets["rows"] == before.context["rows"]
    version = initial + int(commit and operation != "new")
    flags = ["CORRECTION"] if commit and operation == "correction" else []
    expected = {str(key): (version, flags)}
    with pair.reader.connect() as db:
        exams = db.exec_driver_sql("SELECT id::text,patient_id,version,exam_date FROM exams").all()
        if commit and operation == "new":
            added = db.exec_driver_sql("SELECT result_id::text FROM form_events WHERE request_id=%s AND phase='DONE'",
                                       (data["request_id"],)).scalar_one()
            assert added != str(key)
            patient = db.exec_driver_sql("SELECT id FROM patients WHERE chart_no='T-9501'").scalar_one()
            assert (added, patient, 0, DAY) in exams
            expected[added] = (0, [])
        assert {r.id: r.version for r in exams} == {k: v for k, (v, _) in expected.items()}
        for table, relevant in (("exam_results", operation == "result" and commit),
                                ("correction_events", operation == "correction" and commit),
                                ("specimens WHERE handoff_id IS NOT NULL",
                                 operation == "result" or (operation == "handoff" and commit))):
            assert db.exec_driver_sql(f"SELECT exam_id FROM {table}").scalars().all() == ([key] if relevant else [])
        assert db.exec_driver_sql("""
            SELECT count(*) FROM access_logs WHERE actor_id=%s AND target_type=%s
              AND action IN ('CREATE','UPDATE')
        """, (b.actor, target)).scalar_one() == int(commit)
    assert {r["key"]: (r["version"], r["flags"]) for r in after.context["rows"]} == expected
    assert plan.check() == evidence
