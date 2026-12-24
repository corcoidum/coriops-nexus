"""합성 파일에서 실제 무번호와 이름 오류가 겹친 원행을 임의 배정하지 않는다."""

from datetime import timedelta

import pytest

from ledger_helpers import incomplete_exam, period_book
from test_corrections import form
from test_excel_boundaries import INSPECT, row
from test_excel_safety import COMMIT, DAY, PREVIEW, state, upload
from test_intake_handoff import send


def seed(service, rows):
    return service.commit_import(service.preview_import(period_book("tissue", rows), "tissue"))


@pytest.mark.parametrize("missing", [False, True])
@pytest.mark.parametrize("name", [None, "합성" * 16])
def test_excluded_blank_number_with_unusable_name(pair, missing, name):
    a, service = pair.a.client, pair.a.service
    chart = "T-9181"
    normal = [row("X072", chart), row("X073", chart)]
    assert seed(service, normal if missing else normal + [row("X071", chart)]) == (2 if missing else 3)
    if missing:
        key = incomplete_exam(service, DAY, cancelled=True)
    else:
        with pair.reader.connect() as db:
            key = db.exec_driver_sql("SELECT id FROM exams WHERE report_ref='X071'").scalar_one()
        url = f"/corrections/exam/{key}"
        assert send(a, url, form(a, url, action="CANCEL")).status_code == 303
    before = state(service)
    with pair.reader.connect() as db:
        assert db.exec_driver_sql("SELECT exam_id, action FROM correction_events").one() == (key, "CANCEL")
        ids = dict(db.exec_driver_sql("SELECT report_ref,id FROM exams").all())
        assert len(set(ids.values())) == 3
    for procedure, day in (("stomach", DAY), ("colon", DAY), ("stomach", DAY - timedelta(days=1))):
        hit = procedure == "stomach" and day == DAY
        bad = row("", chart, kind=procedure)
        bad[0], bad[1], bad[3] = day, None, name
        for order in ([bad, *normal], [*normal[::-1], bad]):
            for path in (INSPECT, PREVIEW, "/ledger/reconcile"):
                # 기간 전체에 검체 누락이 있으면 파일과 무관하게 409가 맞다.
                period = dict(start=str(day), end=str(DAY)) if path == "/ledger/reconcile" else {}
                page = upload(a, period_book("tissue", order), "tissue", path, **period)
                assert 'name="token"' not in page.text and COMMIT not in page.text
                if missing and (hit or period):
                    assert page.status_code == 409 and "검체 근거" in page.text
                else:
                    assert page.status_code == 200
                    preview = page.context["preview"]
                    assert preview["blocked"] and preview["sheets"][0]["counts"]["same"] == 2
                    assert preview["pending_ids"] == ({key} if hit else set())
                    if hit:
                        assert key not in {x["entry"].id for x in preview["missing"]}
                    assert not preview["differences"] and preview["new_total"] == 0
    assert not service._previews and state(service) == before
    with pair.reader.connect() as db:
        assert dict(db.exec_driver_sql("SELECT report_ref,id FROM exams").all()) == ids
        assert not db.exec_driver_sql("SELECT 1 FROM access_logs WHERE outcome LIKE 'IMPORTED:%%'").first()


@pytest.mark.parametrize("pending", [False, True])
def test_incomplete_detail_does_not_imply_handoff_or_available_takeover(pair, pending):
    key = incomplete_exam(pair.a.service, DAY, cancelled=pending)
    for user in (pair.a, pair.b):
        page = user.client.get(f"/corrections/exam/{key}")
        assert page.status_code == 200
        assert all(label in page.text for label in ("검체 근거 누락", "인계 여부 미확인", "읽기 전용", "원접수와 실물"))
        assert all(label not in page.text for label in ("인계 전", "교대 인수 대기", "요청을 저장하면", 'name="request_id"'))
        assert ("취소 요청 미결" in page.text and "처리 이력" in page.text) == pending
    good = pair.a.service.register("BIOPSY", "T-9100", "합성정상", DAY, procedure_type="stomach", specimen_count="3")
    detail = pair.a.client.get(f"/corrections/exam/{good}").text
    assert "인계 전" in detail and 'name="request_id"' in detail
