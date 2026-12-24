"""실제 XLSX의 미상 검사명과 같은 표시값의 원회차를 교대자까지 확인한다."""

from datetime import timedelta
from hashlib import sha256
import re

from openpyxl import load_workbook
import pytest

from test_close_reprint import paper_form
from test_excel_boundaries import row
from test_excel_safety import DAY
from test_excluded_sources import seed
from test_intake_handoff import send


@pytest.mark.parametrize("order,expected", [
    ("UC", ["U", "C"]), ("CU", ["C", "U"]), ("U", ["U"]), ("UU", ["U", "U"]),
    ("UCB", ["U", "BC"]), ("BCU", ["BC", "U"]),
    ("BC", ["BC"]), ("BCC", ["B", "C", "C"]),
])
def test_unknown_procedure_keeps_separate_rows_and_links(pair, order, expected):
    a, b = pair.a.client, pair.b.client
    service, chart = pair.a.service, "T-9040"
    ids = {k: [] for k in "UBC"}
    for index, kind in enumerate(order):
        pair.clock.moment += timedelta(seconds=1)
        if kind == "C":
            key = service.register("CLO", chart, "합성대조", DAY)
        else:
            ref = f"X90{index}"
            assert seed(service, [row(ref, chart, kind="" if kind == "U" else "stomach")]) == 1
            with pair.reader.connect() as db:
                key = db.exec_driver_sql("SELECT id FROM exams WHERE report_ref=%s", (ref,)).scalar_one()
        ids[kind].append(str(key))
    planned = {k: (None if kind == "U" else "stomach", 0) for kind in ids for k in ids[kind]}
    url = f"/ledger/paper?form=specimen&date_from={DAY}&date_to={DAY}"
    screen = a.get(url)
    form = paper_form(a, "specimen")
    assert send(a, "/ledger/paper/export", form).status_code == 303
    page = send(b, "/ledger/output-check", dict(output_id=form["request_id"]))
    assert page.status_code == 200 and "실제 파일 내용 일치" in page.text
    file, = pair.folder.iterdir()
    sheet = load_workbook(file).active
    with pair.reader.connect() as db:
        assert {k: (p, v) for k, p, v in db.exec_driver_sql(
            "SELECT id::text, procedure_type, version FROM exams")} == planned
        data = db.exec_driver_sql("SELECT targets FROM form_events WHERE request_id=%s AND phase='DONE'",
                                  (form["request_id"],)).scalar_one()
    assert data["file"] == sha256(file.read_bytes()).hexdigest()
    assert sheet.max_row == 3 + len(expected) and len(screen.context["rows"]) == len(expected)
    locations, links = [], []
    for n, group in enumerate(expected, 4):
        source = []
        for kind in group:
            key = ids[kind].pop(0)
            source.append([key, 0, "CLO" if kind == "C" else "BIOPSY"])
            links.append(f"/{'clo' if kind == 'C' else 'dashboard'}?selected_id={key}")
        locations.append(dict(sheet="검체관리장부", row=n, slot="", sources=source))
        cells = [sheet.cell(n, col).value for col in (4, 5, 6)]
        assert cells[0] == ("종류 미상" if group == "U" else "stomach")
        assert cells[1] == "N" if group == "C" else "2병" in cells[1]
        assert cells[2] == ("Y" if "C" in group else "N")
        shown = screen.context["rows"][n - 4]
        assert cells == [shown["procedure"], shown["biopsy_text"], shown["rut_done"]]
    assert data["locations"] == locations
    assert re.findall(r'href="([^"]+\?selected_id=[a-f0-9-]+)"', page.text) == links
    for link in links:
        assert str(b.get(link).context["selected"].id) == link.split("=")[1]
    for text in (screen.text, sheet["A2"].value):
        assert "N은 이 행에 연결된 검사가 없다는 뜻" in text and "미시행을 단정하지" in text
