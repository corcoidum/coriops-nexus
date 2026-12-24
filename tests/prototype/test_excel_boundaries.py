"""합성 XLSX 원본과 직원 화면, 별도 PostgreSQL 조회로 가져오기 경계를 확인한다."""

from io import BytesIO
import unicodedata

from openpyxl import Workbook
import pytest

from ledger_helpers import BIOPSY_HEADERS, SHORT_HEADERS, biopsy_row, import_token, period_book, short_row
import test_excel_safety as safety
from test_excel_safety import COMMIT, DAY, PREVIEW, state, upload


engine, clean, clock, parts, logged = safety.engine, safety.clean, safety.clock, safety.parts, safety.logged
CLO = ["검사일", "차트번호", "수진자명", "성별", "CLO결과"]
SHORT = [DAY, "T-2001", "합성대조", "M", "+"]
INSPECT = "/ledger/preview"


def row(ref="", chart="T-2001", kind="stomach", count=2):
    return biopsy_row(DAY, ref, chart, "합성대조", kind=kind, count=count, reported=DAY)


def excel(*sheets):
    book = Workbook()
    for n, (title, headers, rows) in enumerate(sheets):
        sheet = book.create_sheet() if n else book.active
        sheet.title = title
        sheet.append(headers)
        for record in rows:
            sheet.append(record)
    out = BytesIO()
    book.save(out)
    return out.getvalue()


def compare(client, content, ledger="tissue"):
    return upload(client, content, ledger, "/ledger/reconcile", start=str(DAY), end=str(DAY))


def blocked(logged, content, ledger):
    client, service = logged
    before = state(service)
    for path in (INSPECT, PREVIEW):
        page = upload(client, content, ledger, path)
        assert page.status_code == 200 and "파일 전체 저장 보류" in page.text
        assert 'name="token"' not in page.text and COMMIT not in page.text
        assert not page.context.get("token") and "reference" not in page.context["preview"]
    assert not service._previews and state(service) == before


@pytest.mark.parametrize("title, ledger, headers, data", [
    ("CLO", "clo", BIOPSY_HEADERS, row("R099", kind="colon")),
    ("CLO", "clo", [*CLO[:-1], "조직검사결과"], SHORT),
    ("Biopsy", "tissue", CLO, SHORT),
    ("CLO", "clo", [*CLO[:-1], "결과", "부위"], [*SHORT, "합성"]),
    ("Biopsy", "tissue", [*BIOPSY_HEADERS[:14], "CLO결과", *BIOPSY_HEADERS[15:]], row()),
])
def test_conflicting_schema_blocks_entire_file(logged, title, ledger, headers, data):
    other = ("조직검체장부", BIOPSY_HEADERS, [row("R090", "T-2090")])
    bad = (title, headers, [data])
    blocked(logged, excel(other, bad), "")
    blocked(logged, excel(bad), ledger)
    page = compare(logged[0], excel(bad), ledger)
    assert page.status_code == 200 and "건너뜀" in page.text and "대조 미완료" in page.text
    assert page.context["preview"]["excel_total"] == 0


@pytest.mark.parametrize("result", ["", "+"])
def test_wrong_explicit_choice_cannot_reimport_exact_clo_file(logged, result):
    client, service = logged
    sheet = ("CLO", CLO, [[*SHORT[:-1], result]])
    content = excel(sheet)
    token = import_token(upload(client, content, ""))
    safety.intake.send(client, COMMIT, dict(token=token))
    blocked(logged, content, "tissue")
    normal = ("Biopsy", BIOPSY_HEADERS, [row("R090", "T-2090")])
    blocked(logged, excel(normal, sheet), "tissue")
    blocked(logged, excel(normal), "clo")
    blocked(logged, excel(("CLO", [*CLO[:-1], "검사결과"], [SHORT])), "tissue")
    assert [e.kind for e in service._store.entries()] == ["CLO"]


def test_approved_mixed_workbook_keeps_five_distinct_exams(logged):
    client, service = logged
    content = excel(("Biopsy", BIOPSY_HEADERS, [row("R001"), row("R002", count=3), row(kind="colon")]),
                    ("CLO", CLO, [SHORT]),
                    ("Stool", SHORT_HEADERS, [short_row(DAY, "R001", "T-2001", "합성대조", reported=DAY)]))
    token = import_token(upload(client, content, ""))
    safety.intake.send(client, COMMIT, dict(token=token))
    before = state(service)
    assert tuple(map(len, before[:4])) == (5, 5, 1, 5) and len(before[-1]) == 1
    assert "새로 저장할 행 없음" in upload(client, content, "").text
    for ledger, total in (("tissue", 3), ("clo", 1)):
        preview = compare(client, content, ledger).context["preview"]
        assert preview["same_total"] == total and preview["pending_total"] == preview["missing_total"] == 0
    assert state(service) == before


@pytest.mark.parametrize("index", [0, 6, 13])
@pytest.mark.parametrize("value", ["2026112", 2026112])
def test_compact_dates_must_be_unambiguous(logged, index, value):
    bad = row()
    bad[index] = value
    content = excel(("Biopsy", BIOPSY_HEADERS, [bad, row("R002", "T-2002")]))
    for ledger in ("", "tissue"):
        blocked(logged, content, ledger)
        for path in (PREVIEW, INSPECT):
            preview = upload(logged[0], content, ledger, path).context["preview"]
            assert preview["new_total"] == preview["sheets"][0]["counts"]["invalid"] == 1
    page = compare(logged[0], content)
    assert "대조 미완료" in page.text and "형식 오류" in page.text
    assert page.context["preview"]["new_total"] == 1


def test_excel_dates_eight_digits_explicit_separators_and_real_blanks(logged):
    client, service = logged
    rows = []
    for n, value in enumerate((DAY, 20261105, "20261105", "2026-11-5", "2026.11.5.", "2026/11/5")):
        item = row(chart=f"T-300{n}")
        item[0] = item[6] = item[13] = value
        rows.append(item)
    rows.append(biopsy_row(DAY, "", "T-3999", "합성대조", result="", entrusted=False))
    token = import_token(upload(client, excel(("Biopsy", BIOPSY_HEADERS, rows))))
    safety.intake.send(client, COMMIT, dict(token=token))
    entries = service._store.entries()
    assert len(entries) == len(rows)
    for entry in entries:
        assert entry.exam_date == DAY
        expected = None if entry.chart_no == "T-3999" else DAY
        assert entry.entrusted_on == entry.reported_on == expected


@pytest.mark.parametrize("scenario", ["multiple", "unknown", "exact", "blank", "two_numbers",
                                      "names", "db_name", "empty", "clo", "clo_duplicate",
                                      "revised", "coexist", "coexist_exact", "duplicate_blank"])
def test_period_candidates_are_order_independent_and_held_once(logged, scenario):
    client, service = logged
    ledger = "clo" if scenario.startswith("clo") else "tissue"
    first, second, colon = row("R001"), row("R002", count=3), row(kind="colon")
    same, pending = 0, 1
    extra = row("R004", "T-2004")
    if scenario in ("multiple", "unknown", "exact"):
        service.commit_import(service.preview_import(period_book(ledger, [first, second, colon]), ledger))
        rows = [row(), colon]
        same, pending = 1, 2
        if scenario == "unknown":
            rows = [row(kind="")]
            same, pending = 0, 3
        if scenario == "exact":
            rows.append(first)
            same, pending = 2, 1
    elif scenario in ("revised", "coexist", "coexist_exact", "duplicate_blank"):
        service.commit_import(service.preview_import(period_book(ledger, [first]), ledger))
        rows = [first, row("R001", count=5)] if scenario == "revised" else [row(), row()]
        if scenario.startswith("coexist"):
            service.register("BIOPSY", "T-2001", "합성대조", DAY, procedure_type="stomach", specimen_count="2")
            rows, pending = [row()], 2
            if scenario == "coexist_exact":
                rows.append(first)
                same, pending = 1, 1
    elif ledger == "clo":
        for _ in range(2):
            service.register("CLO", "T-2001", "합성대조", DAY, sex="M")
        rows = [SHORT] * (2 if scenario == "clo_duplicate" else 1)
        extra = [DAY, "T-2004", "합성대조", "M", "+"]
        pending = 2
    else:
        if scenario == "empty":
            pending = 0
        else:
            service.commit_import(service.preview_import(period_book(ledger, [row()]), ledger))
        rows = [row(), first] if scenario != "two_numbers" else [first, second]
        if scenario in ("names", "db_name"):
            different = row()
            different[3] = "합성다른이름"
            rows = [different, row()] if scenario == "names" else [different]
    before = state(service)
    rows.append(extra)
    for order in (rows, rows[::-1]):
        for sheets in ([order], [[r] for r in order]):
            page = compare(client, period_book(ledger, *sheets), ledger)
            preview = page.context["preview"]
            assert preview["incomplete"] and preview["new_total"] == 1
            assert preview["same_total"] == same and preview["pending_total"] == pending
            assert preview["difference_total"] == preview["missing_total"] == 0
            assert not preview["missing"] and not preview["differences"]
            assert all(str(entry["id"]) not in page.text for entry in before[0])
    assert state(service) == before


@pytest.mark.parametrize("reverse", [False, True])
def test_optional_summary_is_excluded_but_real_duplicate_columns_block(logged, reverse):
    client, service = logged
    good = ("합성장부", BIOPSY_HEADERS, [row()])
    summary = ("합성요약", ["검사일", "시행날짜"], [[DAY, DAY]])
    duplicate = ("합성중복", [*BIOPSY_HEADERS, "시행날짜"], [[*row(chart="T-2099"), DAY]])
    blocked(logged, excel(good, duplicate), "tissue")
    content = excel(*((summary, good) if reverse else (good, summary)))
    for path in (INSPECT, PREVIEW):
        page = upload(client, content, "tissue", path)
        assert page.status_code == 200 and f"읽지 않은 시트: 시트 {1 if reverse else 2}" in page.text
        assert page.context["preview"]["issue_total"] == 0 and "합성요약" not in page.text
        assert (COMMIT in page.text) == (path == PREVIEW)
    safety.intake.send(client, COMMIT, dict(token=import_token(page)))
    assert service._store.imports()[0].sheet_counts == {f"시트 {2 if reverse else 1}": 1}


def test_visible_targets_follow_the_selected_form_and_batch(logged):
    client, service = logged
    def issue(*records):
        content = excel(("합성내부시트", BIOPSY_HEADERS, records))
        page = upload(client, content)
        token = import_token(page)
        details = page.context["preview"]
        again = safety.intake.send(client, safety.REVIEW, dict(token=token))
        for response in (page, again):
            assert response.status_code == 200 and "기간 대조와 무관하게 파일 전체" in response.text
            assert "조직검체 장부" in response.text and "시트 1 2행" in response.text
            assert details["reference"] in response.text and details["reference"] not in token
            assert all(marker not in response.text for marker in ("합성내부시트", "합성대조", "T-68", "합성.xlsx"))
            assert details["reference"] not in response.text.split("</title>")[0]
            assert response.context["preview"]["destinations"] == details["destinations"]
        return token, details

    first, a = issue(row(chart="T-6801"))
    second, b = issue(row(chart="T-6811"))
    other = row(chart="T-6901")
    _, c = issue(other)
    earlier = row(chart="T-6808")
    earlier[0] = earlier[6] = earlier[13] = DAY.replace(month=8)
    _, multi = issue(earlier, other)
    assert len({m["reference"] for m in (a, b, c, multi)}) == 4
    assert len({m["destinations"][0]["chart"] for m in (a, b, c)}) == 3
    assert multi["earliest"] == earlier[0] and multi["latest"] == DAY
    assert multi["destinations"][1] == dict(c["destinations"][0], row=3)
    safety.intake.send(client, COMMIT, dict(token=second))
    saved = state(service)
    assert len(saved[0]) == len(saved[2]) == len(saved[-1]) == 1 and first != second
    assert saved[2][0]["id"].replace("-", "").startswith(b["reference"])
    assert service._store.entries()[0].chart_no == "T-6811"


def test_receipt_only_on_committed_post_never_by_url_or_shared_session(logged):
    client, service = logged
    pages = [upload(client, safety.book(*charts)) for charts in (("T-6101",), ("T-6102", "T-6103"))]
    refs = [p.context["preview"]["reference"] for p in pages]
    for index in (1, 0):
        form = dict(token=import_token(pages[index]))
        page = safety.intake.send(client, COMMIT, form)
        assert page.status_code == 200 and "no-store" in page.headers["cache-control"]
        assert refs[index] in page.text and refs[1-index] not in page.text
        assert f"신규 {index+1}건을 저장했습니다" in page.text
        assert form["token"] not in page.text and "location" not in page.headers
        assert safety.intake.send(client, COMMIT, form).status_code == 410
    before = state(service)
    assert len(before[0]) == 3 and len(before[2]) == 2 and len(before[-1]) == 3

    def no_receipt(session):
        for url in ("/ledger/excel?notice=imported", "/ledger/excel?reference=" + refs[0], "/ledger/excel"):
            page = session.get(url)
            assert page.status_code == 200 and "새로고침" in page.text and "수기로" in page.text
            assert all(x not in page.text for x in (*refs, "가져오기를 마쳤습니다", "건을 저장했습니다"))
        assert session.get(COMMIT).status_code == 405

    no_receipt(client)
    for name in ("firstshift", "secondshift"):
        with safety.auth.client_for(client.app) as other:
            assert safety.auth.login(other, name).status_code == 303
            no_receipt(other)
    with safety.auth.client_for(safety.create_app(service, auth=client.app.state.auth)) as default:
        default.cookies.update(client.cookies)
        no_receipt(default)
    with safety.auth.client_for(safety.create_app(safety.intake.ManualDashboardService())) as demo:
        no_receipt(demo)
    assert before == state(service)


@pytest.mark.parametrize("change", ["kind", "kind_name", "chart", "date", "invalid_date", "duplicate"])
def test_conflicting_number_has_no_missing_or_difference_link(logged, change):
    client, service = logged
    original = row("X001")
    actual_missing = row("X099", "T-2099")
    actual_missing[3] = "합성누락"
    initial = period_book("tissue", [original, actual_missing])
    service.commit_import(service.preview_import(initial, "tissue"))
    with service.engine.connect() as db:
        keys = dict(db.exec_driver_sql("SELECT p.chart_no, e.id FROM exams e JOIN patients p ON p.id=e.patient_id").all())
    before = state(service)
    conflict = original.copy()
    if change in ("kind", "kind_name", "duplicate"):
        conflict[8] = "colon"
    if change == "kind_name":
        conflict[3] = "합성오류"
    if change == "chart":
        conflict[2] = "T-2101"
    if change in ("date", "invalid_date"):
        conflict[0] = DAY.replace(day=4) if change == "date" else 2026112
    rows = [conflict, row("X055", "T-2055")]
    if change == "duplicate":
        rows.append(conflict)
    for order in (rows, rows[::-1]):
        for sheets in ([order], [[r] for r in order]):
            content = period_book("tissue", *sheets)
            page = upload(client, content, "tissue", "/ledger/reconcile", start="2026-11-04", end=str(DAY))
            summary = page.context["preview"]
            assert summary["pending_total"] == summary["missing_total"] == summary["new_total"] == 1
            assert summary["same_total"] == summary["difference_total"] == 0
            assert [item["entry"].id for item in summary["missing"]] == [keys["T-2099"]]
            assert page.text.count("selected_id=") == 1 and f'selected_id={keys["T-2099"]}' in page.text
            assert all(value not in page.text for value in (str(keys["T-2001"]), "합성대조", "T-2001", "X001"))
            assert sum(s["counts"]["invalid"] for s in summary["sheets"]) == len(rows) - 1
            if change != "invalid_date":
                assert any(i.code == "IDENTITY_MISMATCH" for i in summary["issues"])
            assert state(service) == before
    blocked(logged, content, "tissue")


def test_count_each_excluded_row_once_while_preserving_multiple_diagnostics(logged):
    one, two = row("X001"), row()
    two[3] = "합성불일치"
    for order in ([one, two], [two, one]):
        content = period_book("tissue", [*order, row("X055", "T-2055")])
        for path in (INSPECT, PREVIEW):
            page = upload(logged[0], content, "tissue", path)
            preview = page.context["preview"]
            counts = preview["sheets"][0]["counts"]
            assert (counts["new"], counts["invalid"], preview["issue_total"]) == (1, 2, 4)
            assert COMMIT not in page.text


@pytest.mark.parametrize("ledger", ["tissue", "clo"])
@pytest.mark.parametrize("clue", ["name", "result", "both", "field"])
@pytest.mark.parametrize("damaged", [True, False])
def test_foreign_ledger_is_not_a_summary_even_when_required_header_is_damaged(logged, ledger, clue, damaged):
    tissue = ("Biopsy", BIOPSY_HEADERS, [row("X088", "T-2088")])
    clo = ("CLO", CLO, [SHORT])
    normal, other = (tissue, clo) if ledger == "tissue" else (clo, tissue)
    title, headers, rows = other
    if clue in ("name", "result"):
        # 공통 5열만 남겨 장부명과 결과 열을 독립적으로 시험한다.
        headers = [*CLO[:-1], headers[-1] if ledger == "tissue" else "조직검사결과"]
        rows = [SHORT]
    if clue == "field":
        # 조직 전용 열 또는 CLO 전용 결과 열이 단독으로 남는다.
        headers = ["결과" if h == "조직검사결과" else h for h in headers]
    if clue == "name":
        headers = [*headers[:-1], "결과"]
    if clue in ("result", "field"):
        title = "합성월별"
    if damaged:
        headers = ["미등록열" if h == "수진자명" else h for h in headers]
    foreign = (title, headers, rows)
    for sheets in ((normal, foreign), (foreign, normal)):
        content = excel(*sheets)
        blocked(logged, content, ledger)
        if clue == "both" and damaged:
            blocked(logged, content, "")


@pytest.mark.parametrize("header", ["미등록", None, "removed"])
@pytest.mark.parametrize("result", ["+", None])
def test_monthly_damaged_clo_with_or_without_result_never_partially_saves(logged, header, result):
    good = ("Biopsy", BIOPSY_HEADERS, [row("X001", "T-2011")])
    headers, record = CLO.copy(), [*SHORT[:-1], result]
    if header == "removed":
        headers.pop(2)
        record.pop(2)
    else:
        headers[2] = header
    for result_header in ("CLO결과", "결과"):
        headers[-1] = result_header
        problem = ("합성월별", headers, [record])
        for sheets in ((good, problem), (problem, good)):
            blocked(logged, excel(*sheets), "tissue")


def test_same_chart_same_date_confirmation_shows_original_encounter_evidence(logged):
    client, service = logged
    forms = []
    for ref, kind in (("T-9101", "stomach"), ("T-9102", "colon"), ("T-9201", "stomach"),
                      ("T-9103", "stomach"), ("", "stomach"), ("X001", "stomach")):
        page = upload(client, period_book("tissue", [row(ref, "T-8877", kind)]))
        token = import_token(page)
        again = safety.intake.send(client, safety.REVIEW, dict(token=token))
        for view in (page, again):
            assert "회차" in view.text and "다시 대조" in view.text
            assert ("위내시경" if kind == "stomach" else "대장내시경") in view.text
            assert ("••" + ref[-2:] if ref else "번호 없음") in view.text
            assert all(word not in view.text for word in ("T-8877", "합성대조", "X001", "T-91", "T-92"))
            assert token not in view.text.split("<tbody>")[1].split("</tbody>")[0]
        assert page.context["preview"]["destinations"] == again.context["preview"]["destinations"]
        forms.append((token, page.context["preview"]["destinations"][0]))
    assert len({item["report"] for _, item in forms}) == len(forms)
    assert len({item["chart"] for _, item in forms}) == 1
    assert safety.intake.send(client, COMMIT, dict(token=forms[1][0])).status_code == 200
    assert [(e.report_ref, e.procedure_type) for e in service._store.entries()] == [("T-9102", "colon")]
    saved = state(service)
    assert len(saved[0]) == len(saved[2]) == len(saved[-1]) == 1


@pytest.mark.parametrize("index,value", [
    (0, None), (0, "=DATE(2026,11,5)"), (0, "#VALUE!"), (0, 2026112), (0, "2026112"),
    (6, "#N/A"), (13, "#N/A"), (13, "=TODAY()"), (4, "#REF!"), (10, "=2+2"),
    (2, None), (3, None), (2, "잘못된차트"), (4, "형식오류"),
])
def test_invalid_numbered_row_never_hands_its_db_candidate_to_a_blank_row(logged, index, value):
    client, service = logged
    original = row("X001")
    seed = period_book("tissue", [original, row("X099", "T-2099")])
    service.commit_import(service.preview_import(seed, "tissue"))
    with service.engine.connect() as db:
        ids = dict(db.exec_driver_sql("SELECT report_ref, id FROM exams").all())
    before = state(service)
    invalid = row("X001", kind="colon")
    invalid[index] = value
    new, blank = row("X055", "T-2055"), row(count=8)
    for first in ([invalid, new], [new, invalid]):
        for sheets in ([first, [blank]], [[blank], first]):
            content = period_book("tissue", *sheets)
            for path in ("/ledger/reconcile", INSPECT, PREVIEW):
                period = dict(start="2026-11-04", end=str(DAY)) if path == "/ledger/reconcile" else {}
                page = upload(client, content, "tissue", path, **period)
                summary = page.context["preview"]
                assert page.status_code == 200 and summary["blocked"]
                assert summary["difference_total"] == 0 and summary["new_total"] == 1
                assert summary["pending_total"] == 1 and "DB 대조 보류 1건" in page.text
                assert sum(s["counts"]["invalid"] for s in summary["sheets"]) == 2
                assert sum(s["counts"]["same"] for s in summary["sheets"]) == 0
                assert str(ids["X001"]) not in page.text and "접수번호, 검체수량" not in page.text
                assert not page.context.get("token") and COMMIT not in page.text
                if period:
                    assert summary["pending_total"] == summary["missing_total"] == 1
                    assert page.text.count("selected_id=") == 1 and f'selected_id={ids["X099"]}' in page.text
                assert not service._previews and state(service) == before


@pytest.mark.parametrize("index,value,held", [
    (0, None, 1), (0, "=TODAY()", 1), (0, "#N/A", 1), (2, None, 1), (3, None, 1),
    (1, '="X001"', 1), (1, "#VALUE!", 1), (1, True, 1), (1, DAY, 1), (1, "잘못된번호", 1), (0, DAY.replace(day=1), 0),
])
def test_four_repeats_preserve_exact_matches_and_respect_unreadable_number_or_outside(logged, index, value, held):
    client, service = logged
    records = [row("X001", kind="colon"), row("Y101", count=3), row("Y102"), row("X099", "T-2099")]
    seed = period_book("tissue", records)
    service.commit_import(service.preview_import(seed, "tissue"))
    before = state(service)
    assert compare(client, seed).context["preview"]["same_total"] == 4
    records[0][index] = value
    for order in (records, records[::-1]):
        page = compare(client, period_book("tissue", *[[entry] for entry in order]))
        summary = page.context["preview"]
        assert summary["same_total"] == 3 and summary["difference_total"] == summary["new_total"] == 0
        assert summary["pending_total"] == held and summary["missing_total"] == 1 - held
        assert page.text.count("selected_id=") == 1 - held
    assert state(service) == before


def test_other_ledger_and_outside_error_do_not_claim_number(logged):
    client, service = logged
    service.commit_import(service.preview_import(period_book("tissue", [row("X001")]), "tissue"))
    before = state(service)
    old = row("X001")
    old[0], old[6] = DAY.replace(day=1), "#N/A"
    stool = short_row(DAY, "X001", "T-2001", "합성대조")
    stool[0] = "#VALUE!"
    content = excel(("Biopsy", BIOPSY_HEADERS, [old]), ("Stool", SHORT_HEADERS, [stool]))
    summary = compare(client, content).context["preview"]
    assert summary["pending_total"] == 0 and summary["missing_total"] == 1
    mixed = excel(("Biopsy", BIOPSY_HEADERS, [row("X001")]), ("Stool", SHORT_HEADERS, [stool]))
    for path in (INSPECT, PREVIEW):
        page = upload(client, mixed, "", path)
        assert page.context["preview"]["sheets"][0]["counts"]["same"] == 1
        assert COMMIT not in page.text
    assert state(service) == before


@pytest.mark.parametrize("ledger", ["tissue", "clo"])
@pytest.mark.parametrize("prefix", [[["합성 월별 장부"]], [[]], [[], ["합성 제목"], [], [], ["합성 안내"]]])
@pytest.mark.parametrize("clue", ["full", "exclusive", "uncertain"])
def test_shifted_work_sheets_never_become_summaries(logged, ledger, prefix, clue):
    tissue = ("Biopsy", BIOPSY_HEADERS, [row("X001")])
    clo = ("CLO", CLO, [SHORT])
    normal, (_, headers, rows) = (tissue, clo) if ledger == "tissue" else (clo, tissue)
    if clue == "exclusive":
        headers = ["CLO결과" if ledger == "tissue" else "검체수량"]
    if clue == "uncertain":
        headers = ["열가", "열나", "열다", "열라"]
    hidden = ("합성월별", prefix[0], [*prefix[1:], headers, *rows])
    for sheets in ((normal, hidden), (hidden, normal)):
        content = excel(*sheets)
        for choice in ("", ledger):
            blocked(logged, content, choice)
            page = upload(logged[0], content, choice)
            assert "첫 행" in page.text and "합성월별" not in page.text and "합성 제목" not in page.text


@pytest.mark.parametrize("header", ["CLO 결과", "clo결과", "CLO결과"])
@pytest.mark.parametrize("result", ["-", ""])
def test_foreign_result_variants_never_silently_map_to_tissue(logged, header, result):
    normal = ("Biopsy", BIOPSY_HEADERS, [row("X001", "T-2098")])
    other = ("합성월별", [*CLO[:-1], header], [[*SHORT[:-1], result]])
    client, service = logged
    before = state(service)
    for sheets in ((normal, other), (other, normal)):
        content = excel(*sheets)
        blocked(logged, content, "tissue")
        assert safety.intake.send(client, COMMIT, dict(token="invalid")).status_code == 410
        assert state(service) == before


@pytest.mark.parametrize("ledger", ["tissue", "clo", "fobt"])
@pytest.mark.parametrize("result", ["결과", "검사결과"])
def test_monthly_common_fields_cannot_establish_ledger_from_choice_alone(logged, ledger, result):
    blocked(logged, excel(("합성월별", [*CLO[:-1], result], [SHORT])), ledger)


@pytest.mark.parametrize("header", ["clo 결과", "C L O 결 과", "검사 일", "시행 날짜", "차트 번호", "성 별"])
def test_risk_normalization_detects_duplicate_or_shifted_headers_without_mapping(logged, header):
    client, service = logged
    repeated = excel(("CLO", [*CLO, header], [[*SHORT, "합성숨김"]]))
    blocked(logged, repeated, "clo")
    page = upload(client, repeated, "clo", INSPECT)
    assert "같은 항목의 열" in page.text and "합성숨김" not in page.text
    held = excel(("CLO", [*CLO[:-1], "clo 결과"], [SHORT]))
    blocked(logged, held, "")
    blocked(logged, held, "clo")
    shifted = excel(("Biopsy", BIOPSY_HEADERS, [row("X001")]),
                    ("합성월별", ["제목"], [[], ["c Lo 결 과"], ["-"]]))
    for ledger in ("", "tissue"):
        blocked(logged, shifted, ledger)
    assert not service._store.entries()


def test_summary_scan_respects_row_limit_and_normal_monthly_tissue(logged):
    client, service = logged
    good = ("합성월별", BIOPSY_HEADERS, [row("X001")])
    too_long = ("합성요약", ["합성제목"], [["합성"]] * (service._config.max_rows_per_sheet + 1))
    blocked(logged, excel(good, too_long), "tissue")
    summary = ("합성요약", ["검사일", "시행날짜"], [[DAY, DAY]])
    page = upload(client, excel(good, summary), "tissue")
    assert "읽지 않은 시트: 시트 2" in page.text and import_token(page)


@pytest.mark.parametrize("errors,columns", [
    ([(0, "=DATE(2026,11,5)")], "검사일"),
    ([(0, "#VALUE!")], "검사일"),
    ([(1, '="X98765"')], "접수번호"),
    ([(1, "#REF!")], "접수번호"),
    ([(0, "#N/A"), (6, "=TODAY()"), (13, "#VALUE!")], "검사일, 위탁일, 결과보고일"),
    ([], None),
])
def test_recheck_only_a_copy_with_safe_error_locations(logged, errors, columns):
    client, service = logged
    before = state(service)
    record = row("X98765", "T-9876")
    for index, value in errors:
        record[index] = value
    normal = ("Biopsy", BIOPSY_HEADERS, [row("X12345", "T-1234")])
    problem = (("합성월별", BIOPSY_HEADERS, [record]) if errors else
               ("합성월별", ["합성제목"], [[], CLO, SHORT]))
    content = excel(normal, problem)
    for path in (INSPECT, PREVIEW, "/ledger/reconcile"):
        period = dict(start=str(DAY), end=str(DAY)) if path == "/ledger/reconcile" else {}
        page = upload(client, content, "tissue", path, **period)
        assert page.status_code == 200 and "no-store" in page.headers["cache-control"]
        summary = page.context["preview"]
        assert summary["blocked"] and ("대조 미완료" if period else "파일 전체 저장 보류") in page.text
        assert "원본은 그대로 보존" in page.text and "별도 사본에서만" in page.text and "다시 대조" in page.text
        assert "원본의 시트 종류와 첫 행 머리글을 수정" not in page.text
        assert "접수번호는 문자나 숫자만" not in page.text
        if columns:
            assert f"시트 2 2행</td><td>{columns}</td>" in page.text
            assert "해당 오류 셀" in page.text
            assert summary["issue_total"] == 1 and summary["sheets"][1]["counts"]["invalid"] == 1
        else:
            assert "시트 종류와 첫 행 머리글" in page.text
            assert ("시트 2 전체" if period else "시트 2 3행") in page.text
        assert all(word not in page.text for word in (
            "합성.xlsx", "합성월별", "합성제목", "합성대조", "T-9876", "T-1234", "X98765", "X12345",
            "DATE(", "TODAY(", "#VALUE!", "#REF!", "#N/A", 'name="token"', COMMIT))
        assert not page.context.get("token") and "reference" not in summary
        assert not service._previews and state(service) == before


@pytest.mark.parametrize("variant", [
    unicodedata.normalize("NFD", "CLO결과"), "ＣＬＯ결과", "C\u200bLO결과",
    unicodedata.normalize("NFD", "ｃＬＯ 결\u2060과"), "CLO\ufeff결과", "CLO결\ufe0f과",
], ids=["nfd", "wide", "zero-width", "combined", "bom", "variation"])
def test_unicode_result_variants_are_never_selected_or_discarded(logged, variant):
    client, service = logged
    before = state(service)
    normal = ("Biopsy", BIOPSY_HEADERS, [row("X010", "T-9010")])
    for headers in (["CLO결과", variant], [variant, "CLO결과"]):
        for values in (["-", "+"], ["" if name == "CLO결과" else "+" for name in headers]):
            content = excel(("11월", [*CLO[:-1], *headers], [[*SHORT[:-1], *values]]))
            blocked(logged, content, "clo")
            page = upload(client, content, "clo", INSPECT)
            assert "같은 항목의 열" in page.text and "별도 사본에서만" in page.text
            assert variant not in page.text and "대조 번호" not in page.text
    foreign = excel(("Biopsy", [*BIOPSY_HEADERS, variant], [[*row("X010"), "+"]]))
    for ledger in ("", "tissue"):
        blocked(logged, foreign, ledger)
    assert "선택한 장부의 결과 열이 아님" in compare(client, foreign).text
    single = ("CLO", [*CLO[:-1], variant], [SHORT])
    for ledger in ("", "clo"):
        blocked(logged, excel(single), ledger)
    monthly = excel(("11월", [*CLO[:-1], variant], [SHORT]))
    for ledger in ("clo", "tissue"):
        blocked(logged, monthly, ledger)
    shifted = ("11월", ["합성제목"], [[], [variant], ["+"]])
    for ledger in ("", "tissue"):
        blocked(logged, excel(normal, shifted), ledger)
    assert safety.intake.send(client, COMMIT, dict(token="invalid")).status_code == 410
    assert not service._previews and state(service) == before


@pytest.mark.parametrize("alias", [unicodedata.normalize("NFD", "시행날짜"), "차\u200d트번호",
                                    "검\u200b체수량", unicodedata.normalize("NFD", "조직검사결과")])
def test_unicode_aliases_are_only_used_to_detect_conflicts(logged, alias):
    content = excel(("Biopsy", [*BIOPSY_HEADERS, alias], [[*row("X010"), "합성숨김"]]))
    blocked(logged, content, "")
    page = upload(logged[0], content, "tissue", INSPECT)
    assert "같은 항목의 열" in page.text and "합성숨김" not in page.text and alias not in page.text


@pytest.mark.parametrize("ledger", ["tissue", "clo", ""])
@pytest.mark.parametrize("reverse", [False, True])
def test_exact_headers_preserve_every_result_and_blank_with_a_summary(logged, ledger, reverse):
    client, service = logged
    tissue = ("Biopsy" if not ledger else "11월 조직", BIOPSY_HEADERS, [
        row("X010", "T-9010"), biopsy_row(DAY, "X011", "T-9011", "합성대조", result="")])
    clo = ("CLO" if not ledger else "11월 CLO", CLO,
           [[DAY, f"T-902{i}", "합성대조", "M", result] for i, result in enumerate(["-", "+", ""])])
    sheets = [("합성요약", ["검사일", "시행날짜"], [[DAY, DAY]])]
    expected = []
    if ledger != "clo":
        sheets.append(tissue)
        expected.extend([("T-9010", "BIOPSY", "", "H"), ("T-9011", "BIOPSY", None, None)])
    if ledger != "tissue":
        sheets.append(clo)
        expected.extend([("T-9020", "CLO", "-", None), ("T-9021", "CLO", "+", None),
                         ("T-9022", "CLO", None, None)])
    content = excel(*(sheets[::-1] if reverse else sheets))
    for path in (INSPECT, PREVIEW):
        page = upload(client, content, ledger, path)
        assert f"읽지 않은 시트: 시트 {len(sheets) if reverse else 1}" in page.text
        assert page.context["preview"]["new_total"] == len(expected)
        assert (COMMIT in page.text) == (path == PREVIEW)
    assert safety.intake.send(client, COMMIT, dict(token=import_token(page))).status_code == 200
    with service.engine.connect() as db:
        rows = db.exec_driver_sql(
            "SELECT p.chart_no, e.kind, r.result_code, r.findings->0->>'code' FROM exams e "
            "JOIN patients p ON e.patient_id=p.id LEFT JOIN exam_results r ON r.exam_id=e.id ORDER BY p.chart_no"
        ).all()
        assert rows == expected
    assert len(state(service)[-1]) == len(expected)


@pytest.mark.parametrize("index,value", [(1, "X?"), (1, "#REF!"), (1, '="X071"'), (10, "#VALUE!"), (1, "")])
def test_incomplete_candidates_checked_before_row_exclusion(logged, index, value):
    from ledger_helpers import incomplete_exam

    client, service = logged
    incomplete_exam(service, DAY)
    bad = row("X071", "T-9181")
    bad[index] = value
    before = state(service)
    for path in (INSPECT, PREVIEW, "/ledger/reconcile"):
        period = dict(start=str(DAY), end=str(DAY)) if path == "/ledger/reconcile" else {}
        page = upload(client, period_book("tissue", [row("X099"), bad]), "tissue", path, **period)
        assert page.status_code == 409 and "검체 근거" in page.text
        assert 'name="token"' not in page.text and COMMIT not in page.text
    assert not service._previews and state(service) == before
    for path in (INSPECT, PREVIEW):
        for valid in (row("X099"), row("Z071", "T-9181", kind="colon")):
            assert upload(client, period_book("tissue", [valid]), "tissue", path).status_code == 200
    assert state(service) == before


def test_blank_among_repeats_preserves_exact_numbers_and_pending_id(logged):
    client, service = logged
    records = [row("X101"), row("X102"), row("X103")]
    service.commit_import(service.preview_import(period_book("tissue", records), "tissue"))
    key, = [e.id for e in service._store.entries() if e.report_ref == "X101"]
    before = state(service)
    for first in ("", "X?", "#REF!"):
        records[0][1] = first
        for order in (records, records[::-1]):
            for path in (INSPECT, PREVIEW, "/ledger/reconcile"):
                period = dict(start=str(DAY), end=str(DAY)) if path == "/ledger/reconcile" else {}
                page = upload(client, period_book("tissue", order), "tissue", path, **period)
                summary = page.context["preview"]
                assert summary["pending_total"] == 1 and summary["pending_ids"] == {key}
                assert summary["sheets"][0]["counts"]["same"] == 2
                assert str(key) not in page.text and COMMIT not in page.text
    assert not service._previews and state(service) == before
