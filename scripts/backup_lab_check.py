"""합성 혈액 원접수 및 검토 대장. seed나 DB 조회 결과에서 기대값을 만들지 않는다."""

from collections import Counter
from dataclasses import asdict
from datetime import date, datetime, timedelta, timezone
from uuid import UUID

from sqlalchemy import text

from app.kernel.access_log import AccessLogger
from app.modules.screening_lab.dashboard import LabDashboardService
from app.modules.screening_lab.store import PostgresLabStore


def at(minute):
    return datetime(2026, 11, 5, 1, minute, tzinfo=timezone.utc)


# UUID 끝자리, 번호, 초기 선택, 최종 검토 버전과 미결 상태를 별도로 지정한다.
RECEIPTS = {
    "T-3101": ("3101", "TEST-LAB-01", ["AST", "Hb"], 3, "CRITICAL_PENDING"),
    "T-3102": ("3102", "TEST-LAB-02", ["Hb"], 4, "CHECK_PENDING"),
    "T-3103": ("3103", "TEST-LAB-03", ["AST"], 6, "CRITICAL_PENDING"),
    "T-3104": ("3104", "TEST-LAB-04", ["AST"], 5, "REVIEW_PENDING"),
    "T-3105": ("3105", "TEST-LAB-05", ["Hb"], 6, "HOLD"),
    "T-3106": ("3106", "TEST-LAB-06", ["Hb"], 8, "CRITICAL_PENDING"),
    "T-3107": ("3107", "TEST-LAB-07", ["Hb"], 6, "CRITICAL_PENDING"),
    "T-3108": ("3108", "TEST-LAB-08", ["Hb"], 8, "REVIEW_PENDING"),
    "T-3109": ("3109", "TEST-LAB-09", ["Hb"], 7, "CRITICAL_PENDING"),
}


# 보류 버전, 요청 번호 끝자리, 확정 전 중단된 추가 선택. 원장부 시나리오와 별도로 지정한다.
INTERRUPTED = {
    "T-3107": (4, 5, [["AST", "Hb"]]),
    "T-3108": (5, 6, [["AST", "Hb"], ["AST", "Hb", "GGT"]]),
    "T-3109": (4, 7, [["AST", "Hb"], ["AST", "Hb", "GGT"]]),
}


def expected(chart, closed=False, *, resumed=False):
    suffix, ref, first, version, stage = RECEIPTS[chart]
    review, report, resume = "lab-review", "lab-report", "lab-resume"
    history = []
    audit = [(at(0), review, "CREATE", "lab_entry", None, "OK"),
             (at(1), review, "UPDATE", "lab_result", None, "OK")]

    def event(action, items, actor, minute, revision):
        history.append(dict(action=action, items=items, by=actor, at=at(minute).isoformat(), version=revision))
        target = {"REVIEW": "lab_critical_mark", "REVIEW_STARTED": "lab_review_start",
                  "REPORT": "lab_critical_report"}[action]
        audit.append((at(minute), actor, "UPDATE", target, len(items), "OK"))

    event("REVIEW", first, review, 2, 3)
    if chart in ("T-3102", "T-3103", "T-3104", "T-3105", "T-3106", "T-3108"):
        event("REPORT", first, report, 3, 4)
    selected, marked_at, marked_by = first, at(2), review
    if chart in ("T-3103", "T-3104"):
        event("REVIEW_STARTED", ["AST", "Hb"], review, 4, 5)
    if chart == "T-3103":
        selected, marked_at = ["AST", "Hb"], at(4)
        event("REVIEW", selected, review, 4, 6)
    if chart == "T-3104" and closed:
        selected, marked_at, marked_by = ["AST", "Hb"], at(6), resume
        version += 1
        event("REVIEW", selected, resume, 6, version)
    pending = chart == "T-3104" and not closed
    reported_by, reported_at = (report, at(3)) if chart in ("T-3102", "T-3105", "T-3106") else ("", None)
    hold_reason = {"T-3105": "LATE_REPLY", "T-3106": "CORRECTION"}.get(chart)
    checked_by, checked_at = "", None
    hold_version = {"T-3105": 6, "T-3106": 5}.get(chart)
    if chart in INTERRUPTED:
        hold_reason = "CORRECTION"
        hold_version, request_number, starts = INTERRUPTED[chart]
        pending = not (resumed or closed)
    if hold_reason:
        if chart == "T-3105":
            checked_by, checked_at = report, at(4)
            audit.append((at(4), report, "UPDATE", "lab_check", None, "OK"))
        # 차트번호만으로는 같은 환자의 회차를 가를 수 없다. 원장부에서 정한 회차 UUID와 보류 버전까지 같아야 한다.
        audit.append((at(4), review, "CREATE", "lab_hold", None,
                      f"OK:00000000-0000-0000-0000-00000000{suffix}:{hold_version}"))
        if chart == "T-3106":
            selected, marked_at = ["AST", "Hb"], at(4)
            event("REVIEW_STARTED", selected, review, 4, 6)
            event("REVIEW", selected, review, 4, 7)
            reported_by, reported_at = "", None
            audit.append((at(5), review, "VIEW", "correction_entry", None, "OK"))
            audit.append((at(5), review, "CREATE", "correction_correct", None,
                          "OK:00000000-0000-4000-8000-000000000004"))
            if closed:
                version, stage, reported_by, reported_at = 9, "HOLD", resume, at(6)
                event("REPORT", selected, resume, 6, version)
        elif chart in INTERRUPTED:
            audit.append((at(5), review, "VIEW", "correction_entry", None, "OK"))
            audit.append((at(5), review, "CREATE", "correction_correct", None,
                          f"OK:00000000-0000-4000-8000-00000000000{request_number}"))
            for revision, items in enumerate(starts, hold_version + 2):
                event("REVIEW_STARTED", items, review, 5, revision)
            if not pending:
                selected, marked_at, marked_by = starts[-1], at(6), resume
                version, stage = version + 1, "CRITICAL_PENDING"
                event("REVIEW", selected, resume, 6, version)
            if closed:
                version, stage, reported_by, reported_at = version + 1, "HOLD", resume, at(6)
                event("REPORT", selected, resume, 6, version)
    elif closed:
        checked_by, checked_at = resume, at(6)
        if chart != "T-3102":
            reported_by, reported_at = resume, at(6)
            version += 1
            event("REPORT", selected, resume, 6, version)
        audit.append((at(6), resume, "UPDATE", "lab_check", None, "OK"))
        version += 1
        stage = "DONE"
    row = dict(id=UUID("00000000-0000-0000-0000-00000000" + suffix), chart_no=chart,
               patient_name="합성혈액" + suffix[-1], report_ref=ref, received_date=date(2026, 11, 5),
               exam_kinds=["일반검진6종"], result_received=True, report_date=date(2026, 11, 5),
               registered_by=review, result_entered_by=review, result_entered_at=at(1),
               items=[dict(name="AST", value="52", flag="H", critical="AST" in selected),
                      dict(name="Hb", value="8", flag="L", critical="Hb" in selected)],
               reviewed_by=None if pending else marked_by, reviewed_at=None if pending else marked_at,
               critical_marked_by=marked_by, critical_marked_at=marked_at,
               critical_reported_by=reported_by, critical_reported_at=reported_at, review_history=history,
               checked_by=checked_by, checked_at=checked_at, version=version, stage=stage,
               hold_reason=hold_reason, held_at=at(4) if hold_reason else None,
               held_by=review if hold_reason else None, hold_version=hold_version,
               correction_pending=chart == "T-3106" or chart in INTERRUPTED)
    if chart in ("T-3108", "T-3109"):
        row["items"].append(dict(name="GGT", value="28", flag="H", critical="GGT" in selected))
    return row, audit


def same_evidence(actual, wanted):
    """JSON의 true/false가 Python에서 1/0과 같게 비교되는 경우도 거부한다."""
    if type(actual) is not type(wanted):
        return False
    if isinstance(wanted, dict):
        return actual.keys() == wanted.keys() and all(same_evidence(actual[k], v) for k, v in wanted.items())
    if isinstance(wanted, (list, tuple)):
        return len(actual) == len(wanted) and all(same_evidence(a, b) for a, b in zip(actual, wanted))
    return actual == wanted


def check_receipt(chart, row, audit, closed=False, *, resumed=False):
    wanted, actions = expected(chart, closed, resumed=resumed)
    if not same_evidence(row, wanted):
        raise ValueError("LAB_REVIEW_MISMATCH")
    if audit != actions:
        raise ValueError("LAB_AUDIT_MISMATCH")


def expected_alerts(closed=False, resumed=False):
    if closed:
        return dict(critical=0, holds=5, unreported_reviews=0, other_reviews=0)
    if resumed:
        return dict(critical=6, holds=5, unreported_reviews=0, other_reviews=1)
    return dict(critical=5, holds=5, unreported_reviews=2, other_reviews=2)


# 연속 시작의 추가 선택은 아직 확정이 아니다. 원행에 확정된 항목을 순서대로 모아
# 시작 직전 마지막 사건이 그 항목 전체를 보고했는지 확인한다. 앱의 단계 계산은 호출하지 않는다.
REVIEW_STAGE_SQL = """
    WHEN l.review_history->-1->>'action'='REVIEW_STARTED' THEN
        CASE WHEN EXISTS (SELECT FROM jsonb_array_elements(l.items) i WHERE i->'critical'='true'::jsonb)
              AND (SELECT CASE WHEN e->>'action'='REPORT' THEN e->'items' END
                     FROM jsonb_array_elements(l.review_history) WITH ORDINALITY AS history(e,n)
                    WHERE e->>'action' IS DISTINCT FROM 'REVIEW_STARTED' ORDER BY n DESC LIMIT 1)
                  IS DISTINCT FROM
                  (SELECT jsonb_agg(i->'name' ORDER BY n)
                     FROM jsonb_array_elements(l.items) WITH ORDINALITY AS result(i,n)
                    WHERE i->'critical'='true'::jsonb)
             THEN 'CRITICAL_PENDING' ELSE 'REVIEW_PENDING' END
"""


# 앱을 거치지 않는 읽기 대조. 회차별로 보류 행과 성공 감사가 정확히 한 행씩 이어지는지 본다.
# 이전 버전의 보류는 HOLD_ONLY, 회차를 적지 않던 그 감사는 UNLINKED다. 차트번호·시각·직원이 같아도 어느 회차인지 추정하지 않는다.
HOLD_AUDIT_SQL = """
    WITH logs AS (
        SELECT a.*, CASE WHEN a.outcome ~ '^OK:[0-9a-f-]{36}:[0-9]+$' THEN split_part(a.outcome, ':', 2) END AS receipt
        FROM access_logs a WHERE a.target_type='lab_hold'),
    pairs AS (
        SELECT h.id, a.id AS log_id, count(*) OVER (PARTITION BY h.id) AS found,
               a.id=h.id AND a.outcome='OK:'||h.case_id||':'||h.case_version AND a.action='CREATE'
                 AND a.subject_ref=p.chart_no AND a.actor_label=h.held_by AND s.username=h.held_by
                 AND a.at>=h.created_at AS exact
        FROM lab_holds h JOIN lab_cases l ON l.id=h.case_id JOIN patients p ON p.id=l.patient_id
        LEFT JOIN logs a ON a.id=h.id OR a.receipt=h.case_id::text LEFT JOIN staff s ON s.id=a.actor_id)
    SELECT CASE WHEN log_id IS NULL THEN 'HOLD_ONLY' WHEN exact AND found=1 THEN 'EXACT' ELSE 'MISMATCH' END, id
    FROM pairs
    UNION ALL
    SELECT CASE WHEN receipt IS NULL THEN 'UNLINKED' ELSE 'AUDIT_ONLY' END, id
    FROM logs a WHERE NOT EXISTS (SELECT FROM lab_holds h WHERE a.id=h.id OR a.receipt=h.case_id::text)
    ORDER BY 1, 2
"""


def hold_audits(db):
    return dict(Counter(row[0] for row in db.exec_driver_sql(HOLD_AUDIT_SQL)))


def check_lab_sql(db, closed=False, *, resumed=False):
    # 원본과 사본 양쪽에서 요청 근거가 함께 유실돼도 거부한다.
    completed = db.exec_driver_sql("""
        SELECT d.result_id FROM form_events d JOIN form_events i USING (request_id, actor_id, operation)
        JOIN staff s ON s.id=d.actor_id
        WHERE i.phase='ISSUED' AND d.phase='DONE' AND d.operation='LAB'
          AND s.username='lab-review' AND length(d.fingerprint)=64 ORDER BY d.result_id
    """).scalars().all()
    if completed != sorted(expected(chart)[0]["id"] for chart in RECEIPTS):
        raise ValueError("LAB_REQUEST_MISMATCH")
    if hold_audits(db) != {"EXACT": 1 + 1 + len(INTERRUPTED)}:
        raise ValueError("LAB_HOLD_AUDIT_MISMATCH")
    for chart in RECEIPTS:
        rows = db.execute(text(f"""
            SELECT l.id, p.chart_no, p.name AS patient_name, l.report_ref, l.received_date, l.exam_kinds,
                   l.result_received, l.report_date, l.registered_by, l.result_entered_by, l.result_entered_at,
                   l.items, l.reviewed_by, l.reviewed_at, l.critical_marked_by, l.critical_marked_at,
                   l.critical_reported_by, l.critical_reported_at, l.review_history, l.checked_by, l.checked_at,
                   h.reason AS hold_reason, h.created_at AS held_at, h.held_by, h.case_version AS hold_version,
                   EXISTS(SELECT FROM correction_events WHERE lab_id=l.id) AS correction_pending,
                   l.version, CASE {REVIEW_STAGE_SQL}
                       WHEN l.critical_reported_at IS NULL AND l.reviewed_at IS NOT NULL
                                        AND l.critical_marked_at IS NOT NULL THEN 'CRITICAL_PENDING'
                       WHEN h.id IS NOT NULL OR EXISTS(SELECT FROM correction_events WHERE lab_id=l.id) THEN 'HOLD'
                       WHEN l.checked_at IS NOT NULL THEN 'DONE'
                       WHEN l.critical_reported_at IS NULL THEN 'CRITICAL_PENDING' ELSE 'CHECK_PENDING' END AS stage
            FROM lab_cases l JOIN patients p ON l.patient_id=p.id
            LEFT JOIN lab_holds h ON h.case_id=l.id
            JOIN lab_orders o ON o.id=l.id AND o.report_ref=l.report_ref AND o.chart_no=p.chart_no
                 AND o.patient_name=p.name AND o.received_date=l.received_date AND o.exam_kinds=l.exam_kinds
            WHERE p.chart_no=:chart
        """), {"chart": chart}).mappings().all()
        if len(rows) != 1:
            raise ValueError("LAB_ORDER_MISMATCH")
        audit = db.execute(text("""
            SELECT a.at, CASE WHEN a.actor_label=s.username THEN s.username END,
                   a.action, a.target_type, a.detail_count, a.outcome
            FROM access_logs a LEFT JOIN staff s ON s.id=a.actor_id
            WHERE a.subject_ref=:chart ORDER BY a.sequence_no
        """), {"chart": chart}).tuples().all()
        check_receipt(chart, dict(rows[0]), audit, closed, resumed=resumed)


def check_lab_app(engine, clock, closed=False, *, resumed=False):
    store = PostgresLabStore(engine)
    lab = LabDashboardService(clock=clock, store=store)
    cases = lab.snapshot()["cases"]
    logger = AccessLogger(engine, clock)
    for chart in RECEIPTS:
        matches = [case for case in cases if case.record.chart_no == chart]
        if len(matches) != 1:
            raise ValueError("LAB_ORDER_MISMATCH")
        case, = matches
        record = case.record
        order = store.order(case.id, record.report_ref)
        if not order or not order.matches(case.id, record):
            raise ValueError("LAB_ORDER_MISMATCH")
        fields = ("id", "registered_by", "result_entered_by", "result_entered_at", "reviewed_by", "reviewed_at",
                  "critical_marked_by", "critical_marked_at", "critical_reported_by", "critical_reported_at",
                  "checked_by", "checked_at", "version", "stage", "correction_pending")
        row = {key: getattr(case, key) for key in fields}
        hold = case.hold
        row.update(hold_reason=hold and hold.reason, held_at=hold and hold.at,
                   held_by=hold and hold.by, hold_version=hold and hold.version,
                   chart_no=record.chart_no, patient_name=record.patient_name, received_date=record.received_date,
                   exam_kinds=list(record.exam_kinds), result_received=record.result_received,
                   report_ref=record.report_ref, report_date=record.report_date,
                   items=[asdict(item) for item in record.items], review_history=list(case.review_history))
        logs, total = logger.search(at(0), at(0) + timedelta(days=1), subject=chart)
        if len(logs) != total:
            raise ValueError("LAB_AUDIT_MISMATCH")
        audit = [(r.at, r.actor_label, r.action, r.target_type, r.detail_count, r.outcome) for r in reversed(logs)]
        check_receipt(chart, row, audit, closed, resumed=resumed)
    if lab.alert_counts() != expected_alerts(closed, resumed):
        raise ValueError("LAB_ALERT_MISMATCH")
