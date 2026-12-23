"""기존 엑셀(Biopsy·CLO·Stool) 가져오기·대조. 미리보기는 저장하지 않고, 신규만 저장한다."""

from __future__ import annotations

from datetime import date, timedelta

import pytest
from fastapi.testclient import TestClient
from starlette.formparsers import MultiPartParser

from app.main import create_app
from app.modules.endoscopy_pathology.ledger_db import MemoryStore
from app.modules.endoscopy_pathology.manual_dashboard import DashboardError, ManualDashboardService
from ledger_helpers import (
    BIOPSY_HEADERS, SENTINEL, FixedClock, biopsy_row, period_book, short_row, standard_workbook, workbook_bytes,
)


@pytest.fixture
def clock():
    return FixedClock()


@pytest.fixture
def service(clock):
    # 빈 저장소에서 시작한다(DB 모드와 같은 조건).
    return ManualDashboardService(clock=clock, store=MemoryStore())


def by_chart(service, chart):
    return next(e for e in service._store.entries() if e.chart_no == chart)


def stage(service, chart):
    entry = by_chart(service, chart)
    return service.snapshot()["stages"][entry.id]


def test_preview_reads_three_sheets_and_saves_nothing(service):
    token = service.preview_import(standard_workbook())
    summary = service.preview(token)

    assert [s["sheet"] for s in summary["sheets"]] == ["시트 1", "시트 2", "시트 3"]
    assert {s["kind"]: s["counts"]["new"] for s in summary["sheets"]} == {"BIOPSY": 5, "CLO": 1, "STOOL": 1}
    assert summary["other_sheets"] == ["시트 4"]
    assert summary["sheets"][0]["ignored_headers"] == ["비고란"]
    assert service._store.entries() == []


def test_commit_stores_new_rows_with_structured_results(service):
    assert service.commit_import(service.preview_import(standard_workbook())) == 7

    colon = by_chart(service, "H-0001")
    assert colon.source == "IMPORT" and colon.import_batch_id is not None
    assert colon.result_notation == "TA#2(L), H#1"
    assert colon.procedure_type == "colon" and colon.specimen_count == 2
    gastric = by_chart(service, "H-0002")
    assert dict(gastric.sydney)["neutrophil"] == "POS2"
    clo = next(e for e in service._store.entries() if e.kind == "CLO")
    assert clo.result_code == "+" and clo.procedure_type == "stomach"


def test_free_text_result_is_not_stored_and_flagged(service):
    service.commit_import(service.preview_import(standard_workbook()))

    entry = by_chart(service, "H-0003")
    assert entry.findings == () and entry.result_code == ""
    assert "RESULT_UNPARSED" in entry.review_codes
    assert stage(service, "H-0003") == "DOCTOR_PENDING"
    assert all("tubular" not in repr(e) for e in service._store.entries())


def test_ignored_note_column_never_reaches_storage_or_screen(service):
    app = create_app(service)
    token = service.preview_import(standard_workbook())
    with TestClient(app) as client:
        preview_page = client.post("/ledger/preview", data={"csrf_token": app.state.csrf_token},
                                   files={"ledger_file": ("합성.xlsx", standard_workbook())}).text
        assert "파일 미리보기" in preview_page and 'name="token"' not in preview_page
        service.commit_import(token)
        dashboard = client.get("/dashboard").text

    assert SENTINEL not in preview_page and SENTINEL not in dashboard
    assert all(SENTINEL not in repr(e) for e in service._store.entries())


def test_past_rows_skip_handoff_but_today_waits_for_handoff(service):
    service.commit_import(service.preview_import(standard_workbook()))

    assert stage(service, "H-0004") == "RESULT_PENDING"   # 10/12, 결과 없음 → 위탁된 것으로 간주
    assert stage(service, "H-0005") == "HANDOFF_PENDING"  # 오늘, 위탁일 없음
    # Stool 시트도 그대로 가져오고, 분변잠혈 대장에 보인다(A22).
    assert service.snapshot()["flags"]["imported_pending"] == 3  # 조직 3
    # CLO는 CLO 대장에 보이고, 결과가 있으면 원장 지시 없이 종결이다(A27).
    assert service.snapshot(ledger="clo")["counts"]["CLOSED"] == 1
    assert service.snapshot(ledger="fobt")["flags"]["imported_pending"] == 1  # Stool 1


def test_same_file_again_is_all_same_and_cannot_commit(service):
    service.commit_import(service.preview_import(standard_workbook()))

    token = service.preview_import(standard_workbook())
    summary = service.preview(token)

    assert summary["new_total"] == 0
    assert sum(s["counts"]["same"] for s in summary["sheets"]) == 7
    with pytest.raises(DashboardError) as error:
        service.commit_import(token)
    assert error.value.status_code == 422
    with pytest.raises(DashboardError) as reused:
        service.commit_import(token)
    assert reused.value.status_code == 410  # 미리보기는 1회용


def test_reconcile_reports_differences_and_db_only_rows(service):
    service.commit_import(service.preview_import(standard_workbook()))
    changed = workbook_bytes(biopsy=[
        biopsy_row(date(2026, 10, 2), "T9800001", "H-0001", "가져온환자일", result="TA#3(L), H#1",
                   reported=date(2026, 10, 5), kind="colon", count=2),
        biopsy_row(date(2026, 10, 12), "", "H-0004", "가져온환자사", result="", entrusted=False),
    ])

    summary = service.reconcile(changed, "tissue", date(2026, 10, 2), date(2026, 10, 12))

    biopsy = summary["sheets"][0]["counts"]
    # 가져오기 때 추정한 과거 위탁일도 수기 원본의 빈칸과 다르다.
    assert (biopsy["different"], biopsy["same"], summary["missing_total"]) == (2, 0, 2)
    assert summary["differences"][1]["fields"] == ["위탁일"]
    assert summary["differences"][0]["fields"] == ["결과"]
    assert {item["entry"].chart_no for item in summary["missing"]} == {"H-0002", "H-0003"}
    assert by_chart(service, "H-0001").result_notation == "TA#2(L), H#1"  # 덮어쓰지 않음


@pytest.mark.parametrize("changes", [
    {"chart": "T-9102", "name": "테스트다른환자"},
    {"day": date(2026, 10, 3)},
    {"kind": "colon"},
])
def test_receipt_number_cannot_match_a_different_patient_or_exam(service, changes):
    original = {"day": date(2026, 10, 2), "ref": "T9100001", "chart": "T-9101", "name": "테스트대조",
                "reported": date(2026, 10, 5), "kind": "stomach"}
    service.commit_import(service.preview_import(workbook_bytes(biopsy=[biopsy_row(**original)])))
    token = service.preview_import(workbook_bytes(biopsy=[biopsy_row(**{**original, **changes})]))
    summary = service.preview(token)
    counts = summary["sheets"][0]["counts"]
    assert (counts["new"], counts["same"], counts["different"], counts["invalid"]) == (0, 0, 0, 1)
    assert any(issue.code == "IDENTITY_MISMATCH" for issue in summary["issues"])
    assert len(service._store.entries()) == 1
    with pytest.raises(DashboardError):
        service.commit_import(token)


def test_manual_entry_without_report_ref_matches_excel_row_by_chart_and_date(service):
    entry_id = service.register("BIOPSY", "H-0101", "수기환자", date(2026, 10, 30), procedure_type="colon",
                                specimen_count="1")
    assert entry_id
    workbook = workbook_bytes(biopsy=[biopsy_row(date(2026, 10, 30), "T9800101", "H-0101", "수기환자",
                                                 kind="colon", result="", entrusted=False)])

    summary = service.preview(service.preview_import(workbook))

    assert summary["new_total"] == 0
    assert summary["differences"][0]["fields"] == ["접수번호", "검사위치", "위탁일"]


def test_invalid_rows_are_excluded_with_row_numbers_only(service):
    workbook = workbook_bytes(biopsy=[
        biopsy_row(date(2026, 10, 2), "T9800001", "", "이름만", result="H#1"),
        biopsy_row("날짜아님", "T9800002", "H-0002", "가져온환자이"),
        biopsy_row(date(2026, 10, 3), "T9800003", "H-0003", "가져온환자삼"),
        biopsy_row(date(2026, 10, 3), "T9800003", "H-0003", "가져온환자삼"),
    ])

    summary = service.preview(service.preview_import(workbook))

    codes = [(i.row, i.code, i.column) for i in summary["issues"]]
    assert (2, "REQUIRED_MISSING", "차트번호") in codes
    assert (3, "INVALID_REQUIRED", "검사일") in codes
    assert (4, "DUPLICATE_REVIEW", "") in codes and (5, "DUPLICATE_REVIEW", "") in codes
    assert summary["new_total"] == 0 and summary["blocked"]
    assert "이름만" not in repr(summary["issues"])


def test_name_mismatch_with_existing_chart_is_not_imported(service):
    service.commit_import(service.preview_import(standard_workbook()))
    workbook = workbook_bytes(biopsy=[biopsy_row(date(2026, 10, 25), "T9800009", "H-0001", "다른이름")])

    summary = service.preview(service.preview_import(workbook))

    assert summary["new_total"] == 0
    assert summary["issues"][0].code == "NAME_MISMATCH"


def test_missing_required_header_skips_the_sheet(service):
    headers = ["검사일", "접수번호", "수진자명"]
    summary = service.preview(service.preview_import(workbook_bytes(biopsy_headers=headers)))

    assert summary["sheets"][0]["skipped"] is True
    assert summary["issues"][0].code == "MISSING_HEADER"


@pytest.mark.parametrize("data", [b"", b"not an excel file", b"PK\x03\x04broken"])
def test_unreadable_files_are_rejected(service, data):
    with pytest.raises(DashboardError) as error:
        service.preview_import(data)
    assert error.value.status_code == 422


def test_preview_expires_and_is_single_use(service, clock):
    token = service.preview_import(standard_workbook())
    clock.moment += timedelta(minutes=16)

    with pytest.raises(DashboardError) as error:
        service.commit_import(token)
    assert error.value.status_code == 410
    assert service._store.entries() == []


def test_bulk_not_required_closes_selected_imported_rows_together(service):
    service.commit_import(service.preview_import(standard_workbook()))
    ids = [by_chart(service, c).id for c in ("H-0001", "H-0003")]

    assert service.bulk_not_required(ids, "합성 원장 일괄 지시") == 2
    assert {stage(service, "H-0001"), stage(service, "H-0003")} == {"CLOSED"}

    pending = by_chart(service, "H-0004").id  # 결과 대기 → 원장 지시 대상 아님
    before = [e.version for e in service._store.entries()]
    with pytest.raises(DashboardError):
        service.bulk_not_required([by_chart(service, "H-0002").id, pending], "합성")
    assert [e.version for e in service._store.entries()] == before  # 하나라도 실패하면 전부 취소
    with pytest.raises(DashboardError):
        service.bulk_not_required([by_chart(service, "H-0002").id], " ")


# ---------- HTTP 경계

def test_demo_cannot_enable_import_without_personal_login(service):
    app = create_app(service, synthetic_imports=True)
    with TestClient(app) as client:
        assert "/ledger/import/preview" not in client.get("/ledger/excel").text
        response = client.post("/ledger/import/preview", data={"csrf_token": app.state.csrf_token},
                               files={"ledger_file": ("합성.xlsx", standard_workbook())}, follow_redirects=False)
        assert response.status_code == 403
    assert not service._store.entries() and not service._previews


def test_upload_requires_csrf_and_size_limit(service):
    app = create_app(service, synthetic_imports=True)
    with TestClient(app) as client:
        denied = client.post("/ledger/import/preview", data={"csrf_token": "INVALID"},
                             files={"ledger_file": ("합성.xlsx", standard_workbook())})
        too_big = client.post("/ledger/import/preview", data={"csrf_token": app.state.csrf_token},
                              files={"ledger_file": ("합성.xlsx", b"0" * (service.max_upload_bytes + 70 * 1024))})
    assert denied.status_code == 403
    assert too_big.status_code == 413
    assert service._store.entries() == []


def test_uploads_within_limit_stay_in_memory(service):
    create_app(service)
    assert MultiPartParser.spool_max_size >= service.max_upload_bytes


def test_bulk_route_needs_a_reason(service):
    service.commit_import(service.preview_import(standard_workbook()))
    app = create_app(service)
    entry_id = str(by_chart(service, "H-0001").id)
    with TestClient(app) as client:
        missing = client.post("/ledger/bulk-decide", data={"csrf_token": app.state.csrf_token,
                                                           "entry_ids": [entry_id], "reason": ""})
        done = client.post("/ledger/bulk-decide", data={"csrf_token": app.state.csrf_token,
                                                        "entry_ids": [entry_id], "reason": "합성 지시"},
                           follow_redirects=False)
    assert missing.status_code == 422
    assert done.status_code == 303
    assert stage(service, "H-0001") == "CLOSED"


def test_short_result_rows_for_clo_and_stool(service):
    workbook = workbook_bytes(
        clo=[short_row(date(2026, 10, 20), "", "H-0201", "합성씨엘오", result="양성", reported=date(2026, 10, 21))],
        stool=[short_row(date(2026, 10, 21), "", "H-0202", "합성대변", result="긴 문장으로 쓴 결과 설명은 저장하지 않음",
                         reported=date(2026, 10, 23))],
    )
    service.commit_import(service.preview_import(workbook))

    assert by_chart(service, "H-0201").result_code == "양성"
    stool = by_chart(service, "H-0202")
    assert stool.result_code == "" and "RESULT_UNPARSED" in stool.review_codes


DAY = date(2026, 10, 31)
CLO_ROW = [DAY, "T-8100", "합성재확인", "F", "+"]


def compare(client, app, book, **overrides):
    data = {"csrf_token": app.state.csrf_token, "ledger": "clo", "start": DAY.isoformat(),
            "end": DAY.isoformat(), **overrides}
    return client.post("/ledger/reconcile", data=data, files={"ledger_file": ("합성.xlsx", book)})


@pytest.mark.parametrize("changes, status", [
    ({"start": ""}, 422), ({"end": ""}, 422), ({"start": "2026-02-30"}, 422),
    ({"end": "2026-W44-6"}, 422), ({"start": "2026-11-01"}, 422),
    ({"ledger": ""}, 422), ({"ledger": "fobt"}, 422), ({"csrf_token": "wrong"}, 403),
])
def test_reconcile_requires_valid_explicit_period_and_permission(service, changes, status):
    app = create_app(service)
    with TestClient(app) as client:
        assert compare(client, app, period_book("clo", [CLO_ROW]), **changes).status_code == status
    assert not service._store.entries() and not service._previews


@pytest.mark.parametrize("ledger", ["tissue", "clo"])
def test_reconcile_distinguishes_empty_unusable_and_no_valid_rows(service, ledger):
    app = create_app(service)
    with TestClient(app) as client:
        form = client.get("/ledger/excel").text
        assert 'action="/ledger/reconcile"' in form and 'name="start"' in form and 'name="end"' in form
        assert compare(client, app, b"", ledger=ledger).status_code == 422
        empty = compare(client, app, period_book(ledger, []), ledger=ledger).text
        assert "양쪽 모두 빈 기간" in empty and "비교 항목 일치" not in empty
        for book in (period_book(ledger, [], headers=False), period_book(ledger, [["2026-02-30"]]),
                     period_book(ledger, [["2026111", "T-8101", "합성날짜"]]),
                     period_book(ledger, [[None, "T-8101", "합성누락"]]), period_book(ledger, [["=1+1"]])):
            page = compare(client, app, book, ledger=ledger).text
            assert "대조 미완료" in page and "양쪽 모두 빈 기간" not in page and "비교 항목 일치" not in page
        service.register("CLO" if ledger == "clo" else "BIOPSY", "T-8102", "합성원본", DAY,
                         procedure_type="stomach", specimen_count="1")
        for book in (period_book(ledger, [], headers=False), period_book(ledger, [["날짜오류"]])):
            page = compare(client, app, book, ledger=ledger).text
            assert "대조 미완료" in page and "DB에만 1건" in page


def test_reconcile_across_sheets_excludes_outside_before_matching_and_marks_errors(service):
    row = CLO_ROW
    earlier = [DAY - timedelta(days=1), row[1], "합성다른이름", "F", "+"]
    later = [DAY + timedelta(days=1), *row[1:]]
    book = period_book("clo", [earlier, row, row, ["오류"], [None, "T-8200"]], [later, row])
    result = service.reconcile(book, "clo", DAY, DAY)
    assert result["incomplete"] and result["excel_total"] == result["new_total"] == 0
    assert result["new_locations"] == []
    assert [(i.sheet, i.row) for i in result["issues"] if i.code == "DUPLICATE_REVIEW"] == [
        ("시트 1", 3), ("시트 1", 4), ("시트 2", 3)]
    counts = [sheet["counts"] for sheet in result["sheets"]]
    assert [(c["duplicates"], c["invalid"], c["errors"], c["outside"]) for c in counts] == [(2, 2, 1, 1), (1, 0, 0, 1)]
    assert not service._previews and not service._store.entries()


def test_reconcile_correction_cancellation_reentry_and_review_are_read_only(service):
    # 장애 후 원검사일로 보충했다. 실제 결과 입력일은 검사일과 달라도 CLO 5열에는 없다.
    entry_id = service.register("CLO", "T-8100", "합성재확인", DAY, sex="F")
    service.receive(entry_id, "", "+", "")
    before = service._store.entries()
    assert before[0].exam_date == DAY and before[0].reported_on == date(2026, 11, 5)
    assert service.snapshot(ledger="clo")["stages"][entry_id] == "CLOSED"
    correct = period_book("clo", [CLO_ROW])
    changed = period_book("clo", [[*CLO_ROW[:3], "M", "-"], [DAY, "T-8199", "합성추가", "M", ""]])
    app = create_app(service)
    with TestClient(app) as client:
        assert "비교 항목 일치" in compare(client, app, correct).text
        for _ in range(2):
            page = compare(client, app, changed).text
            assert "성별, CLO결과" in page and "엑셀에만 1건" in page and "합성추가" not in page
            assert "합성재확인" not in page and "/ledger/import/commit" not in page
        # 취소로 원본에서 사라진 것인지 누락인지 사람이 확인한다. 자동 삭제하지 않는다.
        assert "DB에만 1건" in compare(client, app, period_book("clo", [])).text
        assert "대조 미완료" in compare(client, app, period_book("clo", [[*CLO_ROW[:4], "!" * 30]])).text
        assert client.post("/ledger/import/commit", data={"csrf_token": app.state.csrf_token}).status_code == 403
    assert service._store.entries() == before and not service._previews


def test_duplicate_db_candidates_are_not_arbitrarily_paired(service):
    for _ in range(2):
        service.register("CLO", "T-8100", "합성재확인", DAY, sex="F")
    result = service.reconcile(period_book("clo", [CLO_ROW]), "clo", DAY, DAY)
    assert result["incomplete"] and result["same_total"] == result["new_total"] == 0
    assert result["db_duplicates"] == 1
    assert result["issues"][0].code == "AMBIGUOUS"
    assert result["missing_total"] == 0 and result["pending_total"] == 2


def test_duplicate_hold_preserves_unrelated_numberless_exam_and_checks_identity(service):
    numbered = biopsy_row(DAY, "T870002", "T-8702", "합성확인", kind="colon", reported=DAY)
    other = biopsy_row(DAY, "", "T-8702", "합성확인", kind="stomach", reported=DAY)
    service.commit_import(service.preview_import(period_book("tissue", [numbered, other]), "tissue"))
    single = service.reconcile(period_book("tissue", [other]), "tissue", DAY, DAY)
    assert not single["incomplete"] and single["same_total"] == single["missing_total"] == 1
    assert single["missing"][0]["entry"].report_ref == "T870002"
    mixed = service.reconcile(period_book("tissue", [other, numbered, numbered]), "tissue", DAY, DAY)
    assert mixed["incomplete"] and mixed["pending_total"] == mixed["same_total"] == 1
    assert mixed["missing_total"] == mixed["difference_total"] == mixed["new_total"] == 0

    # 같은 번호의 식별 충돌은 한 번만 보류한다. 무번호 행에 재배정하지 않는다.
    conflict = biopsy_row(DAY, "T870002", "T-8703", "합성다른검사", kind="colon", reported=DAY)
    blank = numbered.copy()
    blank[1] = ""
    result = service.reconcile(period_book("tissue", [conflict, conflict, blank, other]), "tissue", DAY, DAY)
    assert result["incomplete"] and result["pending_total"] == 1
    assert sum(i.code == "IDENTITY_MISMATCH" for i in result["issues"]) == 2
    assert result["same_total"] == 1 and result["difference_total"] == result["missing_total"] == 0
    assert not result["differences"] and not result["missing"]


def test_duplicate_ref_cannot_reserve_one_of_multiple_numberless_candidates(service):
    for _ in range(2):
        service.register("BIOPSY", "T-8704", "합성복수", DAY, procedure_type="colon", specimen_count="2")
    row = biopsy_row(DAY, "T870004", "T-8704", "합성복수", kind="colon", reported=DAY)
    result = service.reconcile(period_book("tissue", [row, row]), "tissue", DAY, DAY)
    assert result["incomplete"] and result["missing_total"] == result["excel_total"] == 0
    assert result["pending_total"] == 2 and sum(i.code == "AMBIGUOUS" for i in result["issues"]) == 2


def test_tissue_recovery_does_not_backdate_handoff_or_correct_results(service):
    entry_id = service.register("BIOPSY", "T-8300", "합성장애", DAY, procedure_type="stomach", specimen_count="2")
    with pytest.raises(DashboardError):
        service.handoff("테스트접수", "테스트인계", "테스트수령", 1)
    service.handoff("테스트접수", "테스트인계", "테스트수령", 2)
    service.receive(entry_id, "T830001", "H#1", "합성 위치")
    before = service._store.entries()
    entry = before[0]
    assert entry.exam_date == DAY and entry.entrusted_on == entry.reported_on == date(2026, 11, 5)
    row = biopsy_row(DAY, "T830001", "T-8300", "합성장애", result="H#2", reported=DAY, count=1)
    changed = service.reconcile(period_book("tissue", [row]), "tissue", DAY, DAY)
    assert changed["new_total"] == 0 and changed["difference_total"] == 1
    assert {"위탁일", "인계인", "결과보고일", "결과", "검체수량"} <= set(changed["differences"][0]["fields"])
    with pytest.raises(DashboardError):
        service.receive(entry_id, "T830001", "H#2", "합성 위치")
    assert service._store.entries() == before


def test_reconcile_rejects_wrong_ledger_and_keeps_import_separate(service):
    token = service.preview_import(period_book("clo", [CLO_ROW]), "clo")
    tissue = period_book("tissue", [biopsy_row(DAY, "T810001", "T-8100", "합성재확인")])
    result = service.reconcile(tissue, "clo", DAY, DAY)
    assert result["incomplete"] and result["sheets"][0]["skipped"]
    assert result["issues"][0].code == "OTHER_LEDGER" and result["new_total"] == 0
    assert not service._store.entries() and service.preview(token)["new_total"] == 1
    assert service.commit_import(token) == 1 and service._store.entries()[0].kind == "CLO"


@pytest.mark.parametrize("ledger", ["tissue", "clo"])
def test_other_ledgers_result_column_cannot_confirm_a_match(service, ledger):
    if ledger == "clo":
        headers = ["검사일", "차트번호", "수진자명", "성별", "조직검사결과"]
        row = CLO_ROW
    else:
        headers = ["CLO결과" if name == "조직검사결과" else name for name in BIOPSY_HEADERS]
        row = biopsy_row(DAY, "T810002", "T-8102", "합성검토", reported=DAY)
    service.commit_import(service.preview_import(period_book(ledger, [row]), ledger))
    before = service._store.entries()
    book = period_book(ledger, [headers, row], headers=False)
    app = create_app(service)
    with TestClient(app) as client:
        page = compare(client, app, book, ledger=ledger).text
        assert "선택한 장부의 결과 열이 아님" in page and "대조 미완료" in page
        assert "동일 0건" in page and "비교 항목 일치" not in page and "건너뜀" in page
        assert row[3 if ledger == "tissue" else 2] not in page and "/ledger/import/commit" not in page
    assert service._store.entries() == before and not service._previews


@pytest.mark.parametrize("kind, original, corrected", [
    ("colon", "", "합성수동확인"), ("colon", "", "HP+"), ("stomach", "HP-", "합성미지원"),
])
def test_noncomparable_findings_are_held_for_manual_check(service, kind, original, corrected):
    row = biopsy_row(DAY, "T810002", "T-8102", "합성검토", reported=DAY, kind=kind, sydney=original)
    service.commit_import(service.preview_import(period_book("tissue", [row]), "tissue"))
    before = service._store.entries()
    row[15] = corrected
    book = period_book("tissue", [row])
    result = service.reconcile(book, "tissue", DAY, DAY)
    assert result["incomplete"] and result["pending_total"] == 1
    assert result["same_total"] == result["difference_total"] == result["missing_total"] == 0
    assert result["issues"][0].row == 2 and result["sheets"][0]["review"] == 1
    app = create_app(service)
    with TestClient(app) as client:
        page = compare(client, app, book, ledger="tissue").text
        assert "대조 미완료" in page and "특이소견" in page and "확인 필요" in page
        assert "비교 항목 일치" not in page and corrected not in page and "합성검토" not in page
    assert service._store.entries() == before


def test_tissue_compares_mapped_sex_age_and_supported_sydney_fields(service):
    row = biopsy_row(DAY, "T810003", "T-8103", "합성비교", reported=DAY, sydney="HP-/Neu++")
    row[4] = None
    service.commit_import(service.preview_import(period_book("tissue", [row]), "tissue"))
    row[15] = "Neu++/HP-"
    same = service.reconcile(period_book("tissue", [row]), "tissue", DAY, DAY)
    assert same["same_total"] == 1 and not same["incomplete"]
    row[4], row[5], row[15] = 0, "F", "HP-/Neu+"
    changed = service.reconcile(period_book("tissue", [row]), "tissue", DAY, DAY)
    assert changed["same_total"] == 0 and changed["difference_total"] == 1
    assert set(changed["differences"][0]["fields"]) == {"성별", "나이", "특이소견"}


@pytest.mark.parametrize("ledger", ["tissue", "clo"])
@pytest.mark.parametrize("insert_at", [1, None])
def test_unnamed_column_reports_location_only_and_blank_padding_is_allowed(service, ledger, insert_at):
    if ledger == "clo":
        headers = ["검사일", "차트번호", "수진자명", "성별", "CLO결과"]
        row = CLO_ROW.copy()
    else:
        headers = BIOPSY_HEADERS.copy()
        row = biopsy_row(DAY, "T810004", "T-8104", "합성수기", reported=DAY)
    service.commit_import(service.preview_import(period_book(ledger, [row]), ledger))
    before = service._store.entries()
    index = len(row) if insert_at is None else insert_at
    if insert_at is not None:
        headers.insert(index, None)
    row.insert(index, "  ")
    blank = period_book(ledger, [headers, row], headers=False)
    summary = service.reconcile(blank, ledger, DAY, DAY)
    assert not summary["incomplete"] and summary["same_total"] == 1
    row[index] = "합성숨김표식"
    book = period_book(ledger, [headers, row], headers=False)
    app = create_app(service)
    with TestClient(app) as client:
        page = compare(client, app, book, ledger=ledger).text
        assert "시트 1 2행" in page and f"{chr(65 + index)}열" in page
        assert "머리글 없는 열" in page and "대조 미완료" in page and "동일 0건" in page
        assert "합성숨김표식" not in page and "비교 항목 일치" not in page
    assert service._store.entries() == before


@pytest.mark.parametrize("change", ["same", "name", "blank", "procedure", "formula"])
@pytest.mark.parametrize("reverse", [False, True])
def test_import_holds_whole_book_when_an_identity_is_unclear(service, change, reverse):
    row = biopsy_row(DAY, "T-8301", "T-8301", "합성한건")
    other = row.copy()
    if change == "name":
        other[3] = "합성충돌"
    if change in ("blank", "procedure"):
        other[1] = ""
    if change == "procedure":
        row[1], other[8] = "", ""
    if change == "formula":
        other[1] = "=1+1"
    unrelated = biopsy_row(DAY, "T-8302", "T-8302", "합성다른건")
    sheets = [[row], [other, unrelated]]
    book = period_book("tissue", *(reversed(sheets) if reverse else sheets))
    token = service.preview_import(book, "tissue")
    summary = service.preview(token)
    assert summary["blocked"] and summary["issue_total"] >= 1
    if change != "formula":
        assert summary["new_total"] == 1 and summary["issue_total"] >= 2
    with pytest.raises(DashboardError) as error:
        service.commit_import(token)
    assert error.value.status_code == 409 and not service._store.entries() and not service._store.imports()


def test_distinct_numbered_repeats_and_one_numberless_candidate(service):
    rows = [biopsy_row(DAY, ref, "T-8303", "합성반복") for ref in ("T-8331", "T-8332")]
    book = period_book("tissue", rows)
    assert service.commit_import(service.preview_import(book, "tissue")) == 2
    blank = rows[0].copy()
    blank[1] = ""
    summary = service.preview(service.preview_import(period_book("tissue", [blank]), "tissue"))
    assert summary["blocked"] and summary["new_total"] == 0
    assert summary["issues"][0].code == "AMBIGUOUS"
    service.register("BIOPSY", "T-8304", "합성반복", DAY, procedure_type="stomach", specimen_count="1")
    for row in rows:
        row[2], row[1] = "T-8304", row[1] + "B"
    summary = service.preview(service.preview_import(period_book("tissue", rows), "tissue"))
    assert summary["blocked"] and summary["new_total"] == 0
    assert [i.code for i in summary["issues"]] == ["AMBIGUOUS", "AMBIGUOUS"]
