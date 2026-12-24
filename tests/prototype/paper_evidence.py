"""병리 양식 요청의 사전 원장. 앱의 목록 쿼리나 출력 근거 파서를 재사용하지 않는다."""

from collections import Counter
from dataclasses import dataclass
from datetime import date
from hashlib import sha256
from urllib.parse import parse_qs
from uuid import UUID

from openpyxl import load_workbook


@dataclass(frozen=True)
class Source:
    key: UUID
    day: date
    chart: str
    version: int = 0


@dataclass
class Request:
    key: str
    actor: UUID
    rows: list[Source]
    scope: str
    history: list[str]
    prior: str | None
    reason: str
    state: str = "ISSUED"

    def response(self, page, status, state):
        # 결과 순서에 따라 임의로 승자를 정하지 않는다.
        body = parse_qs(page.request.content.decode())
        assert body["request_id"] == [self.key]
        assert page.status_code == status
        if state == "PUBLISHED":
            assert status == 303
        else:
            assert status == 409
        self.state = state


class PaperLedger:
    def __init__(self, reader, folder, sources):
        self.reader, self.folder = reader, folder
        self.sources = sorted(sources, key=lambda r: r.day)
        self.requests = {}
        self.frozen = {}
        with reader.connect() as db:
            db.exec_driver_sql("SET TRANSACTION READ ONLY")
            self.actors = dict(db.exec_driver_sql("SELECT username,id FROM staff").all())
            self.subjects = dict(db.exec_driver_sql("SELECT chart_no,id::text FROM patients").all())
            recorded = db.exec_driver_sql("SELECT id,exam_date,patient_id::text,version FROM exams WHERE kind='BIOPSY'")
            assert set(recorded) == {(r.key, r.day, self.subjects[r.chart], r.version) for r in self.sources}

    def plan(self, form, staff, history=(), *, prior=None, reason=""):
        first, last = (date.fromisoformat(form[k]) for k in ("date_from", "date_to"))
        scope = f"조직병리검체대장_{first:%Y%m%d}-{last:%Y%m%d}"
        rows = [r for r in self.sources if first <= r.day <= last]
        key = form["request_id"]
        assert rows and key not in self.requests
        assert form.get("reviewed_id") == prior and form.get("reason", "") == reason
        item = Request(key, self.actors[staff], rows, scope, sorted(history), prior, reason)
        self.requests[key] = item
        return item

    def check(self):
        with self.reader.connect() as db:
            db.exec_driver_sql("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
            forms = db.exec_driver_sql("""
                SELECT request_id::text, actor_id, phase, targets, result_id::text
                FROM form_events WHERE operation='OUTPUT' ORDER BY id
            """).all()
            records = db.exec_driver_sql("SELECT id::text,actor_id,file_name,row_count FROM ledger_exports ORDER BY id").all()
            audits = db.exec_driver_sql("""
                SELECT action, actor_id, target_type, subject_ref, detail_count, outcome, sequence_no
                FROM access_logs WHERE action IN ('EXPORT','EXPORT_FILE') OR outcome LIKE 'PREPARED:%%' ORDER BY sequence_no
            """).all()
        issued, done = {}, {}
        for key, actor, phase, data, result in forms:
            if phase == "ISSUED" and not data["scope"].startswith("조직병리검체대장_"):
                continue  # 접수 화면 등에서 별도 발급되는 일반 엑셀 폼. DONE은 모두 대조한다.
            assert phase in ("ISSUED", "DONE") and key in self.requests
            item = self.requests[key]
            assert actor == item.actor
            if phase == "ISSUED":
                assert result is None and key not in issued
                assert data["scope"] == item.scope and data["previous"] == item.history
                assert data["versions"] == sorted([str(r.key), r.version, []] for r in item.rows)
                issued[key] = data
            else:
                assert result == key and key not in done
                done[key] = data
        assert issued.keys() == self.requests.keys()
        prepared = {k for k, v in self.requests.items() if v.state != "ISSUED"}
        assert done.keys() == prepared
        assert Counter(r.id for r in records) == Counter(prepared)
        expected_audit, files = [], {}
        for key, actor, name, count in records:
            item, proof = self.requests[key], done[key]
            assert actor == item.actor and count == len(item.rows)
            assert proof["binding"] == issued[key] and proof["printed"] == issued[key]["versions"]
            assert proof["prior"] == item.prior and proof["reason"] == item.reason
            assert proof["count"] == count and proof["target"] == "paper_ledger"
            assert proof["name"] == name and name.startswith(item.scope + "_")
            assert proof["locations"] == [
                dict(sheet="조직병리검체대장", row=i, slot="", sources=[[str(r.key), r.version, "BIOPSY"]])
                for i, r in enumerate(item.rows, 4)]
            subjects = {self.subjects[r.chart] for r in item.rows}
            assert proof["subjects"] == sorted(subjects)
            expected_audit.extend(("EXPORT", actor, "paper_ledger", s, count, "PREPARED:" + key) for s in subjects)
            if item.state == "PREPARED":
                continue
            expected_audit.append(("EXPORT_FILE", actor, key, None, count, item.state))
            if item.state == "PUBLISHED":
                assert name not in files
                files[name] = proof["file"]
                path = self.folder / name
                assert path.is_file() and not path.is_symlink()
                sheet = load_workbook(path).active
                assert sheet.title == "조직병리검체대장" and sheet.max_row == count + 3
                assert [(sheet.cell(n, 1).value.date(), sheet.cell(n, 3).value)
                        for n in range(4, 4 + count)] == [(r.day, r.chart) for r in item.rows]
        assert Counter(tuple(r[:6]) for r in audits) == Counter(expected_audit)
        for r in audits:
            if r.action == "EXPORT_FILE":
                assert all(a.sequence_no < r.sequence_no for a in audits if a.outcome == "PREPARED:" + r.target_type)
        assert {p.name: sha256(p.read_bytes()).hexdigest() for p in self.folder.iterdir()} == files
        assert self.frozen.items() <= files.items()
        self.frozen = files
        return forms, records, audits, files
